"""Phase 5 测试: 可观测性 + 安全增强

测试覆盖:
  A. structlog JSON 日志 — 日志初始化、trace_id 上下文绑定
  B. TracingMiddleware — trace_id 注入、响应头
  C. Prometheus 指标 — 指标记录、/metrics 端点
  D. 健康探针 — liveness/readiness 分离、版本号各处一致
  E. OAuth2 — provider 配置、状态查询、未配置时 400 (状态码和正文都是精确的)
"""

from __future__ import annotations

import tomllib

from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest


# Py3.7 兼容: AsyncMock 在 Py3.8+ 才内置
try:
    from unittest.mock import AsyncMock
except ImportError:  # pragma: no cover - Py3.7 fallback

    class AsyncMock:  # type: ignore
        """最小化 AsyncMock shim (Py3.7)"""

        def __init__(self, *args, **kwargs):
            from unittest.mock import MagicMock

            self._mock = MagicMock(*args, **kwargs)

        async def __call__(self, *args, **kwargs):
            return self._mock(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._mock, name)

        def assert_called_once(self, *a, **kw):
            return self._mock.assert_called_once(*a, **kw)

        def assert_called(self, *a, **kw):
            return self._mock.assert_called(*a, **kw)

        def assert_not_called(self, *a, **kw):
            return self._mock.assert_not_called(*a, **kw)


from unittest.mock import AsyncMock, MagicMock, patch


@pytest.fixture(autouse=True)
async def _drain_audit_writes(monkeypatch):
    """用例结束前把审计中间件排在后台的写入做完。

    审计是发完响应之后在后台写的。不等它, 写入就落到用例结束之后 —— 那时业务表已经清空,
    记录可能写进下一个用例的数据库。

    参数里的 monkeypatch 不用来改东西, 只用来定顺序: fixture 按设置的逆序拆除, 依赖项总是后拆,
    所以本 fixture 收尾时 api_client 打的补丁还在 (Celery 被钉成不可用, 审计直接写库)。
    """
    yield
    from app.core.middleware.audit import wait_for_pending_audit_writes

    await wait_for_pending_audit_writes(timeout=5.0)


# ============================================================
#  A. structlog JSON 日志测试
# ============================================================


class TestStructlogLogging:
    """结构化日志测试"""

    def test_module_import(self):
        """模块可正常导入"""
        from app.core.logging import get_logger, setup_logging

        assert callable(setup_logging)
        assert callable(get_logger)

    def test_get_logger_returns_logger(self):
        """get_logger 返回 logger 实例"""
        from app.core.logging import get_logger

        log = get_logger("test")
        # structlog BoundLogger 或标准 logging.Logger
        assert log is not None
        assert hasattr(log, "info")
        assert hasattr(log, "error")

    def test_has_structlog_flag(self):
        """_HAS_STRUCTLOG 标志存在"""
        from app.core.logging import _HAS_STRUCTLOG

        assert isinstance(_HAS_STRUCTLOG, bool)

    def test_bind_request_context(self):
        """bind_request_context 返回 trace_id"""
        from app.core.logging import bind_request_context, clear_request_context

        trace_id = bind_request_context(
            method="GET",
            path="/api/v1/test",
        )
        assert trace_id is not None
        assert len(trace_id) > 0
        clear_request_context()

    def test_bind_request_context_with_custom_trace_id(self):
        """自定义 trace_id 被正确返回"""
        from app.core.logging import bind_request_context, clear_request_context

        trace_id = bind_request_context(trace_id="custom-trace-123")
        assert trace_id == "custom-trace-123"
        clear_request_context()

    def test_bind_user_context(self):
        """bind_user_context 不抛异常"""
        from app.core.logging import bind_user_context, clear_request_context

        bind_user_context(user_id=42, username="testuser")
        # 清理
        clear_request_context()

    def test_clear_request_context(self):
        """clear_request_context 不抛异常"""
        from app.core.logging import clear_request_context

        clear_request_context()  # 不应抛异常


# ============================================================
#  B. TracingMiddleware 测试
# ============================================================


class TestTracingMiddleware:
    """Tracing 中间件测试"""

    def test_module_import(self):
        """模块可导入"""
        from app.core.middleware.tracing import TracingMiddleware

        assert TracingMiddleware is not None

    @pytest.mark.asyncio
    async def test_trace_id_generated(self):
        """请求未带 X-Trace-ID 时自动生成"""
        from app.core.middleware.tracing import TracingMiddleware

        middleware = TracingMiddleware(app=MagicMock())

        # Mock request 和 call_next
        request = MagicMock()
        request.headers = {}
        request.url.path = "/api/v1/test"
        request.method = "GET"

        response = MagicMock()
        response.headers = {}

        call_next = AsyncMock(return_value=response)

        result = await middleware.dispatch(request, call_next)

        # 响应头应有 X-Trace-ID
        assert "X-Trace-ID" in result.headers
        assert len(result.headers["X-Trace-ID"]) > 0

    @pytest.mark.asyncio
    async def test_trace_id_preserved(self):
        """请求带 X-Trace-ID 时保留"""
        from app.core.middleware.tracing import TracingMiddleware

        middleware = TracingMiddleware(app=MagicMock())

        request = MagicMock()
        request.headers = {"X-Trace-ID": "my-trace-id"}
        request.url.path = "/api/v1/test"
        request.method = "POST"

        response = MagicMock()
        response.headers = {}

        call_next = AsyncMock(return_value=response)

        result = await middleware.dispatch(request, call_next)

        assert result.headers["X-Trace-ID"] == "my-trace-id"

    @pytest.mark.asyncio
    async def test_health_endpoints_skipped(self):
        """健康探针和指标端点 (/health*) 跳过 trace: 不绑定请求上下文, 也不写 X-Trace-ID"""
        from app.core.middleware import tracing as tracing_module
        from app.core.middleware.tracing import TracingMiddleware

        middleware = TracingMiddleware(app=MagicMock())

        for path in ["/health", "/health/ping", "/health/liveness", "/health/readiness", "/health/metrics"]:
            request = MagicMock()
            request.headers = {}
            request.url.path = path
            request.method = "GET"

            response = MagicMock()
            response.headers = {}

            call_next = AsyncMock(return_value=response)
            with (
                patch.object(tracing_module, "bind_request_context") as bind_context,
                patch.object(tracing_module, "clear_request_context") as clear_context,
            ):
                result = await middleware.dispatch(request, call_next)

            call_next.assert_awaited_once_with(request)
            assert "X-Trace-ID" not in result.headers, f"{path} 不应该带 X-Trace-ID"
            assert bind_context.call_count == 0, f"{path} 不应该绑定请求上下文"
            assert clear_context.call_count == 0

    @pytest.mark.asyncio
    async def test_trace_id_binds_request_context(self):
        """普通请求: 生成的 trace_id 同时写进日志上下文和响应头, 请求结束后上下文被清掉"""
        from app.core.middleware import tracing as tracing_module
        from app.core.middleware.tracing import TracingMiddleware

        middleware = TracingMiddleware(app=MagicMock())
        request = MagicMock()
        request.headers = {}
        request.url.path = "/api/v1/test"
        request.method = "GET"
        response = MagicMock()
        response.headers = {}

        with (
            patch.object(tracing_module, "bind_request_context") as bind_context,
            patch.object(tracing_module, "clear_request_context") as clear_context,
        ):
            result = await middleware.dispatch(request, AsyncMock(return_value=response))

        assert result.headers["X-Trace-ID"] == bind_context.call_args.kwargs["trace_id"]
        assert bind_context.call_args.kwargs["path"] == "/api/v1/test"
        clear_context.assert_called_once()

    def test_has_otel_flag(self):
        """_HAS_OTEL 标志存在"""
        from app.core.middleware.tracing import _HAS_OTEL

        assert isinstance(_HAS_OTEL, bool)


# ============================================================
#  C. Prometheus 指标测试
# ============================================================


class TestPrometheusMetrics:
    """Prometheus 指标测试"""

    def test_module_import(self):
        """模块可导入"""
        from app.core.metrics import (
            get_metrics,
            is_metrics_enabled,
            record_http_request,
            record_rag_query,
        )

        assert callable(record_http_request)
        assert callable(record_rag_query)
        assert callable(get_metrics)
        assert callable(is_metrics_enabled)

    def test_is_metrics_enabled(self):
        """is_metrics_enabled 返回 bool"""
        from app.core.metrics import is_metrics_enabled

        assert isinstance(is_metrics_enabled(), bool)

    def test_record_http_request_no_error(self):
        """record_http_request 不抛异常 (无 prometheus 时 no-op)"""
        from app.core.metrics import record_http_request

        record_http_request("GET", "/api/v1/test", 200, 0.05)
        record_http_request("POST", "/api/v1/auth/register", 201, 0.15)
        record_http_request("GET", "/api/v1/error", 500, 1.5)

    def test_record_rag_query_no_error(self):
        """record_rag_query 不抛异常"""
        from app.core.metrics import record_rag_query

        record_rag_query(kb_id=1, provider="deepseek", duration=0.8)
        record_rag_query(kb_id=2, provider="openai", duration=1.2)

    def test_record_retrieval_no_error(self):
        """record_retrieval 不抛异常"""
        from app.core.metrics import record_retrieval

        record_retrieval(kb_id=1, duration=0.05)

    def test_record_llm_no_error(self):
        """record_llm 不抛异常"""
        from app.core.metrics import record_llm

        record_llm(provider="deepseek", duration=0.5)

    def test_set_active_users(self):
        """set_active_users 不抛异常"""
        from app.core.metrics import set_active_users

        set_active_users(42)

    def test_set_db_pool_metrics(self):
        """set_db_pool_metrics 不抛异常"""
        from app.core.metrics import set_db_pool_metrics

        set_db_pool_metrics(in_use=5, pool_size=20)

    def test_set_cache_hit_rate(self):
        """set_cache_hit_rate 不抛异常"""
        from app.core.metrics import set_cache_hit_rate

        set_cache_hit_rate("kb", 0.85)

    def test_get_metrics_returns_data(self):
        """get_metrics 返回元组 (data, content_type)"""
        from app.core.metrics import get_metrics

        data, content_type = get_metrics()
        assert isinstance(data, (bytes, str))
        assert isinstance(content_type, str)

    @pytest.mark.asyncio
    async def test_metrics_endpoint(self):
        """/metrics 端点返回指标数据"""
        from app.api.health import metrics

        response = await metrics()
        assert response.status_code == 200
        assert "text" in response.media_type


# ============================================================
#  D. 健康探针测试
# ============================================================


class TestHealthProbes:
    """健康探针分离测试"""

    @pytest.mark.asyncio
    async def test_liveness(self):
        """存活探针返回 200"""
        from app.api.health import liveness

        result = await liveness()
        assert result["status"] == "alive"
        assert "timestamp" in result

    def test_liveness_route_exists(self):
        """/health/liveness 路由存在"""
        from app.api.health import router

        routes = [r.path for r in router.routes]
        assert "/health/liveness" in routes

    def test_readiness_route_exists(self):
        """/health/readiness 路由存在"""
        from app.api.health import router

        routes = [r.path for r in router.routes]
        assert "/health/readiness" in routes

    def test_metrics_route_exists(self):
        """/health/metrics 路由存在"""
        from app.api.health import router

        routes = [r.path for r in router.routes]
        assert "/health/metrics" in routes

    def test_ping_route_exists(self):
        """/health/ping 路由存在"""
        from app.api.health import router

        routes = [r.path for r in router.routes]
        assert "/health/ping" in routes

    def test_version_updated(self):
        """版本号已更新: 当前应用版本是 2.1.0, FastAPI 应用用的就是它 (根路径 / /docs / OpenAPI 报的是同一个)"""
        from app.core.config import APP_VERSION
        from app.main import app

        assert APP_VERSION == "2.1.0"
        assert app.version == APP_VERSION

    @pytest.mark.asyncio
    async def test_every_source_reports_the_application_version(self, api_client):
        """版本号只有一个 (D25): /health、/health/readiness、OpenAPI、pyproject.toml 报的都必须等于 APP_VERSION。

        以前三处各写各的 (0.6.0 / 2.0.0 / 3.0.0), 对外报哪个版本取决于问哪个接口。
        """
        from app.core.config import APP_VERSION

        reported = {
            "GET /": (await api_client.get("/")).json()["version"],
            "GET /health": (await api_client.get("/health")).json()["data"]["version"],
            "GET /health/readiness": (await api_client.get("/health/readiness")).json()["version"],
            "GET /openapi.json": (await api_client.get("/openapi.json")).json()["info"]["version"],
        }
        pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
        reported["pyproject.toml [project] version"] = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
            "version"
        ]

        mismatched = {source: version for source, version in reported.items() if version != APP_VERSION}
        assert mismatched == {}, f"这些地方报的版本和应用版本 ({APP_VERSION}) 不一致: {mismatched}"


# ============================================================
#  E. OAuth2 测试
# ============================================================


class TestOAuth2:
    """OAuth2 三方登录测试 (不发任何对外请求: provider 配置一律用 monkeypatch 钉死, 用例之间不串)"""

    def test_module_import(self):
        """模块可导入"""
        from app.api.v1.oauth import PROVIDERS, router

        assert router is not None
        assert "github" in PROVIDERS
        assert "google" in PROVIDERS

    def test_oauth_routes_exist(self):
        """OAuth 路由: 登录入口、回调、授权码换令牌、状态查询"""
        from app.api.v1.oauth import router

        assert [(r.path, tuple(sorted(r.methods))) for r in router.routes] == [
            ("/oauth/{provider}/login", ("GET",)),
            ("/oauth/{provider}/callback", ("GET",)),
            ("/oauth/token", ("POST",)),
            ("/oauth/status", ("GET",)),
        ]

    @pytest.mark.asyncio
    async def test_oauth_status(self, monkeypatch):
        """OAuth 状态查询: 配了 client_id 的 provider 才是「可用」的; 同时给出前端回跳地址和换令牌的入口"""
        from app.api.v1.oauth import PROVIDERS, oauth_status
        from app.core.config import settings

        for name in PROVIDERS:
            monkeypatch.setitem(PROVIDERS[name], "client_id", "")
        monkeypatch.setattr(settings, "OAUTH_FRONTEND_CALLBACK_URL", "https://front.example.com/oauth/callback")

        assert await oauth_status() == {
            "available_providers": [],
            "configured": False,
            "frontend_callback_url": "https://front.example.com/oauth/callback",
            "token_endpoint": "/api/v1/oauth/token",
        }

        monkeypatch.setitem(PROVIDERS["github"], "client_id", "github_test_client")
        result = await oauth_status()
        assert result["available_providers"] == ["github"]
        assert result["configured"] is True

    @pytest.mark.asyncio
    async def test_oauth_login_unsupported_provider(self):
        """不支持的 provider 返回 400"""
        from fastapi import HTTPException

        from app.api.v1.oauth import oauth_login

        with pytest.raises(HTTPException) as exc_info:
            await oauth_login("twitter")
        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Unsupported provider: twitter"

    @pytest.mark.asyncio
    async def test_oauth_login_not_configured(self, monkeypatch):
        """未配置 Client ID: 400, 提示里写明要设置哪个环境变量 (走不到生成 state / 跳转那一步)"""
        from fastapi import HTTPException

        from app.api.v1.oauth import PROVIDERS, oauth_login

        monkeypatch.setitem(PROVIDERS["github"], "client_id", "")

        with pytest.raises(HTTPException) as exc_info:
            await oauth_login("github")

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "OAuth2 github 未配置 (设置 OAUTH_GITHUB_CLIENT_ID)"

    @pytest.mark.asyncio
    async def test_oauth_login_not_configured_through_the_api(self, api_client, monkeypatch):
        """同一个限制走完整的请求栈: 400 + {"detail": ...}; 不种 Cookie, 也没有跳转"""
        from app.api.v1.oauth import PROVIDERS

        monkeypatch.setitem(PROVIDERS["google"], "client_id", "")

        resp = await api_client.get("/api/v1/oauth/google/login", follow_redirects=False)

        assert resp.status_code == 400
        assert resp.json() == {"detail": "OAuth2 google 未配置 (设置 OAUTH_GOOGLE_CLIENT_ID)"}
        assert "location" not in resp.headers
        assert "set-cookie" not in resp.headers

    @pytest.mark.asyncio
    async def test_oauth_login_redirects_and_binds_state_to_the_browser(self, api_client, monkeypatch):
        """配置好之后: 302 到三方授权页, state 同时写进 HttpOnly Cookie (回调时必须和 Cookie 里的一致)"""
        from app.api.v1.oauth import PROVIDERS
        from app.core.config import settings

        monkeypatch.setitem(PROVIDERS["github"], "client_id", "github_test_client")
        monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE", "https://app.example.com/api/v1/oauth")

        resp = await api_client.get("/api/v1/oauth/github/login", follow_redirects=False)

        assert resp.status_code == 302
        location = urlsplit(resp.headers["location"])
        assert (location.scheme, location.netloc, location.path) == ("https", "github.com", "/login/oauth/authorize")
        params = dict(parse_qsl(location.query))
        assert params["client_id"] == "github_test_client"
        assert params["redirect_uri"] == "https://app.example.com/api/v1/oauth/github/callback"
        assert params["response_type"] == "code"
        assert params["scope"] == "read:user user:email"
        assert len(params["state"]) >= 32
        assert "nonce" not in params  # nonce 只有 OIDC provider (Google) 才需要带给三方

        cookies = SimpleCookie()
        cookies.load(resp.headers["set-cookie"])
        state_cookie = cookies["oauth_state"]
        assert state_cookie.value == params["state"]
        assert state_cookie["httponly"] is True  # HttpOnly: 页面脚本读不到, state 只能由回调请求带回来
        assert state_cookie["path"] == "/api/v1/oauth"
        assert state_cookie["samesite"] == "lax"
        assert state_cookie["max-age"] == "300"
        assert state_cookie["secure"] == ""  # 测试环境不是 production; 线上才会加 Secure

    @pytest.mark.asyncio
    async def test_oauth_callback_invalid_state(self, monkeypatch):
        """回调带的 state 和浏览器 Cookie 里的对不上 (这里是没有 Cookie): 400, 不会去拿令牌"""
        from fastapi import HTTPException

        from app.api.v1.oauth import PROVIDERS, oauth_callback

        # 临时设置 client_id 以跳过 "not configured" 检查
        monkeypatch.setitem(PROVIDERS["github"], "client_id", "fake_client_id")

        mock_db = MagicMock()
        mock_request = MagicMock(cookies={})

        with (
            patch("app.api.v1.oauth.is_redis_available", return_value=True),
            patch("app.api.v1.oauth.get_redis_client") as mock_redis,
        ):
            mock_client = MagicMock()
            mock_client.get = AsyncMock(return_value=None)
            mock_redis.return_value = mock_client

            with pytest.raises(HTTPException) as exc_info:
                await oauth_callback(
                    provider="github",
                    code="fake_code",
                    state="invalid_state",
                    request=mock_request,
                    db=mock_db,
                )
            assert exc_info.value.status_code == 400
            assert exc_info.value.detail == "Invalid or expired state"
            mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_oauth_callback_unsupported_provider(self):
        """不支持的 provider 回调返回 400"""
        from fastapi import HTTPException

        from app.api.v1.oauth import oauth_callback

        mock_db = MagicMock()
        mock_request = MagicMock(cookies={})
        with pytest.raises(HTTPException) as exc_info:
            await oauth_callback(
                provider="twitter",
                code="code",
                state="state",
                request=mock_request,
                db=mock_db,
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Unsupported provider: twitter"


# ============================================================
#  F. 中间件注册测试
# ============================================================


class TestMiddlewareRegistration:
    """中间件注册完整性测试"""

    def test_all_middleware_exported(self):
        """所有中间件从 __init__ 导出"""
        from app.core.middleware import (
            AuditLogMiddleware,
            IdempotencyMiddleware,
            MetricsMiddleware,
            RateLimitMiddleware,
            SecurityHeadersMiddleware,
            TracingMiddleware,
        )

        # 确保都是类
        for mw in [
            RateLimitMiddleware,
            AuditLogMiddleware,
            SecurityHeadersMiddleware,
            IdempotencyMiddleware,
            TracingMiddleware,
            MetricsMiddleware,
        ]:
            assert isinstance(mw, type)

    def test_middleware_count(self):
        """中间件模块导出 6 个中间件"""
        from app.core.middleware import __all__

        middleware_names = [name for name in __all__ if name.endswith("Middleware")]
        assert len(middleware_names) == 6
