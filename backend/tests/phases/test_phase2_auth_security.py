"""Phase 2 验证测试 — 鉴权安全体系（真 pytest 版本）

改造点（vs 旧脚本版）:
  - 旧版: PASS/FAIL 计数器 + requests 打 127.0.0.1:8000 真服务 + if __name__
  - 新版:
      A/B/D    → 直接 import 检查（不依赖任何 fixture，不打网络）
      C/F/G/H/I → 用 api_client fixture (ASGITransport) + 一次性 SQLite
      E 限流   → 真的打开限流 (rate_limit_enabled fixture), 断言 429 和 X-RateLimit-* / Retry-After 头
      F 审计   → 断言 audit_logs 表里真有这一行、字段齐全、机密已打码 (没有 Celery worker 时中间件直接写库)

全程离线: 不连 Redis (走进程内降级), 不连 Celery broker, 不下载模型。

运行方式:
  cd backend
  python -m pytest tests/phases/test_phase2_auth_security.py -v
"""

from __future__ import annotations

import json
import time

import pytest

from app.core.config import settings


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
#  A. 安全核心 (security.py)
#  无 DB、无网络，直接跑
# ============================================================
class TestSecurityCore:
    """Argon2id 密码 + 双 Token + 黑名单"""

    def test_a1_argon2id_hash_prefix(self):
        from app.core.security import hash_password

        hashed = hash_password("TestPassword123")
        assert hashed.startswith("$argon2id$"), f"Argon2id 前缀错误: {hashed[:30]}"

    def test_a2_verify_correct_password(self):
        from app.core.security import hash_password, verify_password

        hashed = hash_password("TestPassword123")
        assert verify_password("TestPassword123", hashed)

    def test_a3_verify_wrong_password_fails(self):
        from app.core.security import hash_password, verify_password

        hashed = hash_password("TestPassword123")
        assert not verify_password("WrongPassword", hashed)

    def test_a4_access_token_created(self):
        from app.core.security import create_access_token

        access = create_access_token(42, "testuser", ["viewer"])
        assert access and len(access) > 50

    def test_a5_access_token_decode_user(self):
        from app.core.security import create_access_token, extract_user_from_token

        access = create_access_token(42, "testuser", ["viewer"])
        info = extract_user_from_token(access)
        assert info is not None
        assert info["user_id"] == 42
        assert info["username"] == "testuser"

    def test_a6_refresh_token_created(self):
        from app.core.security import create_refresh_token

        refresh = create_refresh_token(42)
        assert refresh and len(refresh) > 50

    def test_a7_refresh_token_decode(self):
        from app.core.security import create_refresh_token, extract_user_from_refresh_token

        refresh = create_refresh_token(42)
        info = extract_user_from_refresh_token(refresh)
        assert info is not None
        assert info["user_id"] == 42

    def test_a8_revoke_adds_to_blacklist(self):
        from app.core.security import (
            _blacklist,
            create_access_token,
            is_token_revoked,
            revoke_token,
        )

        access = create_access_token(42, "t", ["v"])
        try:
            revoke_token(access)
            assert is_token_revoked(access)
        finally:
            # 清理，不污染其他用例
            from app.core.security import _token_hash

            _blacklist.pop(_token_hash(access), None)

    def test_a9_revoked_token_returns_none(self):
        from app.core.security import (
            _blacklist,
            _token_hash,
            create_access_token,
            extract_user_from_token,
            revoke_token,
        )

        access = create_access_token(42, "t", ["v"])
        try:
            revoke_token(access)
            assert extract_user_from_token(access) is None
        finally:
            _blacklist.pop(_token_hash(access), None)

    def test_a10_token_hash_is_sha256_hex(self):
        from app.core.security import create_access_token, hash_token

        access = create_access_token(1, "x", [])
        h = hash_token(access)
        assert len(h) == 64
        int(h, 16)  # 是合法 hex，不抛错即通过

    def test_a11_decode_invalid_token_returns_none(self):
        from app.core.security import decode_token

        assert decode_token("invalid.token.here") is None

    def test_a12_refresh_not_usable_as_access(self):
        from app.core.security import create_refresh_token, extract_user_from_token

        refresh = create_refresh_token(42)
        assert extract_user_from_token(refresh) is None


# ============================================================
#  B. 实体模型 (auth 四表 + 两个关联表)
# ============================================================
class TestEntityModels:
    """RefreshToken / Role / Permission / AuditLog 表结构"""

    def test_b1_auth_tables_exist(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        tables = set(Base.metadata.tables.keys())
        required = {"refresh_tokens", "roles", "permissions", "audit_logs", "role_permissions", "user_roles"}
        missing = required - tables
        assert not missing, f"缺少表: {missing}"

    def test_b7_refresh_token_required_columns(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        cols = set(Base.metadata.tables["refresh_tokens"].columns.keys())
        required = {"id", "user_id", "token_hash", "expires_at", "revoked_at", "created_at"}
        assert required.issubset(cols), f"缺少字段: {required - cols}"

    def test_b8_audit_log_required_columns(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        cols = set(Base.metadata.tables["audit_logs"].columns.keys())
        required = {"id", "method", "path", "status_code", "ip_address", "response_time_ms"}
        assert required.issubset(cols), f"缺少字段: {required - cols}"


# ============================================================
#  D. RBAC (B 测过表存在，这里重点测字段)
# ============================================================
class TestRBAC:
    """Role + Permission + 两张关联表的字段结构"""

    def test_d1_role_has_name(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        assert "name" in Base.metadata.tables["roles"].columns

    def test_d2_permission_has_resource_action(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        cols = set(Base.metadata.tables["permissions"].columns.keys())
        assert "resource" in cols and "action" in cols

    def test_d3_role_permissions_has_fks(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        cols = set(Base.metadata.tables["role_permissions"].columns.keys())
        assert "role_id" in cols and "permission_id" in cols

    def test_d4_user_roles_has_fks(self):
        import app.models.entities  # noqa: F401

        from app.models.database import Base

        cols = set(Base.metadata.tables["user_roles"].columns.keys())
        assert "user_id" in cols and "role_id" in cols


# ============================================================
#  C. API 端点 双 Token 流程 (需要 api_client)
#  G. 安全响应头
#  H. 超大请求体
#  I. 负面测试
#  F. 审计日志
# ============================================================
class TestAuthEndpoints:
    """注册 → 登录 → 读我 → 刷新 → 登出 → 失效链路"""

    @pytest.mark.asyncio
    async def test_c_register_login_me_refresh_logout(self, api_client):
        ts = str(time.time_ns())
        uname = f"phase2_{ts}"
        email = f"{uname}@test.com"

        # C.1 注册
        reg = await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": uname,
                "password": "Test123456",
                "confirm_password": "Test123456",
                "email": email,
            },
        )
        assert reg.status_code == 200, reg.text[:200]
        reg_d = reg.json()["data"]
        access, refresh = reg_d["access_token"], reg_d["refresh_token"]  # noqa: F841  # 保留解包: 缺少 token 字段时应直接 KeyError
        assert reg_d["expires_in"] == 900  # C.2 expires_in = 15min

        # C.3 登录
        log = await api_client.post(
            "/api/v1/auth/login",
            json={
                "username": uname,
                "password": "Test123456",
            },
        )
        assert log.status_code == 200, log.text[:200]
        log_d = log.json()["data"]
        access2, refresh2 = log_d["access_token"], log_d["refresh_token"]

        # C.4 /me
        me = await api_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {access2}"})
        assert me.status_code == 200

        # C.5 refresh
        ref = await api_client.post("/api/v1/auth/refresh", json={"refresh_token": refresh2})
        assert ref.status_code == 200, ref.text[:200]
        ref_d = ref.json()["data"]
        new_access, new_refresh = ref_d["access_token"], ref_d["refresh_token"]
        assert new_access and new_refresh

        # C.6 refresh 轮换：旧 refresh_token 不可用
        ref_old = await api_client.post("/api/v1/auth/refresh", json={"refresh_token": refresh2})
        assert ref_old.status_code == 401

        # C.7 logout
        h = {"Authorization": f"Bearer {new_access}"}
        out = await api_client.post("/api/v1/auth/logout", json={"refresh_token": new_refresh}, headers=h)
        assert out.status_code == 200

        # C.8 logout 后 access 失效
        me2 = await api_client.get("/api/v1/auth/me", headers=h)
        assert me2.status_code == 401

    # ---------- G. 安全响应头 ----------
    @pytest.mark.asyncio
    async def test_g_security_headers(self, api_client):
        """每个响应 (包括健康探针和报错响应) 都带同一组安全头; HSTS 只在 HTTPS 下发"""
        expected = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "X-XSS-Protection": "1; mode=block",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
        }

        health = await api_client.get("/health")
        unauthorized = await api_client.get("/api/v1/auth/me")

        assert unauthorized.status_code == 401
        for resp in (health, unauthorized):
            for name, value in expected.items():
                assert resp.headers[name] == value, f"{name}: 期望 {value!r}, 实际 {resp.headers.get(name)!r}"
            assert "Strict-Transport-Security" not in resp.headers  # 测试客户端走的是 http

    # ---------- H. 请求体大小限制 ----------
    @pytest.mark.asyncio
    async def test_h_large_body_rejected(self, api_client):
        """请求体超过 10MB: 安全头中间件按 Content-Length 直接 413, 根本到不了路由; 正好等于上限的照常处理。"""
        from app.core.middleware.security import MAX_BODY_SIZE

        def _register_payload(padding: int) -> dict:
            return {
                "username": "large",
                # 弱口令: 请求只要到了路由, 就会被弱口令校验拦下返回 422 (正好用来区分 413 是谁给的)
                "password": "123456",
                "confirm_password": "123456",
                "large_field": "x" * padding,
            }

        def _content_length(resp) -> int:
            return int(resp.request.headers["content-length"])

        # 1) 超过上限
        oversized = await api_client.post("/api/v1/auth/register", json=_register_payload(MAX_BODY_SIZE))
        assert _content_length(oversized) > MAX_BODY_SIZE
        assert oversized.status_code == 413
        assert oversized.json() == {
            "success": False,
            "error": {"code": "PAYLOAD_TOO_LARGE", "message": "请求体过大, 最大 10MB"},
        }
        # 413 的请求没有被处理: 用户 large 不存在
        login = await api_client.post("/api/v1/auth/login", json={"username": "large", "password": "123456"})
        assert login.status_code == 401

        # 2) 边界: 请求体正好等于上限 → 不拦, 到了路由 (弱口令 → 422, 而不是 413)
        wrapper = _content_length(oversized) - MAX_BODY_SIZE  # JSON 外壳占的字节数
        at_limit = await api_client.post("/api/v1/auth/register", json=_register_payload(MAX_BODY_SIZE - wrapper))
        assert _content_length(at_limit) == MAX_BODY_SIZE
        assert at_limit.status_code == 422
        assert "密码过于简单" in at_limit.text

    # ---------- I. 负面测试 ----------
    @pytest.mark.asyncio
    async def test_i1_invalid_token_401(self, api_client):
        resp = await api_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": "Bearer invalid_token_xxx"},
        )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_i2_no_token_401(self, api_client):
        resp = await api_client.get("/api/v1/auth/me")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_i3_refresh_misused_as_access(self, api_client):
        from app.core.security import create_refresh_token

        rt = create_refresh_token(1)
        resp = await api_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {rt}"},
        )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_i4_duplicate_register_409(self, api_client):
        ts = str(time.time_ns())
        u = f"dup_{ts}"
        payload1 = {
            "username": u,
            "password": "Test123456",
            "confirm_password": "Test123456",
            "email": f"{u}@test.com",
        }
        r1 = await api_client.post("/api/v1/auth/register", json=payload1)
        assert r1.status_code == 200
        payload2 = dict(payload1)
        payload2["email"] = f"{u}_2@test.com"
        r2 = await api_client.post("/api/v1/auth/register", json=payload2)
        assert r2.status_code == 409

    @pytest.mark.asyncio
    async def test_i5_password_mismatch_422(self, api_client):
        """两次输入的密码不一致 → 422。

        两个密码都要够强: 弱口令会在更早的字段校验里被拦下 (原因变成了「密码过于简单」), 就测不到这条规则了。
        """
        u = f"mis_{time.time_ns()}"
        resp = await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": u,
                "password": "Str0ng-Pass-1",
                "confirm_password": "Str0ng-Pass-2",
                "email": f"{u}@test.com",
            },
        )
        assert resp.status_code == 422
        assert "两次输入的密码不一致" in resp.text
        assert "密码过于简单" not in resp.text

    # ---------- F. 审计日志 ----------
    @pytest.mark.asyncio
    async def test_f_audit_log_written_with_secrets_redacted(self, api_client, db_session):
        """审计中间件把每次 API 调用写进 audit_logs (没有 Celery worker 时直接写库), 机密一律打码。

        每一行都要能回答: 谁在什么时候对哪个接口做了什么、结果如何。
        这里的 User-Agent 带着唯一的用户名 —— 用来从表里认出本次用例发出的请求。
        """
        import uuid

        from collections import Counter

        from sqlalchemy import select

        from app.core.middleware.audit import wait_for_pending_audit_writes
        from app.models.entities.auth import AuditLog

        uname = f"audit_{time.time_ns()}"
        password = "Audit-Passw0rd!"
        user_agent = f"phase2-audit/{uname}"
        headers = {"User-Agent": user_agent}

        # 1) 注册: 请求体里有明文密码, 外加几个名字里带 token / secret 的字段 (大小写不限)
        reg = await api_client.post(
            "/api/v1/auth/register",
            headers=headers,
            json={
                "username": uname,
                "password": password,
                "confirm_password": password,
                "email": f"{uname}@t.com",
                "refresh_token": "refresh-must-not-leak",
                "ACCESS_TOKEN": "access-must-not-leak",
                "client_secret": "secret-must-not-leak",
                "note": "ordinary field",
            },
        )
        assert reg.status_code == 200, reg.text[:200]
        access = reg.json()["data"]["access_token"]
        refresh = reg.json()["data"]["refresh_token"]

        # 2) 登录  3) 带 token 调 /me  4) 刷新 (请求体里是 refresh_token)  5) 匿名调 /me
        # 6) 路径里带着 webhook 令牌  7)+8) 健康探针 (不该记)
        webhook_token = "whk_" + uuid.uuid4().hex
        responses = [
            await api_client.post(
                "/api/v1/auth/login", headers=headers, json={"username": uname, "password": password}
            ),
            await api_client.get("/api/v1/auth/me", headers={**headers, "Authorization": f"Bearer {access}"}),
            await api_client.post("/api/v1/auth/refresh", headers=headers, json={"refresh_token": refresh}),
            await api_client.get("/api/v1/auth/me", headers=headers),
            await api_client.post(
                f"/api/v1/integration/webhook/{webhook_token}", headers=headers, json={"query": "hi"}
            ),
            await api_client.get("/health", headers=headers),
            await api_client.get("/health/liveness", headers=headers),
        ]
        assert [r.status_code for r in responses] == [200, 200, 200, 401, 401, 200, 200]
        user_id = responses[1].json()["data"]["id"]

        # 审计是发完响应之后在后台写的: 等它落库
        await wait_for_pending_audit_writes()

        rows = (
            (await db_session.execute(select(AuditLog).where(AuditLog.user_agent == user_agent).order_by(AuditLog.id)))
            .scalars()
            .all()
        )
        # 健康探针没有记录; 其余每个请求一行 (后台写入完成的先后不定, 所以按内容比对, 不看顺序)
        assert Counter((r.method, r.path, r.status_code) for r in rows) == Counter(
            [
                ("POST", "/api/v1/auth/register", 200),
                ("POST", "/api/v1/auth/login", 200),
                ("GET", "/api/v1/auth/me", 200),
                ("POST", "/api/v1/auth/refresh", 200),
                ("GET", "/api/v1/auth/me", 401),
                ("POST", "/api/v1/integration/webhook/***", 401),  # 路径里的令牌被打码
            ]
        )
        by_request = {(r.method, r.path, r.status_code): r for r in rows}
        register = by_request[("POST", "/api/v1/auth/register", 200)]
        login = by_request[("POST", "/api/v1/auth/login", 200)]
        me = by_request[("GET", "/api/v1/auth/me", 200)]
        refresh_row = by_request[("POST", "/api/v1/auth/refresh", 200)]
        anonymous = by_request[("GET", "/api/v1/auth/me", 401)]
        webhook = by_request[("POST", "/api/v1/integration/webhook/***", 401)]

        # 谁: 没带 token 的请求记为匿名; 带了 token 就能对上用户
        assert (register.user_id, register.username) == (None, "anonymous")
        assert (login.user_id, login.username) == (None, "anonymous")
        assert (me.user_id, me.username) == (user_id, uname)
        assert (anonymous.user_id, anonymous.username) == (None, "anonymous")

        # 从哪、用什么、结果如何、花了多久
        for row in rows:
            assert row.ip_address == "127.0.0.1"
            assert row.user_agent == user_agent
            assert row.response_time_ms >= 0
            assert row.created_at is not None

        # 请求体: 字段名里带 password / token / secret 的值一律是 ***, 其余字段原样保留
        assert json.loads(register.request_body) == {
            "username": uname,
            "password": "***",
            "confirm_password": "***",
            "email": f"{uname}@t.com",
            "refresh_token": "***",
            "ACCESS_TOKEN": "***",
            "client_secret": "***",
            "note": "ordinary field",
        }
        assert json.loads(login.request_body) == {"username": uname, "password": "***"}
        assert json.loads(refresh_row.request_body) == {"refresh_token": "***"}
        assert json.loads(webhook.request_body) == {"query": "hi"}
        assert me.request_body is None  # GET 请求没有请求体
        assert anonymous.request_body is None

        # 任何字段里都找不到这些机密 (D15: 以前 refresh_token 是明文入库的)
        secrets = [
            password,
            access,
            refresh,
            "refresh-must-not-leak",
            "access-must-not-leak",
            "secret-must-not-leak",
            webhook_token,
        ]
        for row in rows:
            stored = " ".join(
                str(getattr(row, column) or "") for column in ("username", "path", "request_body", "user_agent")
            )
            for secret in secrets:
                assert secret not in stored, f"{secret!r} 出现在审计记录 {row.method} {row.path} 里"

        # 健康探针频率极高, 没有审计价值: 表里一条都没有
        every_path = (await db_session.execute(select(AuditLog.path))).scalars().all()
        assert [path for path in every_path if path.startswith("/health")] == []


# ============================================================
#  E. 限流 (滑动窗口; Redis 不可用时走进程内存 —— 测试里就是这条路径)
# ============================================================
class TestRateLimiting:
    """限流中间件 (app.core.middleware.rate_limit.py)。

    api_client 默认把限流关了 (别的用例会连着发请求); 这里用 rate_limit_enabled 把它打开,
    再把额度调小 —— 默认匿名 30 次 / 分钟, 要打 31 次才看得到 429。
    """

    LIST_KBS = "/api/v1/knowledge-bases"  # 匿名也能访问 (只列公开库): 额度内一律 200

    @pytest.fixture
    def limits(self, monkeypatch):
        """设一组小额度, 窗口固定 60 秒; 返回设置后的策略表"""
        window = 60

        def _set(*, anonymous: int, authenticated: int) -> dict:
            monkeypatch.setattr(settings, "RATE_LIMIT_ANONYMOUS", anonymous)
            monkeypatch.setattr(settings, "RATE_LIMIT_AUTHENTICATED", authenticated)
            monkeypatch.setattr(settings, "RATE_LIMIT_ADMIN", 600)
            monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", window)
            return {"anonymous": anonymous, "authenticated": authenticated, "window": window}

        return _set

    @staticmethod
    async def _register(api_client, username: str) -> dict:
        """通过接口注册一个新用户 (默认 editor 角色), 返回带 Authorization 的请求头"""
        resp = await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": username,
                "password": "Test123456",
                "confirm_password": "Test123456",
                "email": f"{username}@t.com",
            },
        )
        assert resp.status_code == 200, resp.text[:200]
        return {"Authorization": "Bearer %s" % resp.json()["data"]["access_token"]}

    @pytest.mark.asyncio
    async def test_e1_anonymous_requests_get_429_at_the_limit(self, api_client, rate_limit_enabled, limits):
        """匿名请求 (按客户端 IP 分桶): 额度内 200, 用完之后 429; Remaining 逐次递减到 0"""
        policy = limits(anonymous=4, authenticated=50)

        responses = [await api_client.get(self.LIST_KBS) for _ in range(policy["anonymous"] + 2)]

        assert [r.status_code for r in responses] == [200] * policy["anonymous"] + [429, 429]
        assert [r.headers["X-RateLimit-Limit"] for r in responses] == ["4"] * len(responses)
        assert [r.headers["X-RateLimit-Remaining"] for r in responses] == ["3", "2", "1", "0", "0", "0"]

    @pytest.mark.asyncio
    async def test_e2_authenticated_requests_have_their_own_bucket(
        self, api_client, rate_limit_enabled, limits, test_user
    ):
        """已登录请求按用户分桶, 额度单独算: 一个用户用完了, 不影响另一个用户"""
        policy = limits(anonymous=50, authenticated=3)
        other_headers = await self._register(api_client, f"rl_{time.time_ns()}")  # 注册本身是匿名请求

        responses = [
            await api_client.get(self.LIST_KBS, headers=test_user.auth_headers)
            for _ in range(policy["authenticated"] + 1)
        ]

        assert [r.status_code for r in responses] == [200, 200, 200, 429]
        assert [r.headers["X-RateLimit-Limit"] for r in responses] == ["3"] * 4
        assert [r.headers["X-RateLimit-Remaining"] for r in responses] == ["2", "1", "0", "0"]

        other = await api_client.get(self.LIST_KBS, headers=other_headers)
        assert (other.status_code, other.headers["X-RateLimit-Limit"], other.headers["X-RateLimit-Remaining"]) == (
            200,
            "3",
            "2",
        )

    @pytest.mark.asyncio
    async def test_e3_429_response_tells_the_client_when_to_retry(self, api_client, rate_limit_enabled, limits):
        """限额头的含义: Limit 额度 / Remaining 剩余 / Reset 窗口结束的 unix 时间戳 / Retry-After 还要等几秒"""
        policy = limits(anonymous=2, authenticated=50)

        sent_at = time.time()
        first = await api_client.get(self.LIST_KBS)
        returned_at = time.time()
        second = await api_client.get(self.LIST_KBS)
        blocked = await api_client.get(self.LIST_KBS)

        assert (first.status_code, second.status_code, blocked.status_code) == (200, 200, 429)
        # 放行的响应: Reset = 这次请求的时间 + 窗口 (取整到秒); 没有 Retry-After
        reset = int(first.headers["X-RateLimit-Reset"])
        assert int(sent_at + policy["window"]) <= reset <= int(returned_at + policy["window"])
        assert "Retry-After" not in first.headers

        assert blocked.json() == {
            "success": False,
            "error": {"code": "RATE_LIMIT_EXCEEDED", "message": "请求过于频繁，请稍后重试"},
            "detail": "Rate limit: 2 requests per 60s",
        }
        assert blocked.headers["X-RateLimit-Limit"] == "2"
        assert blocked.headers["X-RateLimit-Remaining"] == "0"
        # 滑动窗口: 最早的那条请求滑出窗口时额度恢复, 所以 Reset 还是那个时刻
        assert blocked.headers["X-RateLimit-Reset"] == first.headers["X-RateLimit-Reset"]
        retry_after = int(blocked.headers["Retry-After"])
        assert 1 <= retry_after <= policy["window"]
        assert abs(reset - time.time() - retry_after) < 2

    @pytest.mark.asyncio
    async def test_e4_invalid_tokens_share_the_anonymous_bucket(
        self, api_client, rate_limit_enabled, limits, test_user
    ):
        """D4: 校验不过的令牌不算登录, 和不带令牌的请求共用按 IP 的匿名桶。

        以前不验令牌、按令牌字符串分桶: 每个请求换一个长字符串就是一个新桶, 限流等于没有。
        """
        limits(anonymous=3, authenticated=50)
        forged = [{"Authorization": f"Bearer {token}"} for token in ("not-a-jwt", "x" * 64, "y" * 64)]

        plain = await api_client.get(self.LIST_KBS)
        forged_a = await api_client.get(self.LIST_KBS, headers=forged[0])
        forged_b = await api_client.get(self.LIST_KBS, headers=forged[1])

        assert (plain.status_code, forged_a.status_code, forged_b.status_code) == (200, 200, 200)
        assert [r.headers["X-RateLimit-Limit"] for r in (plain, forged_a, forged_b)] == ["3", "3", "3"]
        assert [r.headers["X-RateLimit-Remaining"] for r in (plain, forged_a, forged_b)] == ["2", "1", "0"]

        # 匿名桶已满: 再换一个令牌字符串也不会得到新桶
        blocked = await api_client.get(self.LIST_KBS, headers=forged[2])
        assert blocked.status_code == 429

        # 真令牌走自己的桶, 不受匿名桶影响
        real = await api_client.get(self.LIST_KBS, headers=test_user.auth_headers)
        assert (real.status_code, real.headers["X-RateLimit-Limit"], real.headers["X-RateLimit-Remaining"]) == (
            200,
            "50",
            "49",
        )

    @pytest.mark.asyncio
    async def test_e5_health_endpoints_are_exempt(self, api_client, rate_limit_enabled, limits):
        """D11: /health* 不限流 —— 探针按固定频率轮询, 被限流返回 429 会被判定为故障并触发重启"""
        policy = limits(anonymous=3, authenticated=50)

        # 16 次探针, 远超匿名额度。readiness 是 503: 测试环境里 Redis 不可用 (不是 429)
        probes = [
            await api_client.get(path)
            for path in ["/health", "/health/ping", "/health/liveness", "/health/readiness"] * 4
        ]
        assert [r.status_code for r in probes] == [200, 200, 200, 503] * 4
        for probe in probes:
            assert [name for name in probe.headers if name.lower().startswith("x-ratelimit-")] == []

        # 探针没有消耗额度: 受限接口仍然从满额开始, 到第 4 个才被拒 (说明这个用例里限流是开着的)
        limited = [await api_client.get(self.LIST_KBS) for _ in range(policy["anonymous"] + 1)]
        assert [r.status_code for r in limited] == [200, 200, 200, 429]
        assert limited[0].headers["X-RateLimit-Remaining"] == "2"
