"""B2 · 集成测试 — Rate Limit 滑动窗口 / 登录失败锁定

被测对象: app.core.middleware.rate_limit (限流中间件) + app.api.v1.auth 的登录失败计数。
请求通过 api_client (httpx.AsyncClient over ASGITransport) 发出, 走完整的中间件栈; rate_limit_enabled 把 api_client 默认关掉的限流打开。

D4 / D11 / M2-2 的回归测试:
  - 匿名额度 N: 前 N 次放行, 第 N+1 次 429, 带X-RateLimit-Limit / Remaining / Reset 和 Retry-After
  - 窗口是滑动的: 过了一个窗口, 额度恢复
  - /health/* 不限流, 也不消耗匿名额度 (健康探针被 429 会被 K8s 判成故障)
  - 有效令牌按「用户」分桶 (不是按令牌字符串), 和匿名桶互不影响
  - 无效令牌 (乱写的 / 过期的 / 签名不对的 / 拿 refresh 当 access) 一律落回匿名桶:
    以前不校验令牌、按令牌哈希分桶, 每个请求随便换一个长字符串就能拿到一个新桶
  - 登录连续失败 LOGIN_MAX_FAILURES 次后锁定: 429 + Retry-After, 锁定期内密码对了也进不来; 按账号计数, 不影响别人
  - Redis 可用时走 Lua 脚本的滑动窗口, 限流结果一致, key 带 TTL
"""

from __future__ import annotations

import asyncio
import time
import uuid

import jwt
import pytest

from app.core.config import settings
from app.core.middleware import rate_limit
from app.core.security import create_access_token, create_refresh_token


PROBE = "/api/v1/chat/provider"  # 公开接口, 不查库: 用来数匿名请求
ME = "/api/v1/auth/me"  # 需要登录: 用来数已登录用户的请求
AUTH = "/api/v1/auth"
PASSWORD = "Test123456"


@pytest.fixture
def limited(api_client, rate_limit_enabled, monkeypatch):
    """限流打开, 阈值调成本文件里各用例断言的数: 匿名 5 / 已登录 8 / 管理员 20, 窗口 60 秒"""
    monkeypatch.setattr(settings, "RATE_LIMIT_ANONYMOUS", 5)
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTHENTICATED", 8)
    monkeypatch.setattr(settings, "RATE_LIMIT_ADMIN", 20)
    monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60)
    return api_client


async def _burst(client, count: int, path: str = PROBE, headers=None) -> list:
    return [await client.get(path, headers=headers) for _ in range(count)]


def _assert_rate_limit_headers(resp, limit: int, remaining: int, window: int) -> None:
    assert resp.headers["X-RateLimit-Limit"] == str(limit)
    assert resp.headers["X-RateLimit-Remaining"] == str(remaining)
    reset_at = int(resp.headers["X-RateLimit-Reset"])
    # 服务端给的是整秒 (int(reset_at)): 窗口只有 1 秒时, 响应到达的那一刻可能已经跨过了这个整秒边界,
    # 所以下限放宽 1 秒 (只说明「这个时刻刚刚过去」, 不是「未来某个时刻」)
    assert time.time() - 1 <= reset_at <= time.time() + window


# ============================================================
#  开关
# ============================================================


class TestLimiterSwitch:
    async def test_api_client_default_has_the_limiter_off(self, api_client):
        """api_client 默认关闭限流 (连续发很多请求的用例不该被 429 打断): 没有限流响应头, 也不会 429"""
        responses = await _burst(api_client, 40)

        assert {resp.status_code for resp in responses} == {200}
        assert all("X-RateLimit-Limit" not in resp.headers for resp in responses)


# ============================================================
#  匿名桶 + 滑动窗口 + 健康探针
# ============================================================


class TestAnonymousSlidingWindow:
    async def test_first_n_pass_then_429_with_headers(self, limited):
        responses = await _burst(limited, 5)

        assert [resp.status_code for resp in responses] == [200] * 5
        for resp, remaining in zip(responses, [4, 3, 2, 1, 0]):
            _assert_rate_limit_headers(resp, limit=5, remaining=remaining, window=60)

        blocked = await limited.get(PROBE)
        assert blocked.status_code == 429
        _assert_rate_limit_headers(blocked, limit=5, remaining=0, window=60)
        assert 1 <= int(blocked.headers["Retry-After"]) <= 60
        assert blocked.json() == {
            "success": False,
            "error": {"code": "RATE_LIMIT_EXCEEDED", "message": "请求过于频繁，请稍后重试"},
            "detail": "Rate limit: 5 requests per 60s",
        }
        # 被拒的请求不占用额度: 还是 429, 不是放行
        assert (await limited.get(PROBE)).status_code == 429

    async def test_window_slides(self, api_client, rate_limit_enabled, monkeypatch):
        """窗口 1 秒、额度 2: 第 3 次被拒; 最早的请求滑出窗口之后额度恢复"""
        monkeypatch.setattr(settings, "RATE_LIMIT_ANONYMOUS", 2)
        monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 1)

        assert [resp.status_code for resp in await _burst(api_client, 2)] == [200, 200]
        assert (await api_client.get(PROBE)).status_code == 429

        await asyncio.sleep(1.5)

        assert (await api_client.get(PROBE)).status_code == 200

    async def test_health_probes_are_exempt_and_do_not_consume_the_budget(self, limited):
        """D11: 探针打多少次都是 200, 不带限流头, 也不占匿名额度; 匿名桶被打满之后探针照样 200"""
        for _ in range(8):  # 16 次, 远超匿名额度 5
            for path in ("/health/liveness", "/health/ping"):
                resp = await limited.get(path)
                assert resp.status_code == 200, path
                assert "X-RateLimit-Limit" not in resp.headers

        assert [resp.status_code for resp in await _burst(limited, 5)] == [200] * 5
        assert (await limited.get(PROBE)).status_code == 429

        assert (await limited.get("/health/liveness")).status_code == 200
        assert (await limited.get("/health")).status_code == 200

    @pytest.mark.parametrize(
        "path, exempt",
        [
            ("/", True),
            ("/docs", True),
            ("/openapi.json", True),
            ("/redoc", True),
            ("/health", True),
            ("/health/", True),
            ("/health/liveness", True),
            ("/health/readiness", True),
            ("/health/metrics", True),
            # 长得像而已: 不是 /health 前缀下的路径
            ("/healthz", False),
            ("/healthcheck", False),
            ("/api/v1/health", False),
            # M2-3: embeddings 不再豁免 (以前是一组不需要登录却又不限流的接口)
            ("/api/v1/embeddings/encode", False),
            ("/api/v1/chat/provider", False),
        ],
    )
    def test_is_exempt(self, path, exempt):
        assert rate_limit.is_exempt(path) is exempt


# ============================================================
#  分桶: 有效令牌按用户, 无效令牌归匿名
# ============================================================


class TestBuckets:
    async def test_valid_bearer_gets_its_own_per_user_bucket(self, limited, test_user, viewer_user):
        # 匿名桶先打满
        await _burst(limited, 5)
        assert (await limited.get(PROBE)).status_code == 429

        # 已登录用户不受影响: 自己的桶, 额度是 RATE_LIMIT_AUTHENTICATED
        responses = await _burst(limited, 8, path=ME, headers=test_user.auth_headers)
        assert [resp.status_code for resp in responses] == [200] * 8
        for resp, remaining in zip(responses, [7, 6, 5, 4, 3, 2, 1, 0]):
            _assert_rate_limit_headers(resp, limit=8, remaining=remaining, window=60)
        exhausted = await limited.get(ME, headers=test_user.auth_headers)
        assert exhausted.status_code == 429
        _assert_rate_limit_headers(exhausted, limit=8, remaining=0, window=60)

        # 另一个用户有自己的桶
        assert (await limited.get(ME, headers=viewer_user.auth_headers)).status_code == 200
        # 匿名桶和已登录桶互不影响: 匿名仍然是 429
        assert (await limited.get(PROBE)).status_code == 429

    async def test_bucket_is_per_user_not_per_token_string(self, limited, test_user):
        """同一个用户的另一个 access token 共用同一个桶 (旧实现按令牌哈希分桶, 换个令牌就是一个新桶)"""
        await _burst(limited, 8, path=ME, headers=test_user.auth_headers)
        other_token = create_access_token(test_user.id, test_user.username, ["editor"])
        assert other_token != test_user.access_token

        resp = await limited.get(ME, headers={"Authorization": f"Bearer {other_token}"})

        assert resp.status_code == 429
        _assert_rate_limit_headers(resp, limit=8, remaining=0, window=60)

    async def test_admin_token_uses_the_admin_policy(self, limited, admin_user):
        resp = await limited.get(ME, headers=admin_user.auth_headers)

        assert resp.status_code == 200
        _assert_rate_limit_headers(resp, limit=20, remaining=19, window=60)

    @pytest.mark.parametrize("kind", ["garbage", "expired", "wrong-signature", "refresh-token"])
    async def test_invalid_bearer_falls_into_the_anonymous_bucket(self, limited, test_user, kind):
        """D4: 每个请求换一个新的无效令牌 —— 以前这样每个请求都是一个新桶, 永远不会被限"""

        def bearer(index: int) -> str:
            now = int(time.time())
            if kind == "garbage":
                return "not-a-jwt-%d" % index
            if kind == "expired":
                claims = {
                    "sub": str(test_user.id),
                    "type": "access",
                    "iat": now - 7200,
                    "exp": now - 3600,
                    "jti": "j%d" % index,
                }
                return jwt.encode(claims, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
            if kind == "wrong-signature":
                claims = {
                    "sub": str(test_user.id),
                    "type": "access",
                    "iat": now,
                    "exp": now + 900,
                    "jti": "j%d" % index,
                }
                return jwt.encode(claims, "another-secret-" + "x" * 40, algorithm=settings.JWT_ALGORITHM)
            return create_refresh_token(test_user.id)  # 签名和有效期都没问题, 但它是 refresh token

        tokens = [bearer(index) for index in range(6)]
        assert len(set(tokens)) == 6

        responses = [await limited.get(PROBE, headers={"Authorization": f"Bearer {token}"}) for token in tokens]

        assert [resp.status_code for resp in responses] == [200] * 5 + [429]
        # 用的是匿名额度, 不是已登录用户的
        _assert_rate_limit_headers(responses[0], limit=5, remaining=4, window=60)
        _assert_rate_limit_headers(responses[5], limit=5, remaining=0, window=60)
        # 这个用户的真令牌还有自己的额度: 无效令牌没有占用它 (也没有借用它的桶)
        assert (await limited.get(ME, headers=test_user.auth_headers)).status_code == 200


# ============================================================
#  Redis 路径 (Lua 脚本的滑动窗口)
# ============================================================


class TestRedisSlidingWindow:
    async def test_redis_window_enforces_the_limit_and_expires(
        self, api_client, rate_limit_enabled, redis_backend, monkeypatch
    ):
        """Redis 可用时限流走 Redis ZSET + Lua 脚本: 结果和内存版一致, 窗口记在 Redis 里 (多进程共享), key 会过期

        fixture 的申请顺序有要求: api_client 先把 Redis 置为不可用 (mock_redis_module), redis_backend 再把它置为可用。
        """
        monkeypatch.setattr(settings, "RATE_LIMIT_ANONYMOUS", 3)
        monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 1)
        window_key = "ratelimit:ip:127.0.0.1"  # ASGITransport 的客户端地址是 127.0.0.1

        responses = await _burst(api_client, 3)

        assert [resp.status_code for resp in responses] == [200, 200, 200]
        for resp, remaining in zip(responses, [2, 1, 0]):
            _assert_rate_limit_headers(resp, limit=3, remaining=remaining, window=1)
        # 窗口里有 3 条记录 (每次请求一个成员), key 的 TTL 是「窗口 + 1 秒」
        assert await redis_backend.zcard(window_key) == 3
        assert 1 <= await redis_backend.ttl(window_key) <= 2
        # 走的是 Redis, 没有退回内存限流器
        assert not rate_limit._memory_limiter._windows

        blocked = await api_client.get(PROBE)
        assert blocked.status_code == 429
        _assert_rate_limit_headers(blocked, limit=3, remaining=0, window=1)
        assert blocked.headers["Retry-After"] == "1"
        assert await redis_backend.zcard(window_key) == 3  # 被拒的请求不记入窗口

        # 窗口过去之后 key 过期 (不留下垃圾), 额度恢复
        await asyncio.sleep(2.3)
        assert await redis_backend.exists(window_key) == 0
        assert (await api_client.get(PROBE)).status_code == 200


# ============================================================
#  登录失败锁定 (app.api.v1.auth + app.core.security)
# ============================================================


@pytest.fixture
def lockout(monkeypatch):
    """连续失败 3 次锁定 300 秒 (api_client 默认把登录锁定关了: LOGIN_MAX_FAILURES=0)。

    锁定窗口同时也是失败计数的有效期, 所以调得比较长: 要验证「锁定会过期」的用例自己把它改成 1 秒。
    """
    monkeypatch.setattr(settings, "LOGIN_MAX_FAILURES", 3)
    monkeypatch.setattr(settings, "LOGIN_LOCKOUT_SECONDS", 300)
    return monkeypatch


async def _register(api_client) -> dict:
    suffix = uuid.uuid4().hex[:12]
    payload = {
        "username": f"lock_{suffix}",
        "email": f"lock_{suffix}@example.com",
        "password": PASSWORD,
        "confirm_password": PASSWORD,
    }
    resp = await api_client.post(f"{AUTH}/register", json=payload)
    assert resp.status_code == 200, resp.text
    return payload


async def _login(api_client, username: str, password: str):
    return await api_client.post(f"{AUTH}/login", json={"username": username, "password": password})


class TestLoginLockout:
    """这些用例不开限流器 (只用 api_client): 登录接口上的 429 必须只来自失败计数"""

    async def test_locked_out_after_max_failures_even_with_the_right_password(self, api_client, lockout, db_session):
        from sqlalchemy import func, select

        from app.models.entities import RefreshToken

        user = await _register(api_client)
        refresh_tokens_before = (await db_session.execute(select(func.count()).select_from(RefreshToken))).scalar()

        wrong = [await _login(api_client, user["username"], "WrongPassword!1") for _ in range(3)]
        assert [resp.status_code for resp in wrong] == [401, 401, 401]
        assert wrong[0].json() == {"detail": "用户名或密码错误"}

        locked = await _login(api_client, user["username"], PASSWORD)  # 密码对了也不行
        assert locked.status_code == 429
        assert 1 <= int(locked.headers["Retry-After"]) <= 300
        assert locked.json() == {"detail": "登录失败次数过多，请 %s 秒后再试" % locked.headers["Retry-After"]}
        # 锁定期内没有签发任何令牌
        refresh_tokens_after = (await db_session.execute(select(func.count()).select_from(RefreshToken))).scalar()
        assert refresh_tokens_after == refresh_tokens_before

    async def test_lockout_is_temporary(self, api_client, lockout):
        """过了锁定期, 正确的密码又能登录"""
        lockout.setattr(settings, "LOGIN_LOCKOUT_SECONDS", 1)
        user = await _register(api_client)
        for _ in range(3):
            await _login(api_client, user["username"], "WrongPassword!1")
        assert (await _login(api_client, user["username"], PASSWORD)).status_code == 429

        await asyncio.sleep(1.3)

        ok = await _login(api_client, user["username"], PASSWORD)
        assert ok.status_code == 200, ok.text
        assert ok.json()["data"]["access_token"]

    async def test_lockout_is_per_account(self, api_client, lockout):
        """按「用户名 + IP」计数: 一个账号被锁, 不影响同一 IP 上别的账号"""
        locked_user = await _register(api_client)
        other_user = await _register(api_client)
        for _ in range(3):
            await _login(api_client, locked_user["username"], "WrongPassword!1")
        assert (await _login(api_client, locked_user["username"], PASSWORD)).status_code == 429

        resp = await _login(api_client, other_user["username"], PASSWORD)

        assert resp.status_code == 200, resp.text

    async def test_successful_login_resets_the_failure_count(self, api_client, lockout):
        """登录成功会清掉这个账号的失败计数: 2 次失败 + 1 次成功之后, 要重新数满 3 次才会锁

        (计数从没清掉的话, 后面第 3 次失败之前就已经 >= 3, 那一次请求一开始就会是 429)
        """
        user = await _register(api_client)
        for _ in range(2):
            await _login(api_client, user["username"], "WrongPassword!1")
        assert (await _login(api_client, user["username"], PASSWORD)).status_code == 200

        for _ in range(3):
            assert (await _login(api_client, user["username"], "WrongPassword!1")).status_code == 401
        assert (await _login(api_client, user["username"], PASSWORD)).status_code == 429

    async def test_failures_are_counted_in_redis(self, api_client, redis_backend, lockout):
        """Redis 可用时失败计数写进 Redis (带 TTL, 多进程共享); 登录成功会把这条计数删掉"""
        user = await _register(api_client)
        redis_key = "loginfail:%s:127.0.0.1" % user["username"]

        for _ in range(2):
            await _login(api_client, user["username"], "WrongPassword!1")

        assert await redis_backend.get(redis_key) == "2"
        assert 0 < await redis_backend.pttl(redis_key) <= 300_000  # TTL = 锁定窗口的长度

        assert (await _login(api_client, user["username"], PASSWORD)).status_code == 200
        assert await redis_backend.exists(redis_key) == 0

        for _ in range(3):
            await _login(api_client, user["username"], "WrongPassword!1")
        assert await redis_backend.get(redis_key) == "3"
        locked = await _login(api_client, user["username"], PASSWORD)
        assert locked.status_code == 429
        # 剩余时间取自 Redis 里这条计数的 TTL (两次读取之间可能跨过一个秒边界, 允许差 1)
        assert 1 <= int(locked.headers["Retry-After"]) <= 300
        assert abs(int(locked.headers["Retry-After"]) - await redis_backend.ttl(redis_key)) <= 1
