"""数据库连接管理

1. 异步引擎 (asyncpg / aiosqlite): API 层使用, 带连接池与断线重连
2. 同步引擎 (psycopg2 / sqlite3): Alembic 迁移、Celery Worker 使用
3. 表结构:
     - SQLite (开发 / 测试): 启动时按模型建表
     - PostgreSQL: 只由 Alembic 迁移管理。启动时检查是否已迁移到最新;
       RUN_MIGRATIONS_ON_STARTUP=True 时先迁移 (只适合单实例)
4. 优雅关闭: dispose() 在 shutdown 时释放所有连接
"""

from __future__ import annotations

import asyncio
import sqlite3
import time

from datetime import datetime
from typing import Any, AsyncGenerator, Dict, Generator, List

from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.core.config import settings
from app.core.logging import logger


# ============================================================
#  辅助函数
# ============================================================


def _build_async_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.startswith("sqlite:///") and "aiosqlite" not in url:
        return url.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
    return url


def _build_sync_url(url: str) -> str:
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    if url.startswith("sqlite+aiosqlite:///"):
        return url.replace("sqlite+aiosqlite:///", "sqlite:///", 1)
    return url


async_url = _build_async_url(settings.DATABASE_URL)
sync_url = _build_sync_url(settings.DATABASE_SYNC_URL or settings.DATABASE_URL)
_is_sqlite = "sqlite" in async_url


# 日志里不输出连接串里的密码
def _mask(url: str) -> str:
    if "@" in url and "://" in url:
        scheme, _, rest = url.partition("://")
        creds, _, host = rest.rpartition("@")
        user = creds.split(":", 1)[0]
        return "%s://%s:***@%s" % (scheme, user, host)
    return url


# ============================================================
#  异步引擎 (API 层使用)
# ============================================================

# Python 3.12 起 sqlite3 自带的 datetime 适配器只是告警 (以后会移除)。ORM 自己会把 DateTime 参数格式化成字符串,
# 但 text() 里直接传 datetime 的 SQL 用的是 sqlite3 的适配器 —— 这里显式注册, 行为和以前一致。
sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))

if _is_sqlite:
    async_engine: AsyncEngine = create_async_engine(
        async_url,
        echo=settings.APP_DEBUG,
        connect_args={
            "check_same_thread": False,
            # 写操作并发时 SQLite 会锁库, 等待这么久再报 "database is locked"
            "timeout": settings.SQLITE_TIMEOUT_SECONDS,
        },
    )
else:
    async_engine: AsyncEngine = create_async_engine(
        async_url,
        echo=settings.APP_DEBUG,
        # 基础连接数 (常驻)
        pool_size=settings.DB_POOL_SIZE,
        # 突发连接数 (可临时超出)
        max_overflow=settings.DB_MAX_OVERFLOW,
        # 从连接池获取连接的超时时间 (秒)
        pool_timeout=settings.DB_POOL_TIMEOUT,
        # 连接回收时间 (秒), 防止长时间空闲连接被 PG 断开
        pool_recycle=settings.DB_POOL_RECYCLE,
        # 连接前执行 SELECT 1 检测存活
        pool_pre_ping=True,
        # asyncpg 的连接参数
        # 注意: 这里只能写 asyncpg 认识的参数。以前写的 tcp_keepalives_* 是 libpq / psycopg2 的参数名,
        # asyncpg 不认识, 一连接就 TypeError —— 也就是 PostgreSQL 模式下引擎从来没能连上过。
        # 连接的有效性靠上面的 pool_pre_ping (用之前先 SELECT 1) 和 pool_recycle 保证。
        connect_args={
            "server_settings": {
                # 为每条连接设置应用名 (便于 PG 监控)
                "application_name": "rag_api",
            },
            # 建立连接的超时 (秒)
            "timeout": 10.0,
        },
    )

# 异步会话工厂
AsyncSessionLocal = async_sessionmaker(
    async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


# ============================================================
#  同步引擎 (Celery Worker / Alembic 使用)
# ============================================================

if _is_sqlite:
    sync_engine = create_engine(
        sync_url,
        echo=settings.APP_DEBUG,
        connect_args={"check_same_thread": False, "timeout": settings.SQLITE_TIMEOUT_SECONDS},
    )
else:
    sync_engine = create_engine(
        sync_url,
        echo=settings.APP_DEBUG,
        # Celery Worker 同步引擎: 每个 Worker 进程独立, 小连接池即可
        pool_size=max(5, settings.DB_POOL_SIZE // 4),
        max_overflow=5,
        pool_timeout=15,
        pool_recycle=3600,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 10,
        },
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=sync_engine)


# ============================================================
#  Base + 连接池指标
# ============================================================

Base = declarative_base()

_pool_metrics = {
    "async_checkout": 0,
    "async_checkin": 0,
}

if not _is_sqlite:

    @event.listens_for(async_engine.sync_engine, "checkout")
    def _on_async_checkout(dbapi_connection, connection_record, connection_proxy):
        _pool_metrics["async_checkout"] += 1

    @event.listens_for(async_engine.sync_engine, "checkin")
    def _on_async_checkin(dbapi_connection, connection_record):
        _pool_metrics["async_checkin"] += 1


async def get_pool_metrics() -> dict:
    """获取异步连接池指标 (供 /health 扩展)"""
    try:
        from sqlalchemy.pool import QueuePool

        pool = async_engine.pool
        if isinstance(pool, QueuePool):
            return {
                "size": pool.size(),
                "checked_in": pool.checkedin(),
                "checked_out": pool.checkedout(),
                "overflow": pool.overflow(),
                "status": "ok",
            }
    except Exception:
        pass
    return {"status": "unknown"}


# ============================================================
#  依赖注入
# ============================================================


async def get_db_dep() -> AsyncGenerator[AsyncSession, Any]:
    """异步数据库会话依赖注入"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def get_db_sync() -> Generator[Session, Any, None]:
    """同步数据库会话 (Celery / 脚本用)"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ============================================================
#  引擎生命周期
# ============================================================


async def dispose_async_engine() -> None:
    """释放异步引擎的所有连接"""
    try:
        await async_engine.dispose()
        logger.info("Async engine disposed (all connections released)")
    except Exception as e:
        logger.warning("Error disposing async engine: %s", str(e))


def dispose_sync_engine() -> None:
    """释放同步引擎的所有连接"""
    try:
        sync_engine.dispose()
        logger.info("Sync engine disposed (all connections released)")
    except Exception as e:
        logger.warning("Error disposing sync engine: %s", str(e))


# ============================================================
#  初始化
# ============================================================


async def init_db() -> None:
    """应用启动时调用: 准备表结构与字典数据

    - SQLite: 按模型建表 (开发 / 测试用, 不走迁移)
    - PostgreSQL: 表结构由 Alembic 管理。这里只做检查 (或按配置先迁移),
      检查不通过只记日志 —— 是否允许继续启动由 /health/readiness 表达
    """
    logger.info("Initializing database (async): %s", _mask(async_url))
    import app.models.entities  # noqa: F401

    if _is_sqlite:
        async with async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await asyncio.to_thread(_add_missing_sqlite_columns)
        async with async_engine.begin() as conn:
            await conn.run_sync(seed_reference_data)
        logger.info("Database initialized (sqlite, schema created from models)")
        return

    from app.migrate import run_migrations, schema_status

    if settings.RUN_MIGRATIONS_ON_STARTUP:
        run_migrations()
    status = schema_status()
    if status["ready"]:
        logger.info("Database schema is up to date (alembic revision %s)", status["current"])
    else:
        logger.error(
            "数据库未就绪: %s。请先执行 `alembic upgrade head` (或 python -m app.migrate)。",
            status["detail"],
        )


def init_db_sync() -> None:
    """同步初始化 (测试 fixture、脚本、Celery Worker 使用): 建表 + 字典数据

    create_all 带 checkfirst: 已经由迁移建好表时什么都不做。
    """
    import app.models.entities  # noqa: F401

    Base.metadata.create_all(bind=sync_engine)
    _add_missing_sqlite_columns()
    with sync_engine.begin() as conn:
        seed_reference_data(conn)


def _add_missing_sqlite_columns() -> List[str]:
    """SQLite 开发库: 给已有的表补上「模型里有、库里还没有」的列。

    create_all 只建缺失的表, 不会改已有的表 —— 所以拿着旧的开发库升级代码之后,
    新加的列 (比如 documents.error_message) 不会出现, 一查询就报 "no such column"。
    开发库没有生产数据, 直接补列是安全的; 生产环境走 Alembic 迁移, 不经过这里。

    Returns:
        补了哪些列 ("表.列")
    """
    if not _is_sqlite:
        return []
    from sqlalchemy import inspect, text

    added: List[str] = []
    inspector = inspect(sync_engine)
    with sync_engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                column_type = column.type.compile(dialect=conn.dialect)
                conn.execute(text('ALTER TABLE "%s" ADD COLUMN "%s" %s' % (table.name, column.name, column_type)))
                added.append("%s.%s" % (table.name, column.name))
    if added:
        logger.info("sqlite dev schema: added missing columns %s", added)
    return added


# 兼容旧名字
_seed_rbac_sync = init_db_sync


async def _seed_rbac() -> None:
    """兼容旧接口: 只写字典数据"""
    import app.models.entities  # noqa: F401

    async with async_engine.begin() as conn:
        await conn.run_sync(seed_reference_data)


def schema_summary() -> Dict[str, Any]:
    """当前连接、表数量等信息 (供健康检查 / 诊断)"""
    started = time.perf_counter()
    try:
        import app.models.entities  # noqa: F401

        table_count = len(Base.metadata.tables)
    except Exception:
        table_count = -1
    return {
        "dialect": "sqlite" if _is_sqlite else "postgresql",
        "tables_in_metadata": table_count,
        "checked_ms": round((time.perf_counter() - started) * 1000, 2),
    }


# ============================================================
#  字典数据 (角色 / 权限)
# ============================================================


def _insert_ignore(conn, table, values: dict, conflict_columns: list):
    """INSERT ... 遇到唯一键冲突就什么都不做 (PostgreSQL 用 ON CONFLICT, SQLite 用 OR IGNORE)"""
    if conn.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        return pg_insert(table).values(**values).on_conflict_do_nothing(index_elements=conflict_columns)
    return table.insert().values(**values).prefix_with("OR IGNORE")


def seed_reference_data(conn) -> None:
    """写入默认角色、权限和角色-权限关联 (幂等; 同步、异步、SQLite、PostgreSQL 共用这一份逻辑)

    在保存点里执行: 多个进程同时启动时即便撞上唯一约束, 也只回滚这次写入, 不影响调用方的事务。
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.reference_data import (
        DEFAULT_PERMISSIONS,
        DEFAULT_ROLES,
        ROLE_PERMISSIONS,
        role_description,
    )

    roles = Base.metadata.tables["roles"]
    permissions = Base.metadata.tables["permissions"]
    role_permissions = Base.metadata.tables["role_permissions"]

    try:
        with conn.begin_nested():
            for role_name in DEFAULT_ROLES:
                conn.execute(
                    _insert_ignore(conn, roles, dict(name=role_name, description=role_description(role_name)), ["name"])
                )
            for resource, action, description in DEFAULT_PERMISSIONS:
                conn.execute(
                    _insert_ignore(
                        conn,
                        permissions,
                        dict(resource=resource, action=action, description=description),
                        ["resource", "action"],
                    )
                )

            role_ids = {
                row.name: row.id
                for row in conn.execute(roles.select().with_only_columns(roles.c.id, roles.c.name)).all()
            }
            perm_ids = {
                (row.resource, row.action): row.id
                for row in conn.execute(
                    permissions.select().with_only_columns(
                        permissions.c.id, permissions.c.resource, permissions.c.action
                    )
                ).all()
            }
            for role_name, perms in ROLE_PERMISSIONS.items():
                role_id = role_ids.get(role_name)
                if role_id is None:
                    continue
                for resource, action in perms:
                    permission_id = perm_ids.get((resource, action))
                    if permission_id is None:
                        continue
                    conn.execute(
                        _insert_ignore(
                            conn,
                            role_permissions,
                            dict(role_id=role_id, permission_id=permission_id),
                            ["role_id", "permission_id"],
                        )
                    )
    except IntegrityError:
        # 另一个进程刚插入了同样的行: 字典数据已经在库里了
        logger.info("reference data already inserted by another process")


__all__ = [
    "Base",
    "AsyncSessionLocal",
    "SessionLocal",
    "async_engine",
    "sync_engine",
    "get_db_dep",
    "get_db_sync",
    "init_db",
    "init_db_sync",
    "seed_reference_data",
    "get_pool_metrics",
    "schema_summary",
]
