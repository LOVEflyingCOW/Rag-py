"""B1 · 单元测试 — OAuth state / nonce / 一次性授权码

对应模块: app.api.v1.oauth (state 存储的纯逻辑 + 完整的 login → callback → token 流程; 三方站点的 HTTP 调用全部用桩替换, 不触网)

D14 / M2-7 的回归测试:
  - state 一次性、绑定发起登录的那个浏览器 (HttpOnly Cookie)、过期即失效
  - 回调不再把 access_token / refresh_token 放在重定向 URL 上, 只带一个 60 秒有效、只能用一次的授权码
  - 三方身份按 oauth_accounts (provider + 三方用户 ID) 关联本地用户
"""

from __future__ import annotations

import base64
import json
import time

from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from sqlalchemy import select, text

from app.api.v1 import oauth
from app.core.clock import utcnow
from app.core.config import settings
from app.core.security import hash_token
from app.models.entities import OAuthAccount, OAuthAuthCode, RefreshToken, User


OAUTH = "/api/v1/oauth"
FRONTEND_CALLBACK = "https://app.example.com/oauth/callback"
GITHUB_USER = {"id": 4242, "login": "octo", "email": "octo@example.com"}
PROVIDER_ACCESS_TOKEN = "ghu_this-must-never-appear-in-a-redirect-url"


# ============================================================
#  工具
# ============================================================


def _id_token(payload: dict) -> str:
    """造一个带给定 claims 的 (没签名的) JWT; oauth 只解 payload 里的 nonce"""
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{encoded}.c2lnbmF0dXJl"


class _StubProvider:
    """替换 oauth 模块里的 httpx.AsyncClient: 记录对三方站点的调用, 返回预设响应 (不触网)"""

    def __init__(self, token_response: dict, user_response: dict):
        self.token_response = token_response
        self.user_response = user_response
        self.token_calls = []
        self.user_calls = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None, headers=None, **kwargs):
        self.token_calls.append({"url": url, "data": data, "headers": headers})
        return httpx.Response(200, json=self.token_response)

    async def get(self, url, headers=None, **kwargs):
        self.user_calls.append({"url": url, "headers": headers})
        return httpx.Response(200, json=self.user_response)


def _use_provider(monkeypatch, stub: _StubProvider) -> _StubProvider:
    """oauth.py 里是 httpx.AsyncClient(timeout=15): 把它换成桩 (桩自己就是那个 client)"""
    monkeypatch.setattr(oauth, "httpx", SimpleNamespace(AsyncClient=stub))
    return stub


def _configure(monkeypatch, provider: str, client_id: str) -> None:
    monkeypatch.setitem(oauth.PROVIDERS[provider], "client_id", client_id)
    monkeypatch.setitem(oauth.PROVIDERS[provider], "client_secret", "%s-client-secret" % provider)


@pytest.fixture
def github(monkeypatch) -> _StubProvider:
    """配置 GitHub provider, 并把三方站点的调用换成桩"""
    _configure(monkeypatch, "github", "github-client-id")
    monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE", "https://api.example.com/api/v1/oauth")
    monkeypatch.setattr(settings, "OAUTH_FRONTEND_CALLBACK_URL", FRONTEND_CALLBACK)
    return _use_provider(
        monkeypatch, _StubProvider({"access_token": PROVIDER_ACCESS_TOKEN, "token_type": "bearer"}, GITHUB_USER)
    )


@pytest.fixture
def state_store(monkeypatch) -> dict:
    """state 的内存存储从空开始 (只测内存降级路径的用例再配合 mock_redis_module)"""
    store = {}
    monkeypatch.setattr(oauth, "_auth_state", store)
    return store


async def _login(api_client, provider: str = "github") -> httpx.Response:
    """发起登录。返回 302 响应; 同时清掉 httpx 自动存下的 cookie, 之后由用例决定回调时带不带它"""
    resp = await api_client.get(f"{OAUTH}/{provider}/login")
    assert resp.status_code == 302, resp.text
    api_client.cookies.clear()
    return resp


def _state_of(resp: httpx.Response) -> str:
    return parse_qs(urlparse(resp.headers["location"]).query)["state"][0]


async def _callback(api_client, state: str, cookie_state, provider: str = "github", code: str = "provider-code-1"):
    headers = {} if cookie_state is None else {"Cookie": f"oauth_state={cookie_state}"}
    return await api_client.get(f"{OAUTH}/{provider}/callback", params={"code": code, "state": state}, headers=headers)


def _code_from_redirect(resp: httpx.Response) -> str:
    assert resp.status_code == 302, resp.text
    location = resp.headers["location"]
    assert location.startswith(FRONTEND_CALLBACK + "?")
    query = parse_qs(urlparse(location).query)
    assert set(query) == {"code"}
    return query["code"][0]


async def _auth_code_rows(db_session, code: str) -> list:
    table = OAuthAuthCode.__table__
    rows = (await db_session.execute(select(table).where(table.c.code_hash == hash_token(code)))).mappings().all()
    return [dict(row) for row in rows]


async def _role_names(db_session, user_id: int) -> set:
    rows = (
        await db_session.execute(
            text("SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id WHERE ur.user_id = :uid"),
            {"uid": user_id},
        )
    ).all()
    return {row[0] for row in rows}


# ============================================================
#  state 存储 (内存降级)
# ============================================================


class TestStateStore:
    async def test_state_roundtrip_needs_the_browser_cookie_and_is_single_use(self, state_store, mock_redis_module):
        await oauth._store_state("state-abc", "github", "nonce-xyz")

        # 带上发起登录的那个浏览器里的 cookie → 换回 nonce
        assert await oauth._consume_state("state-abc", "github", "state-abc") == "nonce-xyz"
        # state 一次性消费: 第二次必须返回 None (防重放), 存储里也不再有它
        assert await oauth._consume_state("state-abc", "github", "state-abc") is None
        assert state_store == {}

    @pytest.mark.parametrize("cookie_state", [None, "", "some-other-state"])
    async def test_state_without_the_matching_cookie_is_rejected(self, state_store, mock_redis_module, cookie_state):
        """拿到 state 值但没有那个 HttpOnly cookie (别的浏览器 / CSRF) → 拒绝"""
        await oauth._store_state("state-abc", "github", "nonce-xyz")
        assert await oauth._consume_state("state-abc", "github", cookie_state) is None

    async def test_state_is_bound_to_its_provider(self, state_store, mock_redis_module):
        await oauth._store_state("state-def", "github", "nonce-1")
        # 用 google 去消费 github 的 state → 拒绝, 并且这次 state 已经作废
        assert await oauth._consume_state("state-def", "google", "state-def") is None
        assert await oauth._consume_state("state-def", "github", "state-def") is None

    async def test_expired_state_is_rejected(self, state_store, mock_redis_module, monkeypatch):
        monkeypatch.setattr(oauth, "_STATE_TTL", 0)  # 立刻过期
        await oauth._store_state("state-old", "github", "nonce-2")
        assert await oauth._consume_state("state-old", "github", "state-old") is None

    async def test_state_is_kept_for_five_minutes(self, state_store, mock_redis_module):
        await oauth._store_state("state-ttl", "github", "nonce-3")
        expires_in = state_store["state-ttl"][1] - time.time()
        assert 299 < expires_in <= 300


class TestStateStoreWithRedis:
    """Redis 可用: state 写进 Redis (带 TTL), 回调落在别的进程上时也能校验"""

    async def test_state_is_shared_through_redis_and_deleted_after_use(self, redis_backend, state_store):
        await oauth._store_state("state-redis", "github", "nonce-redis")
        redis_key = "oauth:state:state-redis"

        assert await redis_backend.get(redis_key) == "github:nonce-redis"
        assert 1 <= await redis_backend.ttl(redis_key) <= 300

        state_store.clear()  # 回调落在另一个进程上: 内存里没有这个 state
        assert await oauth._consume_state("state-redis", "github", "state-redis") == "nonce-redis"
        assert await redis_backend.exists(redis_key) == 0
        assert await oauth._consume_state("state-redis", "github", "state-redis") is None


# ============================================================
#  id_token 里的 nonce
# ============================================================


def test_extract_id_token_nonce():
    assert oauth._extract_id_token_nonce(_id_token({"nonce": "abc123"})) == "abc123"


def test_extract_id_token_nonce_missing_claim():
    assert oauth._extract_id_token_nonce(_id_token({"sub": "user-1"})) is None


def test_extract_id_token_nonce_malformed():
    assert oauth._extract_id_token_nonce("not-a-jwt") is None
    assert oauth._extract_id_token_nonce("") is None
    assert oauth._extract_id_token_nonce(None) is None
    assert oauth._extract_id_token_nonce("a.!!!not-base64!!!.c") is None


# ============================================================
#  login → callback → token 完整流程
# ============================================================


class TestOAuthLogin:
    async def test_login_redirects_with_state_in_an_httponly_cookie(self, api_client, github):
        resp = await _login(api_client)

        state = _state_of(resp)
        assert len(state) >= 24
        location = urlparse(resp.headers["location"])
        assert (location.scheme, location.netloc, location.path) == ("https", "github.com", "/login/oauth/authorize")
        assert parse_qs(location.query) == {
            "client_id": ["github-client-id"],
            "redirect_uri": ["https://api.example.com/api/v1/oauth/github/callback"],
            "scope": ["read:user user:email"],
            "state": [state],
            "response_type": ["code"],
        }
        set_cookie = resp.headers["set-cookie"]
        assert set_cookie.startswith(f"oauth_state={state};")
        for attribute in ("HttpOnly", "Max-Age=300", "Path=/api/v1/oauth", "SameSite=lax"):
            assert attribute in set_cookie

    async def test_login_cookie_is_secure_outside_development(self, api_client, github, monkeypatch):
        monkeypatch.setattr(settings, "APP_ENV", "production")

        resp = await _login(api_client)

        set_cookie = resp.headers["set-cookie"]
        assert "Secure" in set_cookie and "HttpOnly" in set_cookie

    async def test_login_for_unconfigured_or_unknown_provider(self, api_client, monkeypatch):
        monkeypatch.setitem(oauth.PROVIDERS["github"], "client_id", "")
        unconfigured = await api_client.get(f"{OAUTH}/github/login")
        assert unconfigured.status_code == 400
        assert unconfigured.json() == {"detail": "OAuth2 github 未配置 (设置 OAUTH_GITHUB_CLIENT_ID)"}

        unknown = await api_client.get(f"{OAUTH}/linkedin/login")
        assert unknown.status_code == 400
        assert unknown.json() == {"detail": "Unsupported provider: linkedin"}

    async def test_status_lists_configured_providers(self, api_client, github, monkeypatch):
        _configure(monkeypatch, "google", "google-client-id")

        resp = await api_client.get(f"{OAUTH}/status")

        assert resp.status_code == 200
        assert resp.json() == {
            "available_providers": ["github", "google"],
            "configured": True,
            "frontend_callback_url": FRONTEND_CALLBACK,
            "token_endpoint": "/api/v1/oauth/token",
        }


class TestOAuthCallback:
    async def test_callback_needs_the_state_cookie(self, api_client, github):
        """D14: state 绑定浏览器 —— URL 上有正确的 state, 但不是发起登录的那个浏览器 → 400, 不去换令牌"""
        state = _state_of(await _login(api_client))

        resp = await _callback(api_client, state, cookie_state=None)

        assert resp.status_code == 400
        assert resp.json() == {"detail": "Invalid or expired state"}
        assert github.token_calls == []

    async def test_callback_rejects_a_state_that_was_never_issued(self, api_client, github):
        forged = "forged-state-value-000000"
        resp = await _callback(api_client, forged, cookie_state=forged)

        assert resp.status_code == 400
        assert resp.json() == {"detail": "Invalid or expired state"}
        assert github.token_calls == []

    async def test_callback_rejects_a_mismatched_state(self, api_client, github):
        state = _state_of(await _login(api_client))
        resp = await _callback(api_client, state, cookie_state="a-different-state-in-the-cookie")

        assert resp.status_code == 400
        assert resp.json() == {"detail": "Invalid or expired state"}
        assert github.token_calls == []

    async def test_callback_redirects_with_a_one_time_code_instead_of_tokens(self, api_client, db_session, github):
        """D14: 重定向 URL 上只有一个短效授权码, 三方 / 本站的令牌都不出现在里面; 账号按 (provider, uid) 绑定"""
        state = _state_of(await _login(api_client))

        resp = await _callback(api_client, state, cookie_state=state)

        code = _code_from_redirect(resp)
        assert len(code) >= 40
        for secret in (PROVIDER_ACCESS_TOKEN, "access_token", "refresh_token"):
            assert secret not in resp.headers["location"]
        # 用过的 state cookie 立刻作废
        assert "oauth_state=" in resp.headers["set-cookie"] and "Max-Age=0" in resp.headers["set-cookie"]

        # 和三方站点交换了 code, 并用换来的 access_token 取用户信息
        assert github.token_calls == [
            {
                "url": "https://github.com/login/oauth/access_token",
                "data": {
                    "client_id": "github-client-id",
                    "client_secret": "github-client-secret",
                    "code": "provider-code-1",
                    "redirect_uri": "https://api.example.com/api/v1/oauth/github/callback",
                    "grant_type": "authorization_code",
                },
                "headers": {"Accept": "application/json"},
            }
        ]
        assert github.user_calls == [
            {"url": "https://api.github.com/user", "headers": {"Authorization": f"Bearer {PROVIDER_ACCESS_TOKEN}"}}
        ]

        # 绑定关系在 oauth_accounts 里 (provider + 三方用户 ID), 新建的本地用户拿到默认角色 editor
        account = (await db_session.execute(select(OAuthAccount).where(OAuthAccount.provider == "github"))).scalar_one()
        user = await db_session.get(User, account.user_id)
        assert (account.provider, account.provider_uid) == ("github", "4242")
        assert (user.username, user.email) == ("github_4242", "octo@example.com")
        assert await _role_names(db_session, user.id) == {"editor"}

        # 授权码: 60 秒有效, 还没用过, 库里只存 SHA-256
        rows = await _auth_code_rows(db_session, code)
        assert len(rows) == 1
        assert rows[0]["user_id"] == user.id
        assert rows[0]["used_at"] is None
        assert timedelta(seconds=59) < rows[0]["expires_at"] - rows[0]["created_at"] <= timedelta(seconds=60)
        assert rows[0]["code_hash"] == hash_token(code)
        assert code not in [str(value) for value in rows[0].values()]

    async def test_callback_state_is_single_use(self, api_client, github):
        """同一个 state 重放回调 → 400, 不会再和三方交换一次 code"""
        state = _state_of(await _login(api_client))
        _code_from_redirect(await _callback(api_client, state, cookie_state=state))
        assert len(github.token_calls) == 1

        replay = await _callback(api_client, state, cookie_state=state, code="provider-code-replayed")

        assert replay.status_code == 400
        assert replay.json() == {"detail": "Invalid or expired state"}
        assert len(github.token_calls) == 1

    async def test_same_github_identity_maps_to_the_same_local_user(self, api_client, db_session, github):
        for code in ("provider-code-1", "provider-code-2"):
            state = _state_of(await _login(api_client))
            _code_from_redirect(await _callback(api_client, state, cookie_state=state, code=code))

        accounts = (
            await db_session.execute(select(OAuthAccount.provider_uid, OAuthAccount.user_id).order_by(OAuthAccount.id))
        ).all()
        assert [tuple(row) for row in accounts] == [("4242", accounts[0].user_id)]
        assert (await db_session.execute(select(User.username))).scalars().all() == ["github_4242"]

    async def test_google_callback_rejects_a_mismatched_nonce(self, api_client, db_session, monkeypatch):
        """M2-7: Google 在 id_token 里回传 nonce, 和发起登录时不一致 → 拒绝, 不签发授权码"""
        _configure(monkeypatch, "google", "google-client-id")
        monkeypatch.setattr(settings, "OAUTH_FRONTEND_CALLBACK_URL", FRONTEND_CALLBACK)
        stub = _use_provider(
            monkeypatch,
            _StubProvider(
                {"access_token": "ya29.provider", "id_token": _id_token({"nonce": "nonce-from-another-login"})},
                {"id": "google-user-77", "email": "someone@example.com"},
            ),
        )
        state = _state_of(await _login(api_client, provider="google"))

        rejected = await _callback(api_client, state, cookie_state=state, provider="google")

        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Invalid OIDC nonce"}
        assert (await db_session.execute(select(OAuthAuthCode.id))).scalars().all() == []

        # nonce 对得上 (和登录重定向 URL 上的那个一致) → 正常签发授权码
        login = await _login(api_client, provider="google")
        nonce = parse_qs(urlparse(login.headers["location"]).query)["nonce"][0]
        stub.token_response["id_token"] = _id_token({"nonce": nonce})
        state = _state_of(login)
        _code_from_redirect(await _callback(api_client, state, cookie_state=state, provider="google"))
        account = (await db_session.execute(select(OAuthAccount).where(OAuthAccount.provider == "google"))).scalar_one()
        assert (account.provider, account.provider_uid) == ("google", "google-user-77")


class TestOAuthTokenExchange:
    @staticmethod
    async def _auth_code(api_client) -> str:
        state = _state_of(await _login(api_client))
        return _code_from_redirect(await _callback(api_client, state, cookie_state=state))

    async def test_code_is_exchanged_once_for_real_tokens(self, api_client, db_session, github):
        code = await self._auth_code(api_client)

        exchanged = await api_client.post(f"{OAUTH}/token", json={"code": code})

        assert exchanged.status_code == 200, exchanged.text
        data = exchanged.json()["data"]
        assert data["token_type"] == "bearer"
        assert data["expires_in"] == settings.JWT_ACCESS_EXPIRE_MINUTES * 60
        assert data["user"]["username"] == "github_4242"
        assert data["access_token"] and data["refresh_token"]
        # 签出来的令牌真的能登录, 而且是那个 OAuth 新建的用户
        me = await api_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {data['access_token']}"})
        assert me.status_code == 200
        assert me.json()["data"]["username"] == "github_4242"
        stored_hashes = (await db_session.execute(select(RefreshToken.token_hash))).scalars().all()
        assert [hash_token(data["refresh_token"])] == stored_hashes

        replay = await api_client.post(f"{OAUTH}/token", json={"code": code})
        assert replay.status_code == 400
        assert replay.json() == {"detail": "授权码无效或已过期"}
        rows = await _auth_code_rows(db_session, code)
        assert rows[0]["used_at"] is not None

    async def test_unknown_code_is_rejected(self, api_client, github):
        resp = await api_client.post(f"{OAUTH}/token", json={"code": "x" * 43})

        assert resp.status_code == 400
        assert resp.json() == {"detail": "授权码无效或已过期"}

    async def test_too_short_code_fails_validation(self, api_client):
        resp = await api_client.post(f"{OAUTH}/token", json={"code": "short"})

        assert resp.status_code == 422

    async def test_expired_code_is_rejected(self, api_client, db_session, test_user):
        code = "expired-auth-code-" + "e" * 30
        db_session.add(
            OAuthAuthCode(code_hash=hash_token(code), user_id=test_user.id, expires_at=utcnow() - timedelta(seconds=1))
        )
        await db_session.commit()

        resp = await api_client.post(f"{OAUTH}/token", json={"code": code})

        assert resp.status_code == 400
        assert resp.json() == {"detail": "授权码无效或已过期"}

    async def test_code_issued_with_zero_ttl_is_already_expired(self, api_client, monkeypatch, github):
        """授权码的有效期就是 _AUTH_CODE_TTL 秒: 调成 0 → 刚签发就不能用"""
        monkeypatch.setattr(oauth, "_AUTH_CODE_TTL", 0)
        code = await self._auth_code(api_client)

        resp = await api_client.post(f"{OAUTH}/token", json={"code": code})

        assert resp.status_code == 400
        assert resp.json() == {"detail": "授权码无效或已过期"}
