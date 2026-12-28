"""默认 DB 插件：用应用自己的引擎连接「一次性测试库」，每个用例结束后清空数据

## 设计

被测项目的数据库引擎在模块导入时就按配置创建好了，所以隔离的正确做法是
「在 import 项目之前就把 DATABASE_URL 指向测试库」（见 conftest_plugins.prepare_test_environment），
而不是事后改配置再 reload 模块。

本插件提供:
  - 会话级 (autouse): 在测试库里建表 (SQLite 建表；PostgreSQL 通常已由迁移建好，此时是空操作)
  - 用例级 (autouse): 每个用例结束后清空所有业务表的数据，并重置进程内状态 (缓存 / 黑名单 / 限流窗口)
  - db_session:         应用自己的 AsyncSessionLocal 开出来的会话
  - db_session_sync:    同步会话 (给同步代码 / 同步测试用)
  - override_get_db:    (get_db_dep, 替身生成器)，供 api_client 插件做依赖覆盖

表里的静态字典数据 (角色 / 权限等) 不清空，可以在 project_config.yaml 的
`test.keep_tables` 里配置 (list[str]，默认 ["roles", "permissions", "role_permissions"])。

## 历史遗留：为什么不再 reload 模块

以前的实现每个用例都执行 `settings.DATABASE_URL = 内存库` + `importlib.reload(database)` +
reload 所有实体模块，而且从不还原：第一个用到 db_session 的用例跑完后，应用的全局引擎就永久指向了
内存库，后面的用例看到的数据库取决于执行顺序 (配合 pytest-randomly 就是随机失败)。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import shutil

from pathlib import Path
from typing import Any, AsyncGenerator, Generator

from sqlalchemy.ext.asyncio import AsyncSession

from conftest_plugins import import_attr


def _get(cfg: dict, key: str, default: str) -> str:
    return (((cfg or {}).get("project") or {}).get(key)) or default


def _get_list(cfg: dict, key: str, default: list) -> list:
    return list((((cfg or {}).get("test") or {}).get(key)) or default)


# 项目里「重置进程内状态」的入口 (module:function)。存在就调用，不存在就跳过。
DEFAULT_RESET_STATE = "app.core.runtime:reset_in_memory_state"


def register_fixtures(registry, cfg: dict) -> None:
    base_meta_path = _get(cfg, "base_metadata_path", "app.models.database:Base")
    entities_module = _get(cfg, "entities_module", "app.models.entities")
    get_db_dep_path = _get(cfg, "get_db_dep_path", "app.api.dependencies:get_db_dep")
    reset_state_path = _get(cfg, "reset_state", DEFAULT_RESET_STATE)
    keep_tables = _get_list(cfg, "keep_tables", ["roles", "permissions", "role_permissions"])

    # 到这里环境变量已经指向测试库 (bootstrap_plugins 先调用了 prepare_test_environment)
    db_module_dotted = base_meta_path.split(":")[0]
    _db = importlib.import_module(db_module_dotted)

    # 预加载完整 entities 包：保证 mapper 配置时 relationship 引用的类都已注册
    with contextlib.suppress(Exception):
        importlib.import_module(entities_module)

    Base = import_attr(base_meta_path)
    sync_engine = getattr(_db, "sync_engine", None)
    async_engine = getattr(_db, "async_engine", None)
    async_session_factory = getattr(_db, "AsyncSessionLocal", None)
    sync_session_factory = getattr(_db, "SessionLocal", None)

    if async_engine is not None:
        # asyncpg 的连接绑定在创建它的那个事件循环上, 而 pytest-asyncio 每个用例一个新循环:
        # 连接池里留到下一个用例的连接一用就报 "Event loop is closed" (SQLite 的 aiosqlite 没这个问题,
        # 所以只有 PostgreSQL 上才暴露)。测试里不做连接池, 每个会话在当前循环里新开连接。
        from sqlalchemy.pool import NullPool

        sync_pool = async_engine.sync_engine.pool
        async_engine.sync_engine.pool = NullPool(creator=sync_pool._creator)

    def _reset_state() -> None:
        if not reset_state_path:
            return
        with contextlib.suppress(Exception):
            import_attr(reset_state_path)()

    def _truncate_business_tables() -> None:
        if sync_engine is None:
            return
        with sync_engine.begin() as conn:
            # reversed(sorted_tables) = 先子表后父表，满足外键顺序
            for table in reversed(Base.metadata.sorted_tables):
                if table.name in keep_tables:
                    continue
                conn.execute(table.delete())

    # ============================================================
    #  会话级：建表 + 收尾
    # ============================================================
    owns_tmp_dir = os.environ.get("TEST_PLATFORM_PREPARED") == "1" and not os.environ.get("TEST_TMP_DIR")
    tmp_dir = Path(os.environ["TEST_PLATFORM_TMP_DIR"]) if owns_tmp_dir else None

    # 注意: 这两个函数要经 registry.register 注册到 conftest 的 globals 里 pytest 才找得到,
    # 直接在函数里写 @pytest.fixture 装饰只会得到一个局部变量 (fixture '...' not found)。
    def _test_database():
        if sync_engine is not None:
            # create_all 带 checkfirst：SQLite 上建出全部表；PostgreSQL 上如果迁移已经跑过则什么都不做
            Base.metadata.create_all(bind=sync_engine)
        init_sync = getattr(_db, "init_db_sync", None)
        if callable(init_sync):
            init_sync()
        yield
        # 收尾：释放引擎连接，再清理临时目录
        try:
            if async_engine is not None:
                asyncio.run(async_engine.dispose())
        except Exception:
            pass
        try:
            if sync_engine is not None:
                sync_engine.dispose()
        except Exception:
            pass
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ============================================================
    #  用例级：结束后清空数据 + 重置进程内状态
    # ============================================================
    def _isolate_rows():
        _reset_state()
        yield
        try:
            _truncate_business_tables()
        finally:
            _reset_state()

    registry.register("_test_database", _test_database, scope="session", autouse=True)
    registry.register("_isolate_rows", _isolate_rows, scope="function", autouse=True)

    # ============================================================
    #  业务 fixture
    # ============================================================
    async def db_session() -> AsyncGenerator[AsyncSession, None]:
        if async_session_factory is None:
            raise RuntimeError("项目没有 AsyncSessionLocal，无法提供 db_session")
        async with async_session_factory() as session:
            yield session

    def db_session_sync() -> Generator[Any, None, None]:
        if sync_session_factory is None:
            raise RuntimeError("项目没有 SessionLocal，无法提供 db_session_sync")
        with sync_session_factory() as session:
            yield session

    def override_get_db(db_session: AsyncSession):
        get_db_dep = import_attr(get_db_dep_path)

        async def _gen() -> AsyncGenerator[AsyncSession, None]:
            yield db_session

        return get_db_dep, _gen

    registry.register("db_session", db_session, scope="function")
    registry.register("db_session_sync", db_session_sync, scope="function")
    registry.register("override_get_db", override_get_db, scope="function")

    # 给极个别特殊 fixture 用：清空业务表 (不含重置状态)
    registry._g["_truncate_business_tables__plugin"] = _truncate_business_tables
    registry._g["_keep_tables"] = tuple(keep_tables)
