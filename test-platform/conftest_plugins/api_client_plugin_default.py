"""默认 API Client 插件：httpx.AsyncClient + ASGITransport，真中间件假 TCP

通过本插件发出的请求会走完整的中间件栈 (限流 / 审计 / 指标 / 追踪 / 安全头)。
RAG-PY 的适配点 (新项目没有这些模块时会自动跳过):
  - 关闭限流: 测试本身会连续发几十个请求, 限流窗口会把用例打成 429。要测限流的用例
    用 rate_limit_enabled fixture (conftest 里定义) 把开关打开。
  - Celery 视为不可用 (mock_celery_module): 审计日志直接写库、文档当场处理。
    否则每个用例的第一次请求都会去探测 broker —— 本机没有 broker 时, Windows 上一次被拒绝的
    连接要等 2 秒, 加上重试每个用例的收尾要多等 8 秒; 在有 Redis 的 CI 上则会去碰真实的 broker。
    要测「投递到 Celery」这条路径的用例自己 patch task_dispatch (见 tests/integration/test_task_dispatch.py)。
  - 数据库依赖覆盖成当前用例的会话。
"""

from __future__ import annotations

import contextlib

from typing import AsyncGenerator

from conftest_plugins import import_attr


def _get_proj(cfg: dict, key: str, default):
    return (((cfg or {}).get("project") or {}).get(key)) or default


def register_fixtures(registry, cfg: dict) -> None:
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    settings_path = _get_proj(cfg, "settings_path", "app.core.config:settings")
    app_module_dotted = _get_proj(cfg, "app_module", "app") + ".main"
    main_app_attr = _get_proj(cfg, "main_app_attr", "app")
    task_dispatch_path = _get_proj(cfg, "task_dispatch_path", "app.core.task_dispatch")

    def mock_celery_module(monkeypatch):
        """Celery 不可用: 应用走本地兜底 (审计直接写库、文档当场处理), 不探测任何 broker"""
        import importlib

        task_dispatch = importlib.import_module(task_dispatch_path)
        monkeypatch.setattr(task_dispatch, "celery_available", lambda: False, raising=False)
        return task_dispatch

    async def api_client(
        db_session: AsyncSession,
        override_get_db,
        mock_redis_module,
        mock_celery_module,
        monkeypatch,
    ) -> AsyncGenerator[AsyncClient, None]:
        settings = import_attr(settings_path)

        for k, v in {
            "APP_DEBUG": False,
            "REDIS_URL": "redis://fake:6379/0",
            # 测试里不限流 (要测限流的用例会通过 rate_limit_enabled fixture 重新打开)
            "RATE_LIMIT_ENABLED": False,
            # 测试不碰登录锁定 (要测锁定的用例自己打开)
            "LOGIN_MAX_FAILURES": 0,
        }.items():
            if hasattr(settings, k):
                monkeypatch.setattr(settings, k, v)

        # 2) 懒加载 FastAPI app（不能模块级 import，否则提前初始化真 DB/Redis）
        m = __import__(app_module_dotted, fromlist=["*"])
        app = getattr(m, main_app_attr)

        # 3) override DB 依赖
        get_db_dep, _gen = override_get_db
        app.dependency_overrides[get_db_dep] = _gen

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield c
            # RAG-PY 适配点: 审计日志是在后台任务里写库的。关闭 client 之前等它们写完,
            # 否则可能落到下一个用例里 (业务表在每个用例结束时清空)。新项目没有这个函数就跳过。
            with contextlib.suppress(Exception):
                from app.core.middleware.audit import wait_for_pending_audit_writes

                await wait_for_pending_audit_writes(2.0)

        # 4) 清理 override
        app.dependency_overrides.pop(get_db_dep, None)

    registry.register("mock_celery_module", mock_celery_module, scope="function")
    registry.register("api_client", api_client, scope="function")
