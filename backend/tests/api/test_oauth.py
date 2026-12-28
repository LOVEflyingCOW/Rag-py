"""B3 · API 契约测试 — OAuth2 授权码登录 (不访问任何三方服务)

    GET  /api/v1/oauth/status                     — 已配置的 provider
    GET  /api/v1/oauth/{provider}/login           — 302 到授权页; state 绑定在 HttpOnly Cookie 里
    GET  /api/v1/oauth/{provider}/callback        — 校验 state → 换 token → 取用户信息 → 带一次性授权码跳回前端
    POST /api/v1/oauth/token                      — 前端用授权码换 access_token / refresh_token

三方接口 (GitHub 的 token / userinfo) 用假的 httpx 客户端替掉, 其余都是真实路由 + 中间件 + 数据库。
"""

from __future__ import annotations

import json

from urllib.parse import parse_qs, urlparse

import pytest


OAUTH_PREFIX = "/api/v1/oauth"
FRONTEND_CALLBACK = "http://test-frontend/oauth/callback"
GITHUB_USER = {"id": 987654, "login": "octocat", "email": "octo@example.com"}


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class _FakeAsyncClient:
    """顶替 oauth.py 里的 httpx.AsyncClient: 记录请求, 返回预设的三方响应"""

    calls: list[tuple[str, str]] = []

    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None, headers=None):
        _FakeAsyncClient.calls.append(("POST", url))
        assert data["grant_type"] == "authorization_code"
        return _FakeResponse({"access_token": "ghu_fake_access_token", "token_type": "bearer"})

    async def get(self, url, headers=None):
        _FakeAsyncClient.calls.append(("GET", url))
        assert headers["Authorization"] == "Bearer ghu_fake_access_token"
        return _FakeResponse(GITHUB_USER)


@pytest.fixture
def configured_github(monkeypatch):
    """把 github 配置成「已配置」, 并把三方接口换成假的"""
    import types

    import app.api.v1.oauth as oauth_module

    from app.core.config import settings

    monkeypatch.setitem(oauth_module.PROVIDERS["github"], "client_id", "test-client-id")
    monkeypatch.setitem(oauth_module.PROVIDERS["github"], "client_secret", "test-client-secret")
    monkeypatch.setattr(settings, "OAUTH_FRONTEND_CALLBACK_URL", FRONTEND_CALLBACK)
    _FakeAsyncClient.calls = []
    fake_httpx = types.SimpleNamespace(AsyncClient=_FakeAsyncClient)
    monkeypatch.setattr(oauth_module, "httpx", fake_httpx)
    return _FakeAsyncClient


def _state_from(location: str) -> str:
    return parse_qs(urlparse(location).query)["state"][0]


class TestOAuthStatusAndLogin:
    async def test_status_lists_no_provider_when_nothing_is_configured(self, api_client):
        r = await api_client.get(f"{OAUTH_PREFIX}/status")
        assert r.status_code == 200, r.text
        assert r.json() == {
            "available_providers": [],
            "configured": False,
            "frontend_callback_url": "http://localhost:5173/oauth/callback",
            "token_endpoint": "/api/v1/oauth/token",
        }

    async def test_login_for_an_unconfigured_provider_is_400(self, api_client):
        r = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        assert r.status_code == 400, r.text
        assert "未配置" in r.json()["detail"]

    async def test_login_for_an_unknown_provider_is_400(self, api_client):
        r = await api_client.get(f"{OAUTH_PREFIX}/dropbox/login", follow_redirects=False)
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Unsupported provider: dropbox"

    async def test_login_redirects_with_the_state_bound_to_an_httponly_cookie(self, api_client, configured_github):
        r = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        assert r.status_code == 302, r.text

        location = urlparse(r.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == "https://github.com/login/oauth/authorize"
        query = parse_qs(location.query)
        assert query["client_id"] == ["test-client-id"]
        assert query["redirect_uri"] == ["http://localhost:8000/api/v1/oauth/github/callback"]
        assert query["response_type"] == ["code"]
        state = query["state"][0]
        assert len(state) >= 24

        set_cookie = r.headers["set-cookie"]
        assert f"oauth_state={state};" in set_cookie
        for attribute in ("HttpOnly", "SameSite=lax", "Path=/api/v1/oauth", "Max-Age=300"):
            assert attribute in set_cookie, set_cookie

    async def test_each_login_gets_its_own_state(self, api_client, configured_github):
        first = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        second = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        assert _state_from(first.headers["location"]) != _state_from(second.headers["location"])


class TestOAuthCallback:
    async def test_callback_without_the_matching_cookie_is_rejected_before_any_outbound_call(
        self, api_client, configured_github
    ):
        login = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        state = _state_from(login.headers["location"])

        # 攻击者拿着别人的 state 回调, 但浏览器里没有 (或不是) 对应的 Cookie
        r = await api_client.get(
            f"{OAUTH_PREFIX}/github/callback",
            params={"code": "forged-code", "state": state},
            headers={"Cookie": "oauth_state=not-the-one-that-was-issued"},
            follow_redirects=False,
        )
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Invalid or expired state"
        assert _FakeAsyncClient.calls == []

    async def test_callback_state_belongs_to_one_provider(self, api_client, configured_github, monkeypatch):
        import app.api.v1.oauth as oauth_module

        login = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        state = _state_from(login.headers["location"])
        monkeypatch.setitem(oauth_module.PROVIDERS["google"], "client_id", "google-test-id")
        monkeypatch.setitem(oauth_module.PROVIDERS["google"], "client_secret", "google-test-secret")

        r = await api_client.get(
            f"{OAUTH_PREFIX}/google/callback", params={"code": "x", "state": state}, follow_redirects=False
        )
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Invalid or expired state"
        assert _FakeAsyncClient.calls == []

    async def test_full_flow_returns_a_one_time_code_and_then_tokens(self, api_client, configured_github):
        # 1) 发起登录 (api_client 的 cookie 罐会像浏览器一样记住 Set-Cookie)
        login = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
        state = _state_from(login.headers["location"])

        # 2) 三方带着 code + state 回调
        callback = await api_client.get(
            f"{OAUTH_PREFIX}/github/callback",
            params={"code": "gh-authorization-code", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 302, callback.text
        location = urlparse(callback.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == FRONTEND_CALLBACK
        # URL 上只有一次性授权码, 没有任何令牌; state Cookie 随即作废
        query = parse_qs(location.query)
        assert list(query) == ["code"]
        raw_code = query["code"][0]
        assert len(raw_code) >= 40
        assert 'oauth_state="";' in callback.headers["set-cookie"] or "oauth_state=;" in callback.headers["set-cookie"]
        assert [url for method, url in _FakeAsyncClient.calls if method == "POST"] == [
            "https://github.com/login/oauth/access_token"
        ]

        # 3) 前端拿授权码换令牌
        r = await api_client.post(f"{OAUTH_PREFIX}/token", json={"code": raw_code})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["expires_in"] == 900
        assert data["user"]["username"] == "github_987654"
        assert data["access_token"] and data["refresh_token"]

        # 新建的三方登录用户有默认角色 (没有角色的用户在权限检查里是默认拒绝的)
        kb = await api_client.post(
            "/api/v1/knowledge-bases",
            json={"name": "oauth-user-kb"},
            headers={"Authorization": f"Bearer {data['access_token']}"},
        )
        assert kb.status_code == 200, kb.text

        # 4) 授权码只能用一次
        again = await api_client.post(f"{OAUTH_PREFIX}/token", json={"code": raw_code})
        assert again.status_code == 400, again.text
        assert again.json()["detail"] == "授权码无效或已过期"

    async def test_second_login_for_the_same_provider_account_reuses_the_user(
        self, api_client, configured_github, db_session
    ):
        from sqlalchemy import func, select

        from app.models.entities.user import User

        tokens = []
        for _ in range(2):
            login = await api_client.get(f"{OAUTH_PREFIX}/github/login", follow_redirects=False)
            callback = await api_client.get(
                f"{OAUTH_PREFIX}/github/callback",
                params={"code": "gh-code", "state": _state_from(login.headers["location"])},
                follow_redirects=False,
            )
            code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
            tokens.append((await api_client.post(f"{OAUTH_PREFIX}/token", json={"code": code})).json()["data"])

        assert tokens[0]["user"]["id"] == tokens[1]["user"]["id"]
        assert (await db_session.execute(select(func.count()).select_from(User))).scalar() == 1


class TestOAuthTokenEndpoint:
    async def test_unknown_code_is_400(self, api_client):
        r = await api_client.post(f"{OAUTH_PREFIX}/token", json={"code": "x" * 43})
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "授权码无效或已过期"

    async def test_code_shorter_than_20_chars_is_a_validation_error(self, api_client):
        r = await api_client.post(f"{OAUTH_PREFIX}/token", json={"code": "too-short"})
        assert r.status_code == 422, r.text
        body = r.json()
        assert body["success"] is False
        assert body["details"]["errors"][0]["loc"] == ["body", "code"]


class TestNonceExtraction:
    def test_nonce_is_read_from_the_id_token_payload_only(self):
        from app.api.v1.oauth import _extract_id_token_nonce

        def id_token(payload: dict) -> str:
            import base64

            body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
            return f"eyJhbGciOiJSUzI1NiJ9.{body}.signature"

        assert _extract_id_token_nonce(id_token({"nonce": "abc"})) == "abc"
        assert _extract_id_token_nonce(id_token({"sub": "user"})) is None
        assert _extract_id_token_nonce("not-a-jwt") is None
