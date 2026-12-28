"""Phase 1 验证测试 — 数据库迁移 + 全链路异步化（真 pytest 版本）

改造点（vs 旧脚本版）:
  - 旧版: 全局 PASS/FAIL 计数器 + requests 打真服务 + if __name__
  - 新版: 每个断言独立 test_xxx 函数，用原生 assert
          A-F/H 不需要 HTTP，直接 import 检查
          G 端到端用 api_client fixture (ASGITransport, 不起真服务) + test_user

模块级分类:
  TestConfig       — A. 配置层 (config.py)
  TestAsyncEngine  — B. 异步引擎 (database.py)
  TestAlembic      — C. Alembic 迁移（pytest 的库是按模型建表的，没有 alembic_version，这一条 skip）
  TestApiAsync     — D. API 路由 async 检查（导入失败或出现同步路由都直接失败，不 skip）
  TestServiceAsync — E. Service 层 async 检查
  TestNoSyncResid  — F. 无残留同步引用（同步 Session 只允许在明确登记的同步模块里）
  TestE2EApi       — G. 端到端 API（注册登录建删 KB）
  TestDockerCompose— H. docker-compose.yml / Dockerfile 结构检查（解析 YAML，不靠子串匹配；不用 Docker）
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re

from pathlib import Path

import pytest
import yaml


# repo_root = backend/tests/phases → up 3 levels
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_BACKEND_ROOT = _REPO_ROOT / "backend"
_APP_ROOT = _BACKEND_ROOT / "app"
# alembic 是在 backend 子目录里初始化的，不是 repo root
_ALEMBIC_ROOT = _BACKEND_ROOT


# ============================================================
#  A. 配置层
# ============================================================


class TestConfig:
    """config.py 新增字段是否就绪"""

    def test_a1_database_url_exists(self):
        from app.core.config import settings

        assert hasattr(settings, "DATABASE_URL") and settings.DATABASE_URL

    def test_a2_database_sync_url_exists(self):
        from app.core.config import settings

        assert hasattr(settings, "DATABASE_SYNC_URL") and settings.DATABASE_SYNC_URL

    def test_a3_pool_params_exist(self):
        from app.core.config import settings

        pool_params = ["DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT", "DB_POOL_RECYCLE"]
        assert all(hasattr(settings, p) for p in pool_params), pool_params

    def test_a4_redis_url_exists(self):
        from app.core.config import settings

        assert hasattr(settings, "REDIS_URL") and settings.REDIS_URL

    def test_a5_is_sqlite_attr_exists(self):
        from app.core.config import settings

        assert hasattr(settings, "is_sqlite")

    def test_a6_database_url_async_attr_exists(self):
        from app.core.config import settings

        assert hasattr(settings, "database_url_async")

    def test_a7_database_url_sync_attr_exists(self):
        from app.core.config import settings

        assert hasattr(settings, "database_url_sync")


# ============================================================
#  B. 异步引擎
# ============================================================


class TestAsyncEngine:
    """database.py 异步引擎 + AsyncSession 是否正常工作"""

    @pytest.mark.asyncio
    async def test_b1_async_engine_is_asyncengine(self):
        from sqlalchemy.ext.asyncio import AsyncEngine

        from app.models.database import async_engine

        assert isinstance(async_engine, AsyncEngine)

    @pytest.mark.asyncio
    async def test_b2_async_session_creatable(self, db_session):
        """通过公共 db_session fixture 间接验证 AsyncSessionLocal 可用"""
        from sqlalchemy.ext.asyncio import AsyncSession

        assert isinstance(db_session, AsyncSession)

    def test_b3_get_db_dep_is_asyncgen(self):
        from app.models.database import get_db_dep

        assert inspect.isasyncgenfunction(get_db_dep)

    def test_b4_sync_engine_exists(self):
        from sqlalchemy.engine import Engine

        from app.models.database import sync_engine

        assert isinstance(sync_engine, Engine)

    def test_b5_init_db_is_async(self):
        from app.models.database import init_db

        assert inspect.iscoroutinefunction(init_db)

    def test_b6_metadata_has_all_core_tables(self):
        import app.models.entities  # noqa: F401 — 把 entities 注册到 Base.metadata

        from app.models.database import Base

        expected = {"users", "knowledge_bases", "documents", "chunks", "conversations", "messages"}
        found = set(Base.metadata.tables.keys())
        missing = expected - found
        assert not missing, f"缺少表: {missing}"


# ============================================================
#  C. Alembic 迁移系统
# ============================================================


class TestAlembic:
    """Alembic 初始化状态（pytest 内存 SQLite 无 alembic_version，部分 skip）"""

    @pytest.fixture
    def alembic_ini(self):
        return _ALEMBIC_ROOT / "alembic.ini"

    @pytest.fixture
    def alembic_dir(self):
        return _ALEMBIC_ROOT / "alembic"

    def test_c1_alembic_ini_exists(self, alembic_ini):
        assert alembic_ini.exists(), f"alembic.ini not found at {alembic_ini}"

    def test_c2_alembic_dir_exists(self, alembic_dir):
        assert alembic_dir.exists(), f"alembic/ not found at {alembic_dir}"

    def test_c3_env_py_imports_base(self, alembic_dir):
        env_path = alembic_dir / "env.py"
        assert env_path.exists()
        content = env_path.read_text(encoding="utf-8")
        assert "from app.models.database import Base" in content

    def test_c4_versions_dir_exists(self, alembic_dir):
        versions_dir = alembic_dir / "versions"
        assert versions_dir.exists()

    def test_c5_at_least_one_migration_file(self, alembic_dir):
        versions_dir = alembic_dir / "versions"
        if not versions_dir.exists():
            pytest.skip("versions/ 目录不存在，跳过")
        files = list(versions_dir.glob("*.py"))
        assert len(files) >= 1, "versions/ 下无迁移文件"

    def test_c6_alembic_upgrade_head_stamps_the_latest_revision(self, tmp_path):
        """在一个临时 SQLite 库上真的跑一遍 alembic upgrade head:
        alembic_version 里是脚本的最新 revision, 业务表都建出来了, 约束也在"""
        from sqlalchemy import create_engine, inspect, text

        from alembic import command
        from alembic.script import ScriptDirectory
        from app.migrate import _alembic_config

        url = "sqlite:///" + (tmp_path / "migrated.db").as_posix()
        cfg = _alembic_config()
        cfg.attributes["sqlalchemy_url_override"] = url
        command.upgrade(cfg, "head")

        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == (
                    ScriptDirectory.from_config(cfg).get_current_head()
                )
                inspector = inspect(conn)
                tables = set(inspector.get_table_names())
                # 唯一索引 (PostgreSQL) 和唯一约束 (SQLite) 在 inspector 里是两个接口
                unique_sets = {
                    tuple(index["column_names"]) for index in inspector.get_indexes("chunks", unique=True)
                } | {tuple(item["column_names"]) for item in inspector.get_unique_constraints("chunks")}
        finally:
            engine.dispose()

        assert {"users", "user_roles", "chunks", "integration_channels", "oauth_accounts", "oauth_auth_codes"} <= tables
        # 同一篇文档的同一个分块序号只能出现一次 (M1-6: 重复处理不产生重复 chunk)
        assert ("document_id", "chunk_index") in unique_sets, unique_sets

    def test_c6b_model_metadata_matches_what_migrations_create(self, tmp_path):
        """迁移建出来的表结构 == 模型声明 (相当于 alembic check 的断言)

        SQLite 配置下在临时库上比。PostgreSQL 配置下模型里的向量列是 pgvector 类型, 和 SQLite 上的
        迁移结果天然不同, 所以直接对配置的那个库跑 alembic check (它必须是由迁移建出来的)。
        """
        from sqlalchemy import create_engine

        import app.models.entities  # noqa: F401

        from alembic import command
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext
        from app.core.config import settings
        from app.migrate import _alembic_config, schema_status
        from app.models.database import Base

        if not settings.is_sqlite:
            if not schema_status()["ready"]:
                pytest.skip("配置的数据库不是由迁移建出来的, alembic check 无从比较")
            command.check(_alembic_config())  # 有漂移时抛 AutogenerateDiffsDetected
            return

        url = "sqlite:///" + (tmp_path / "migrated.db").as_posix()
        cfg = _alembic_config()
        cfg.attributes["sqlalchemy_url_override"] = url
        command.upgrade(cfg, "head")

        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        finally:
            engine.dispose()
        assert diff == [], diff


# ============================================================
#  D. API 路由 async 检查
# ============================================================

_ROUTE_MODULES = [
    "app.api.v1.auth",
    "app.api.v1.knowledge_base",
    "app.api.v1.document",
    "app.api.v1.chat",
    "app.api.v1.agent",
    "app.api.v1.conversation",
    "app.api.v1.integration",
    "app.api.v1.retrieval",
    "app.api.v1.embedding",
    "app.api.v1.oauth",
    "app.api.health",
]


@pytest.mark.parametrize("mod_path", _ROUTE_MODULES)
def test_d_route_module_all_async(mod_path):
    """每个路由模块都能导入, 而且每个 endpoint 都是 async def。

    导入失败就是失败 (以前是 skip: 模块坏了, 这个用例反而「通过」了)。
    """
    mod = importlib.import_module(mod_path)

    router = getattr(mod, "router", None)
    assert router is not None, f"{mod_path} 无 router 对象"
    assert len(router.routes) > 0, f"{mod_path} 没有注册任何路由"

    sync_routes = []
    for route in router.routes:
        if hasattr(route, "endpoint"):
            func = route.endpoint
            if not inspect.iscoroutinefunction(func):
                sync_routes.append(route.path)
    assert not sync_routes, f"{mod_path} 存在同步路由: {sync_routes}"


# ============================================================
#  E. Service 层 async 检查
# ============================================================

_SERVICE_CHECKS = [
    ("app.services.kb_service", "KnowledgeBaseService", ["create", "get_by_id", "list", "update", "delete"]),
    (
        "app.services.document_service",
        "DocumentService",
        [
            "submit_upload",
            "ingest_text",
            "list_documents",
            "get_document",
            "get_document_chunks",
            "delete_document",
            "delete_all_for_kb",
            "search_in_kb",
        ],
    ),
    (
        "app.services.conversation_service",
        "ConversationService",
        ["create_conversation", "list_conversations", "get_messages", "delete_conversation"],
    ),
    ("app.services.retrieval_service", "RetrievalService", ["search", "get_kb_stats", "rebuild_index", "reset_index"]),
    ("app.services.agent_service", "AgentService", ["run"]),
]


@pytest.mark.parametrize("mod_path,class_name,methods", _SERVICE_CHECKS)
def test_e_service_class_all_async(mod_path, class_name, methods):
    """每个 service 类的关键方法都必须存在, 而且是 async def (请求路径上不能有阻塞的同步 DB 调用)"""
    mod = importlib.import_module(mod_path)

    cls = getattr(mod, class_name, None)
    assert cls is not None, f"{mod_path} 中 {class_name} 不存在"

    sync_methods = []
    for method_name in methods:
        method = getattr(cls, method_name, None)
        assert method is not None, f"{class_name}.{method_name} 不存在 (改名了? 请同步 _SERVICE_CHECKS)"
        if not inspect.iscoroutinefunction(method):
            sync_methods.append(method_name)
    assert not sync_methods, f"{class_name} 存在同步方法: {sync_methods}"


# ============================================================
#  F. 无残留同步引用
# ============================================================


class TestNoSyncResiduals:
    """不应该有旧式同步 DB 调用残留"""

    # 允许出现同步 Session 的模块 (相对 app/ 的路径) 和它为什么是同步的。
    # 往这里加一行之前先想清楚: 它是不是真的只在线程 / Celery worker 里跑。
    SYNC_SESSION_ALLOWED = {
        "models/database.py": "定义 SessionLocal 和同步引擎 (Alembic、Celery、CLI 用)",
        "services/ingestion.py": "文档入库的同步实现: 接口层用 asyncio.to_thread 调, Celery worker 直接调 (M3-3 / M3-4)",
    }

    def _iter_py_files(self):
        yield from sorted(_APP_ROOT.rglob("*.py"))

    @staticmethod
    def _imports_sync_session(py_file: Path) -> bool:
        """这个文件有没有 import 同步的 sqlalchemy.orm.Session。

        用 ast 解析而不是数字符串: 括号换行的多行 import、注释里的字样都不会误判。
        """
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy.orm":
                if any(alias.name == "Session" for alias in node.names):
                    return True
            elif isinstance(node, ast.Import) and any(alias.name == "sqlalchemy.orm" for alias in node.names):
                return True
        return False

    def test_f1_no_sync_session_import(self):
        """请求路径上不能有同步的 sqlalchemy.orm.Session —— 在事件循环里用它会阻塞整个进程。

        同步 Session 只允许出现在 SYNC_SESSION_ALLOWED 里登记过、写明了理由的模块里; 白名单也必须是
        准的: 登记了却已经不用同步 Session 的模块要删掉, 否则这条例外会一直留着。
        """
        using_sync_session = {
            py_file.relative_to(_APP_ROOT).as_posix()
            for py_file in self._iter_py_files()
            if self._imports_sync_session(py_file)
        }
        allowed = set(self.SYNC_SESSION_ALLOWED)

        assert using_sync_session - allowed == set(), (
            f"这些模块 import 了同步 Session, 但没有登记为同步模块: {sorted(using_sync_session - allowed)}"
        )
        assert allowed - using_sync_session == set(), (
            f"白名单里这些模块已经不用同步 Session 了, 把它们删掉: {sorted(allowed - using_sync_session)}"
        )
        # 请求路径 (接口和中间件) 里一个都不能有
        assert not [path for path in using_sync_session if path.startswith(("api/", "core/"))]

    @pytest.mark.asyncio
    async def test_f1b_sync_ingestion_runs_off_the_event_loop(self, db_session, monkeypatch):
        """ingestion 是同步实现 (给线程和 Celery worker 用), 所以接口层的入口必须把它放进线程里跑 (M3-3)。

        这里直接看它在哪个线程上执行, 而不是去读源码里有没有 to_thread。
        """
        import threading

        from app.services import ingestion
        from app.services.document_service import DocumentService

        assert not inspect.iscoroutinefunction(ingestion.process_document)
        assert inspect.iscoroutinefunction(DocumentService._run_inline)

        ran_in = {}

        def _record_thread(doc_id, chunk_size, chunk_overlap):
            ran_in["thread"] = threading.get_ident()
            return ingestion.IngestResult(ingestion.STATUS_PROCESSED, 0)

        monkeypatch.setattr(DocumentService, "_process_inline", staticmethod(_record_thread))

        result = await DocumentService(db_session)._run_inline(doc_id=1)

        assert result.status == ingestion.STATUS_PROCESSED
        assert ran_in["thread"] != threading.get_ident(), "同步的入库逻辑跑在了事件循环所在的线程上"

    def test_f2_no_db_query_call(self):
        """禁止 db.query() 旧式同步查询（必须用 SQLAlchemy 2.0 select() 风格）"""
        hits = []
        for py_file in self._iter_py_files():
            try:
                lines = py_file.read_text(encoding="utf-8").split("\n")
            except Exception:
                continue
            for line_num, raw in enumerate(lines, 1):
                line = raw.strip()
                if line.startswith("#"):
                    continue
                if "db.query(" in raw or "self.db.query(" in raw:
                    hits.append(f"{py_file.name}:{line_num}")
        assert not hits, f"发现 db.query() 残留: {hits}"

    def test_f3_get_current_user_is_async(self):
        from app.api.dependencies import get_current_user

        assert inspect.iscoroutinefunction(get_current_user)

    def test_f4_get_current_user_optional_is_async(self):
        from app.api.dependencies import get_current_user_optional

        assert inspect.iscoroutinefunction(get_current_user_optional)

    def test_f5_get_current_admin_is_async(self):
        from app.api.dependencies import get_current_admin

        assert inspect.iscoroutinefunction(get_current_admin)


# ============================================================
#  G. 端到端 API 流程 (用 api_client + test_user fixture)
# ============================================================


class TestE2EApi:
    """注册 → 登录 → 创建KB → 列表 → 删除（走 ASGITransport，无需 uvicorn）"""

    @pytest.mark.asyncio
    async def test_g1_health_check_ok(self, api_client):
        resp = await api_client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        # 内存 SQLite 里 database 也应该是 ok
        assert body.get("data", {}).get("database") == "ok"

    @pytest.mark.asyncio
    async def test_g2_register_and_login_flow(self, api_client):
        """手动 register + login（不用 test_user fixture，因为要验证端点本身）"""
        import time as _t

        ts = str(int(_t.time() * 1000))
        uname = f"phase1_pytest_{ts}"
        email = f"{uname}@test.com"

        # register
        resp = await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": uname,
                "password": "Test123456",
                "confirm_password": "Test123456",
                "email": email,
            },
        )
        assert resp.status_code == 200, resp.text[:200]
        body = resp.json()
        assert body.get("success"), body
        access = body["data"]["access_token"]
        assert access and len(access) > 10

        # login (换一种方式拿 token)
        resp2 = await api_client.post(
            "/api/v1/auth/login",
            json={
                "username": uname,
                "password": "Test123456",
            },
        )
        assert resp2.status_code == 200, resp2.text[:200]
        access2 = resp2.json()["data"]["access_token"]
        assert access2

        # auth_headers
        h = {"Authorization": f"Bearer {access2}"}

        # me
        resp3 = await api_client.get("/api/v1/auth/me", headers=h)
        assert resp3.status_code == 200
        assert resp3.json()["data"]["username"] == uname

        # create KB
        resp4 = await api_client.post(
            "/api/v1/knowledge-bases",
            json={
                "name": f"Phase1 Pytest KB {ts}",
                "description": "pytest 测试",
            },
            headers=h,
        )
        assert resp4.status_code == 200, resp4.text[:200]
        kb_id = resp4.json()["data"]["id"]
        assert kb_id

        # list KBs
        resp5 = await api_client.get("/api/v1/knowledge-bases?page=1&page_size=10", headers=h)
        assert resp5.status_code == 200
        assert resp5.json()["data"]["total"] >= 1

        # detail
        resp6 = await api_client.get(f"/api/v1/knowledge-bases/{kb_id}", headers=h)
        assert resp6.status_code == 200

        # delete
        resp7 = await api_client.delete(f"/api/v1/knowledge-bases/{kb_id}", headers=h)
        assert resp7.status_code == 200

        # invalid token should be 401
        resp8 = await api_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": "Bearer invalid_token_xxx"},
        )
        assert resp8.status_code == 401

    @pytest.mark.asyncio
    async def test_g3_second_kb_lifecycle_isolated(self, api_client):
        """
        再跑一次独立的 KB 生命周期（不共享 g2 的用户），
        确保「多个 test function 的内存 DB 完全隔离」这个性质成立。

        注意：原本想直接用 test_user fixture 简化，但它依赖 db_session → importlib.reload(database)
        导致 Base 对象新旧引用不一致，setup 时偶尔出现 'no such table: users'。
        结论：phase 冒烟用例直接走 register/login 端点更稳定（ASGI app 自己会处理初始化顺序）。
        """
        import time as _t

        ts = str(int(_t.time() * 1000)) + "_b"
        uname = f"phase1b_{ts}"

        reg = await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": uname,
                "password": "Test123456",
                "confirm_password": "Test123456",
                "email": f"{uname}@test.com",
            },
        )
        assert reg.status_code == 200
        token = reg.json()["data"]["access_token"]
        h = {"Authorization": f"Bearer {token}"}

        # create
        resp = await api_client.post(
            "/api/v1/knowledge-bases",
            json={
                "name": "Phase1 Isolated 2",
                "description": "second test",
            },
            headers=h,
        )
        assert resp.status_code == 200
        kb_id = resp.json()["data"]["id"]

        # update
        resp2 = await api_client.put(
            f"/api/v1/knowledge-bases/{kb_id}",
            json={
                "name": "Phase1 Renamed 2",
            },
            headers=h,
        )
        assert resp2.status_code == 200

        # verify rename
        resp3 = await api_client.get(f"/api/v1/knowledge-bases/{kb_id}", headers=h)
        assert resp3.status_code == 200
        assert resp3.json()["data"]["name"] == "Phase1 Renamed 2"

        # delete
        resp4 = await api_client.delete(f"/api/v1/knowledge-bases/{kb_id}", headers=h)
        assert resp4.status_code == 200

        # 404 after delete (安全策略：删除他人 KB 返回 404，删除自己刚删的 KB 也应不可访问)
        resp5 = await api_client.get(f"/api/v1/knowledge-bases/{kb_id}", headers=h)
        assert resp5.status_code == 404


# ============================================================
#  H. Docker Compose 配置 (只读文件做结构检查, 不需要 Docker)
# ============================================================


class TestDockerCompose:
    """docker-compose.yml / docker/Dockerfile: 编排声明的东西要和应用实际的运行方式对得上。

    解析 YAML 之后看结构, 不在原文里数字符串 —— 以前 assert "rabbitmq" in content 能通过,
    只是因为文件头的注释里有一句「不需要 RabbitMQ」, 服务本身早删了 (M5-2)。
    """

    @pytest.fixture
    def compose_path(self):
        return _REPO_ROOT / "docker-compose.yml"

    @pytest.fixture
    def dockerfile_path(self):
        return _REPO_ROOT / "docker" / "Dockerfile"

    @pytest.fixture
    def compose(self, compose_path) -> dict:
        assert compose_path.exists(), f"docker-compose.yml 不在 {compose_path}"
        return yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    def test_h1_declares_the_services_the_stack_needs(self, compose):
        services = compose["services"]

        # 应用跑起来缺一不可: 数据库、缓存 / 消息队列、迁移、API、worker、定时任务
        assert {"postgres", "redis", "migrate", "api", "celery-worker", "celery-beat"} <= set(services)
        # 向量检索用 pgvector (M3-1); 消息队列就是 Redis, 不再带一个没人用的 RabbitMQ (M5-2)
        assert services["postgres"]["image"].startswith("pgvector/pgvector")
        assert services["redis"]["image"].startswith("redis")
        assert "rabbitmq" not in services

    def test_h2_api_starts_only_after_migrations_and_dependencies(self, compose):
        """先迁移、等数据库和 Redis 就绪, 再起 API (M3-8 / M5-2: 全新卷上一次启动成功)"""
        api = compose["services"]["api"]

        assert api["depends_on"]["migrate"] == {"condition": "service_completed_successfully"}
        assert api["depends_on"]["postgres"] == {"condition": "service_healthy"}
        assert api["depends_on"]["redis"] == {"condition": "service_healthy"}
        assert compose["services"]["migrate"]["command"][-1] == "app.migrate"

    def test_h3_healthchecks_declared(self, compose):
        """被 depends_on 等待的服务必须真的有健康检查, 否则 service_healthy 这个条件永远不成立"""
        services = compose["services"]

        for name in ("postgres", "redis", "celery-worker"):
            assert "healthcheck" in services[name], f"{name} 没有声明 healthcheck"

    def test_h4_app_environment(self, compose):
        """容器里的应用配置: 不开 DEBUG (M2-5), broker 是 Redis, 数据库是 PostgreSQL"""
        env = compose["services"]["api"]["environment"]

        assert env["APP_DEBUG"] == "false"
        assert env["CELERY_BROKER_URL"].startswith("redis://")
        assert env["DATABASE_URL"].startswith("postgresql+asyncpg://")
        # 口令和密钥从环境变量读 (compose 自动读同目录的 .env), 不写死在仓库里 (M2-10)
        assert "${POSTGRES_PASSWORD" in env["DATABASE_URL"]
        assert "${SECRET_KEY" in env["SECRET_KEY"]

    def test_h5_dockerfile_matches_what_compose_builds(self, compose, dockerfile_path):
        """compose 构建时引用的 Dockerfile 和构建阶段都真实存在; 最终镜像以非 root 用户运行 (M2-10)"""
        assert dockerfile_path.exists(), f"Dockerfile 不在 {dockerfile_path}"
        dockerfile = dockerfile_path.read_text(encoding="utf-8")

        stages = set(re.findall(r"^\s*FROM\s+\S+\s+AS\s+(\S+)", dockerfile, re.MULTILINE | re.IGNORECASE))
        builds = [
            service["build"] for service in compose["services"].values() if isinstance(service.get("build"), dict)
        ]
        assert builds, "compose 里没有任何服务声明 build"
        for build in builds:
            context = (_REPO_ROOT / build["context"]).resolve()
            assert context.is_dir(), f"构建上下文不存在: {build['context']}"
            assert (context / build["dockerfile"]).resolve() == dockerfile_path.resolve()
            assert build["target"] in stages, f"compose 要构建 {build['target']} 阶段, Dockerfile 里没有"

        # 最后生效的 USER 不能是 root
        users = re.findall(r"^\s*USER\s+(\S+)", dockerfile, re.MULTILINE)
        assert users, "Dockerfile 从未切换到非 root 用户"
        assert users[-1] not in ("root", "0")
