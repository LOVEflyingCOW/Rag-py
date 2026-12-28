"""Phase 3 验证测试 — 基础设施层 (Redis + Celery + 连接池)（真 pytest 版本）

Redis 相关的用例不再看「本机 6379 端口上有没有 Redis」: 一律申请 redis_backend fixture
(test-platform 提供: fakeredis 内存实例, 带 Lua 支持), 让 app.core.redis 报告「可用」,
应用走的是真实的 Redis 路径 (键名 / TTL / Lua 脚本), 而不是进程内降级。
测的只是「应用怎么用 Redis」, 不测 redis-py / fakeredis 本身。

  A. 连接与健康检查   app.core.redis: get_redis_client / is_redis_available / health_check / close_redis / init_redis,
                      以及 /health、/health/readiness 怎么汇报 Redis 状态
  B. 多级缓存         app.core.cache: 回填进 Redis (L2)、TTL、击穿锁、失效
  C. Token 黑名单     app.core.security: blacklist:<sha256> 键、TTL、跨进程可见
  D. 登录失败锁定     app.core.security: loginfail: 计数与 TTL
  E. 幂等             app.core.middleware.idempotency: 响应存进 Redis、回放、进行中的 409、键的绑定
  F. 限流             app.core.middleware.rate_limit: 滑动窗口的 Lua 脚本 (EVAL / EVALSHA)、窗口滑动、降级
  G. 数据库连接池     (无网络依赖)
  H. Celery           任务注册

注意 fixture 的顺序: redis_backend 要写在 api_client / test_user 之后。后申请的 fixture 后执行,
这样才能覆盖掉 api_client 默认的「Redis 不可用」状态。

运行方式:
  cd backend && python -m pytest tests/phases/test_phase3_infra.py -v
"""

from __future__ import annotations

import asyncio
import json
import time
import types
import uuid

import pytest

from app.core.config import settings


LIST_KBS = "/api/v1/knowledge-bases"  # 匿名也能访问 (只列公开库): 额度内一律 200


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


@pytest.fixture
async def clean_l1_cache():
    """L1 (进程内 LRU) 不在平台的隔离重置名单里: 缓存用例前后各清一次, 不和别的用例串"""
    from app.core.cache import clear_l1_cache

    await clear_l1_cache()
    yield
    await clear_l1_cache()


# ============================================================
#  A. Redis 连接与健康检查 (app.core.redis)
# ============================================================
class TestRedisConnection:
    """应用自己的 Redis 连接管理: 可用 / 不可用时各是什么表现"""

    async def test_a1_redis_backend_is_reported_available_and_healthy(self, redis_backend):
        from app.core import redis as redis_module

        assert redis_module.is_redis_available() is True
        assert redis_module.get_redis_client() is redis_backend
        assert await redis_backend.ping() is True

        health = await redis_module.health_check()

        assert health["status"] == "ok"
        assert health["mode"] == "redis"
        assert health["version"]  # 来自 Redis 的 INFO server
        assert "connected_clients" in health

    async def test_a2_close_redis_degrades_to_in_memory(self, redis_backend):
        """close_redis 之后: 没有客户端、标记为不可用、健康检查报「降级」而不是抛异常"""
        from app.core import redis as redis_module

        await redis_module.close_redis()

        assert redis_module.get_redis_client() is None
        assert redis_module.is_redis_available() is False
        assert await redis_module.health_check() == {"status": "degraded", "mode": "in-memory"}

    async def test_a3_init_redis_falls_back_when_unreachable(self, monkeypatch):
        """连不上 Redis: init_redis 返回 False 并清空状态 —— 启动不会因此失败, 后面走内存降级"""
        from app.core import redis as redis_module

        # 本机 1 号端口上不会有 Redis: 连接被立刻拒绝, 不用等超时
        monkeypatch.setattr(redis_module.settings, "REDIS_URL", "redis://127.0.0.1:1/0")
        monkeypatch.setattr(redis_module, "_redis_client", None)
        monkeypatch.setattr(redis_module, "_redis_available", False)

        assert await redis_module.init_redis() is False
        assert redis_module.get_redis_client() is None
        assert redis_module.is_redis_available() is False
        assert await redis_module.health_check() == {"status": "degraded", "mode": "in-memory"}

    async def test_a4_init_redis_connects_and_closes(self, fake_redis, monkeypatch):
        """连得上: init_redis 返回 True, 客户端能用; close_redis 把连接和标记一起收掉。

        网络连接换成 fakeredis (只替换 app.core.redis 里 from_url 这一个名字),
        init_redis 之后的流程 —— ping、置可用标记 —— 走的都是应用自己的代码。
        """
        import fakeredis.aioredis

        from app.core import redis as redis_module

        def _from_url(url, **kwargs):
            return fakeredis.aioredis.FakeRedis.from_url(url, server=fake_redis)

        monkeypatch.setattr(redis_module, "aioredis", types.SimpleNamespace(from_url=_from_url))
        monkeypatch.setattr(redis_module, "_redis_client", None)
        monkeypatch.setattr(redis_module, "_redis_available", False)

        assert await redis_module.init_redis() is True

        client = redis_module.get_redis_client()
        assert client is not None
        assert redis_module.is_redis_available() is True
        assert await client.ping() is True
        assert (await redis_module.health_check())["status"] == "ok"

        await redis_module.close_redis()

        assert redis_module.get_redis_client() is None
        assert redis_module.is_redis_available() is False


class TestRedisHealthEndpoints:
    """/health 和 /health/readiness 怎么汇报 Redis 状态"""

    async def test_a5_ready_when_redis_backend_is_up(self, api_client, redis_backend):
        """Redis 可用: 总览里 redis=ok, 就绪探针 200"""
        from app.core.redis import is_redis_available

        assert is_redis_available() is True  # fixture 顺序的保证: redis_backend 覆盖了 api_client 的默认状态

        health = await api_client.get("/health")
        readiness = await api_client.get("/health/readiness")

        assert health.status_code == 200
        assert health.json()["data"]["status"] == "ok"
        assert health.json()["data"]["redis"] == "ok"
        assert readiness.status_code == 200
        assert readiness.json()["status"] == "ready"
        assert readiness.json()["checks"]["redis"] == "ok"

    async def test_a6_not_ready_without_redis(self, api_client):
        """Redis 不可用 (api_client 的默认状态): 总览是「降级」但仍然 200; 就绪探针 503"""
        from app.core.redis import is_redis_available

        assert is_redis_available() is False

        health = await api_client.get("/health")
        readiness = await api_client.get("/health/readiness")

        assert health.status_code == 200
        # Redis 不可用不算故障 (限流和黑名单有内存降级): 总览仍然是 ok, 只是 redis 这一栏写 degraded
        assert health.json()["data"]["status"] == "ok"
        assert health.json()["data"]["redis"] == "degraded"
        assert readiness.status_code == 503
        assert readiness.json()["status"] == "not_ready"
        assert readiness.json()["checks"]["redis"] == "degraded"
        assert readiness.json()["checks"]["database"] == "ok"


# ============================================================
#  B. Redis Cache-Aside 模式 (app.core.cache)
# ============================================================
class TestCacheAside:
    """L1 (进程内 LRU) + L2 (Redis): 这里盯的是 L2 —— 写没写进 Redis、TTL 对不对、失效删没删"""

    async def test_b1_cache_is_filled_into_redis_with_ttl_and_invalidated(self, redis_backend, clean_l1_cache):
        from app.core.cache import cached_get, clear_l1_cache, invalidate_cache

        fetches = []

        async def fetch():
            fetches.append(1)
            return {"id": 7, "name": "知识库"}

        value = await cached_get("kb:7", fetch, ttl=120)
        again = await cached_get("kb:7", fetch, ttl=120)

        assert value == again == {"id": 7, "name": "知识库"}
        assert len(fetches) == 1, "第二次应该命中缓存, 不回源"
        assert await redis_backend.get("kb:7") == '{"id": 7, "name": "知识库"}'
        assert 0 < await redis_backend.ttl("kb:7") <= 120
        assert await redis_backend.exists("lock:kb:7") == 0, "回源时拿的击穿锁要释放"

        # 只剩 Redis (L1 清空): 仍然不回源 —— 这一次是从 Redis 读出来的
        await clear_l1_cache()
        assert await cached_get("kb:7", fetch, ttl=120) == {"id": 7, "name": "知识库"}
        assert len(fetches) == 1

        # 主动失效: L1 和 L2 一起删, 再读才回源
        await invalidate_cache("kb:7")

        assert await redis_backend.get("kb:7") is None
        assert await cached_get("kb:7", fetch, ttl=120) == {"id": 7, "name": "知识库"}
        assert len(fetches) == 2

    async def test_b2_kb_and_user_permission_cache_use_fixed_keys(self, redis_backend, clean_l1_cache):
        """知识库 / 用户权限缓存的键名是固定的, 失效函数删的就是同一个键"""
        from app.core.cache import cached_get, invalidate_kb_cache, invalidate_user_perm_cache

        async def fetch_kb():
            return {"id": 42}

        async def fetch_perms():
            return {"roles": ["editor"]}

        await cached_get("kb:42", fetch_kb, ttl=60)
        await cached_get("user_perm:42", fetch_perms, ttl=30)

        assert sorted(await redis_backend.keys("*")) == ["kb:42", "user_perm:42"]
        assert 0 < await redis_backend.ttl("kb:42") <= 60
        assert 0 < await redis_backend.ttl("user_perm:42") <= 30

        await invalidate_kb_cache(42)
        assert await redis_backend.exists("kb:42") == 0
        assert await redis_backend.exists("user_perm:42") == 1

        await invalidate_user_perm_cache(42)
        assert await redis_backend.keys("*") == []

    async def test_b3_embedding_cache_is_keyed_by_text_hash(self, redis_backend, clean_l1_cache):
        """embedding 缓存 (计算昂贵, 默认存一小时): 键是文本的 SHA-256 摘要, Redis 里不出现原文"""
        import hashlib

        from app.core.cache import get_embed_cached

        computed = []

        async def embed():
            computed.append(1)
            return [0.1, 0.2, 0.3]

        text = "phase3 embedding cache probe"

        first = await get_embed_cached(text, embed, ttl=3600)
        second = await get_embed_cached(text, embed, ttl=3600)

        assert first == second == [0.1, 0.2, 0.3]
        assert len(computed) == 1

        key = "embed:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        assert await redis_backend.get(key) == "[0.1, 0.2, 0.3]"
        assert 0 < await redis_backend.ttl(key) <= 3600
        assert await redis_backend.exists("lock:" + key) == 0
        assert [stored for stored in await redis_backend.keys("*") if text in stored] == []


# ============================================================
#  C. Token 黑名单 (app.core.security)
# ============================================================
class TestTokenBlacklist:
    """撤销的令牌要进 Redis: 多进程部署时别的进程也看得到。Redis 里只有摘要, 没有令牌明文"""

    async def test_c1_revoke_writes_hashed_key_with_matching_ttl(self, redis_backend):
        from app.core.security import create_access_token, create_refresh_token, hash_token, revoke_token_async

        access = create_access_token(7, "alice", ["viewer"])
        refresh = create_refresh_token(7)
        await revoke_token_async(access)
        await revoke_token_async(refresh, ttl=settings.JWT_REFRESH_EXPIRE_DAYS * 86400)

        access_key = "blacklist:" + hash_token(access)
        refresh_key = "blacklist:" + hash_token(refresh)

        assert await redis_backend.get(access_key) == "1"
        assert await redis_backend.get(refresh_key) == "1"
        # 黑名单条目活到令牌过期为止: access 是分钟, refresh 是天
        assert 0 < await redis_backend.ttl(access_key) <= settings.JWT_ACCESS_EXPIRE_MINUTES * 60
        assert 0 < await redis_backend.ttl(refresh_key) <= settings.JWT_REFRESH_EXPIRE_DAYS * 86400

        stored_keys = await redis_backend.keys("blacklist:*")
        assert sorted(stored_keys) == sorted([access_key, refresh_key])
        for key in stored_keys:
            assert access not in key and refresh not in key

    async def test_c2_revocation_is_visible_to_another_process(self, redis_backend, monkeypatch):
        """另一个进程的内存黑名单是空的: 只凭 Redis 也能判定令牌已撤销 (没撤销的不受影响)"""
        from app.core import security

        revoked = security.create_access_token(8, "bob", [])
        intact = security.create_access_token(8, "bob", [])
        await security.revoke_token_async(revoked)

        monkeypatch.setattr(security, "_blacklist", {})  # 模拟另一个进程: 本进程内存里什么都没有

        assert await security.is_token_revoked_async(revoked) is True
        assert await security.extract_user_from_token_async(revoked) is None
        assert await security.is_token_revoked_async(intact) is False
        assert (await security.extract_user_from_token_async(intact))["user_id"] == 8

    async def test_c3_logout_blacklists_access_and_refresh_in_redis(
        self, api_client, redis_backend, test_user, monkeypatch
    ):
        """登出之后两个令牌都不能再用; 换一个「进程」看也一样 —— 靠的是 Redis, 不是内存"""
        from app.core import security
        from app.core.security import hash_token

        assert (await api_client.get("/api/v1/auth/me", headers=test_user.auth_headers)).status_code == 200

        logout = await api_client.post(
            "/api/v1/auth/logout", json={"refresh_token": test_user.refresh_token}, headers=test_user.auth_headers
        )
        assert logout.status_code == 200, logout.text[:200]

        access_key = "blacklist:" + hash_token(test_user.access_token)
        refresh_key = "blacklist:" + hash_token(test_user.refresh_token)
        assert await redis_backend.get(access_key) == "1"
        assert await redis_backend.get(refresh_key) == "1"
        assert 0 < await redis_backend.ttl(access_key) <= settings.JWT_ACCESS_EXPIRE_MINUTES * 60
        assert 0 < await redis_backend.ttl(refresh_key) <= settings.JWT_REFRESH_EXPIRE_DAYS * 86400

        me = await api_client.get("/api/v1/auth/me", headers=test_user.auth_headers)
        refresh = await api_client.post("/api/v1/auth/refresh", json={"refresh_token": test_user.refresh_token})
        assert (me.status_code, refresh.status_code) == (401, 401)

        # 这个请求落到了另一个 worker 上 (内存黑名单是空的): 一样被拒
        monkeypatch.setattr(security, "_blacklist", {})
        me_again = await api_client.get("/api/v1/auth/me", headers=test_user.auth_headers)
        assert me_again.status_code == 401
        assert me_again.json() == {"detail": "认证令牌已被撤销"}


# ============================================================
#  D. 登录失败锁定 (app.core.security)
# ============================================================
class TestLoginLockout:
    """登录失败计数存在 Redis 里: 锁定状态在所有进程之间共享"""

    async def test_d1_failures_are_counted_in_redis_and_clear_on_success(self, redis_backend, monkeypatch):
        from app.core import security

        monkeypatch.setattr(settings, "LOGIN_MAX_FAILURES", 3)
        monkeypatch.setattr(settings, "LOGIN_LOCKOUT_SECONDS", 600)
        key = security.login_failure_key("Alice", "203.0.113.9")  # 按用户名 + 客户端 IP 计数
        redis_key = "loginfail:alice:203.0.113.9"

        assert await security.is_login_blocked(key) == (False, 0)

        for _ in range(3):
            await security.record_login_failure(key)

        assert await redis_backend.get(redis_key) == "3"
        assert 0 < await redis_backend.ttl(redis_key) <= 600

        blocked, retry_after = await security.is_login_blocked(key)
        assert blocked is True
        assert 0 < retry_after <= 600

        # 另一个进程 (内存里没有计数) 看到的也是锁定, 剩余时间来自 Redis 里这个键的 TTL
        monkeypatch.setattr(security, "_login_failures", {})
        assert (await security.is_login_blocked(key))[0] is True

        await security.clear_login_failures(key)

        assert await redis_backend.get(redis_key) is None
        assert await security.is_login_blocked(key) == (False, 0)

        # 别的 IP 不受影响: 别人从别处猜错密码, 不会把正常用户锁在外面
        await security.record_login_failure(key)
        assert await security.is_login_blocked(security.login_failure_key("alice", "198.51.100.7")) == (False, 0)


# ============================================================
#  E. 幂等 (app.core.middleware.idempotency)
# ============================================================
class TestIdempotency:
    """带 Idempotency-Key 的写请求: 响应存进 Redis, 同一个请求再来一次直接回放, 不重复执行"""

    @staticmethod
    async def _create_kb(api_client, headers, idempotency_key, name):
        return await api_client.post(
            "/api/v1/knowledge-bases", json={"name": name}, headers={**headers, "Idempotency-Key": idempotency_key}
        )

    @staticmethod
    async def _stored_response_keys(redis_backend):
        """中间件存下来的响应缓存键 (不含「进行中」的标记)"""
        return [key for key in await redis_backend.keys("idem:*") if not key.endswith(":inflight")]

    async def test_e1_repeated_request_is_replayed_from_redis(self, api_client, redis_backend, test_user):
        key = "phase3-idem-" + uuid.uuid4().hex

        first = await self._create_kb(api_client, test_user.auth_headers, key, "幂等测试知识库")
        second = await self._create_kb(api_client, test_user.auth_headers, key, "幂等测试知识库")

        assert first.status_code == 200, first.text[:200]
        assert second.status_code == 200
        assert "Idempotency-Replayed" not in first.headers
        assert second.headers["Idempotency-Replayed"] == "true"
        assert second.json() == first.json(), "回放的应该是第一个请求的响应 (同一个知识库)"

        listed = await api_client.get(LIST_KBS, headers=test_user.auth_headers)
        assert listed.json()["data"]["total"] == 1, "只应该创建一个知识库"

        stored_keys = await self._stored_response_keys(redis_backend)
        assert len(stored_keys) == 1
        assert stored_keys[0].startswith("idem:")
        cached = json.loads(await redis_backend.get(stored_keys[0]))
        assert cached["status_code"] == 200
        assert cached["body"] == first.json()
        assert 0 < await redis_backend.ttl(stored_keys[0]) <= 3600
        assert await redis_backend.keys("*:inflight") == [], "处理完之后「进行中」的标记要删掉"

    async def test_e2_duplicate_in_flight_gets_409(self, api_client, redis_backend, test_user):
        """同一个请求还在处理中时又来一个: 409 + Retry-After; 不执行, 也不回放 (那时还没有响应可放)"""
        key = "phase3-idem-" + uuid.uuid4().hex
        first = await self._create_kb(api_client, test_user.auth_headers, key, "幂等测试知识库")
        assert first.status_code == 200
        (stored_key,) = await self._stored_response_keys(redis_backend)

        # 中间件处理请求期间会占着「进行中」标记 (SET NX)。这里手动占上, 相当于那个请求还没处理完
        assert await redis_backend.set(stored_key + ":inflight", "1", nx=True, ex=30) is True

        duplicate = await self._create_kb(api_client, test_user.auth_headers, key, "幂等测试知识库")

        assert duplicate.status_code == 409
        assert duplicate.json() == {"success": False, "detail": "相同的请求正在处理中，请稍后重试", "code": 409}
        assert duplicate.headers["Retry-After"] == "1"
        assert "Idempotency-Replayed" not in duplicate.headers
        # 被拒的请求不动别人的标记, 也没有多存一份响应
        assert await redis_backend.exists(stored_key + ":inflight") == 1
        assert await self._stored_response_keys(redis_backend) == [stored_key]
        listed = await api_client.get(LIST_KBS, headers=test_user.auth_headers)
        assert listed.json()["data"]["total"] == 1

    async def test_e3_key_is_bound_to_user_path_and_body(self, api_client, redis_backend, test_user, admin_user):
        """幂等键绑定「调用者 + 方法 + 路径 + 请求体」(D15 / M2-9)。

        以前只看幂等键本身: 两个用户碰巧用了同一个键, 后来者会直接拿到前者的响应 (包括登录响应里的令牌)。
        """
        key = "phase3-idem-" + uuid.uuid4().hex

        mine = await self._create_kb(api_client, test_user.auth_headers, key, "第一个用户的库")
        # 另一个用户用了同一个幂等键: 拿到的是他自己的新响应, 不是 test_user 的
        theirs = await self._create_kb(api_client, admin_user.auth_headers, key, "第二个用户的库")
        assert (mine.status_code, theirs.status_code) == (200, 200)
        assert "Idempotency-Replayed" not in theirs.headers
        assert theirs.json()["data"]["name"] == "第二个用户的库"
        assert theirs.json()["data"]["id"] != mine.json()["data"]["id"]

        # 同一个用户、同一个键, 但请求体不同: 是另一个请求
        other_body = await self._create_kb(api_client, test_user.auth_headers, key, "内容不同的请求")
        assert "Idempotency-Replayed" not in other_body.headers
        assert other_body.json()["data"]["name"] == "内容不同的请求"

        # 同一个用户、同一个键、同一个请求体, 但路径不同: 也是另一个请求
        other_path = await api_client.post(
            f"/api/v1/retrieval/search/{mine.json()['data']['id']}",
            json={"query_text": "幂等"},
            headers={**test_user.auth_headers, "Idempotency-Key": key},
        )
        assert other_path.status_code == 200
        assert "Idempotency-Replayed" not in other_path.headers

        # 四项全都相同, 才回放
        replayed = await self._create_kb(api_client, test_user.auth_headers, key, "第一个用户的库")
        assert replayed.headers["Idempotency-Replayed"] == "true"
        assert replayed.json() == mine.json()

        # Redis 里: 四个不同的成功请求各存了一份
        assert len(await self._stored_response_keys(redis_backend)) == 4


# ============================================================
#  F. 限流的滑动窗口 (app.core.middleware.rate_limit, Redis Lua 脚本)
# ============================================================
class TestRateLimitLuaScript:
    """窗口的「清理过期记录 → 计数 → 放行并记录 / 拒绝」由一段 Lua 脚本在 Redis 里原子完成"""

    @pytest.fixture
    def rate_limit(self, monkeypatch):
        """从「脚本还没加载」的状态开始。

        _lua_sha 是模块级状态, 不在平台的隔离重置名单里: 不还原的话, 这个用例加载的 SHA 会留给后面的用例,
        而每个用例的 Redis 都是新的实例, 根本不认识那个 SHA。
        """
        from app.core.middleware import rate_limit as rate_limit_module

        monkeypatch.setattr(rate_limit_module, "_lua_sha", None)
        return rate_limit_module

    @staticmethod
    async def _exhaust(rate_limit, key, limit, window):
        for _ in range(limit):
            assert (await rate_limit.check_rate_limit(key, limit, window))[0] is True

    async def test_f1_window_is_enforced_in_redis_by_the_lua_script(self, rate_limit, redis_backend):
        key = f"phase3:{uuid.uuid4().hex}"
        limit, window = 3, 60

        sent_at = time.time()
        results = [await rate_limit.check_rate_limit(key, limit, window) for _ in range(limit + 1)]

        assert [(allowed, remaining) for allowed, remaining, _ in results] == [
            (True, 2),
            (True, 1),
            (True, 0),
            (False, 0),
        ]
        for _, _, reset_at in results:
            assert sent_at + window - 1 <= reset_at <= time.time() + window
        # 被拒时的 Reset 是「最早那条请求离开窗口」的时刻, 也就是第一条请求自己的 Reset
        assert results[-1][2] == results[0][2]

        redis_key = "ratelimit:" + key
        assert await redis_backend.type(redis_key) == "zset"
        assert await redis_backend.zcard(redis_key) == limit, "被拒的那次不应该记进窗口"
        assert 0 < await redis_backend.ttl(redis_key) <= window + 1
        assert key not in rate_limit._memory_limiter._windows, "判定没有走 Redis, 退回到了进程内存"

    async def test_f2_window_slides(self, rate_limit, redis_backend):
        """滑动窗口: 最早的那条请求滑出窗口后, 额度恢复一条 (不是每分钟清零的固定窗口)"""
        key = f"phase3:{uuid.uuid4().hex}"
        limit, window = 2, 60
        await self._exhaust(rate_limit, key, limit, window)
        assert (await rate_limit.check_rate_limit(key, limit, window))[0] is False

        redis_key = "ratelimit:" + key
        (oldest_member, oldest_score), _newest = await redis_backend.zrange(redis_key, 0, -1, withscores=True)
        # 把最早的那条「挪到」窗口开始之前 (相当于时间过去了)
        await redis_backend.zadd(redis_key, {oldest_member: oldest_score - window - 1})

        allowed, remaining, _ = await rate_limit.check_rate_limit(key, limit, window)

        assert (allowed, remaining) == (True, 0)
        assert await redis_backend.zcard(redis_key) == limit, "过期的那条被脚本清掉, 新请求补进来"
        assert await redis_backend.zscore(redis_key, oldest_member) is None

    async def test_f3_loaded_script_is_used_via_evalsha(self, rate_limit, redis_backend, monkeypatch):
        """启动时 SCRIPT LOAD 一次, 之后每次判定走 EVALSHA (不必每次都传整段脚本)"""
        sha = await rate_limit._load_lua_script()

        assert rate_limit._lua_sha == sha
        assert len(sha) == 40
        int(sha, 16)  # 是 SHA-1 的十六进制

        calls = {"evalsha": 0, "eval": 0}
        real_evalsha, real_eval = redis_backend.evalsha, redis_backend.eval

        async def counting_evalsha(*args, **kwargs):
            calls["evalsha"] += 1
            return await real_evalsha(*args, **kwargs)

        async def counting_eval(*args, **kwargs):
            calls["eval"] += 1
            return await real_eval(*args, **kwargs)

        monkeypatch.setattr(redis_backend, "evalsha", counting_evalsha)
        monkeypatch.setattr(redis_backend, "eval", counting_eval)

        key = f"phase3:{uuid.uuid4().hex}"
        assert (await rate_limit.check_rate_limit(key, 2, 60))[:2] == (True, 1)

        assert calls == {"evalsha": 1, "eval": 0}
        assert await redis_backend.zcard("ratelimit:" + key) == 1

    async def test_f4_falls_back_to_memory_when_redis_errors(self, rate_limit, redis_backend, monkeypatch):
        """Redis 出错 (连接断了之类): 限流本身不能把请求搞挂 —— 退回进程内存, 照常给出判定"""

        async def _redis_down(*args, **kwargs):
            raise ConnectionError("redis went away")

        monkeypatch.setattr(redis_backend, "evalsha", _redis_down)
        monkeypatch.setattr(redis_backend, "eval", _redis_down)
        monkeypatch.setattr(rate_limit, "_lua_sha", "0" * 40)

        key = f"phase3:{uuid.uuid4().hex}"
        first = await rate_limit.check_rate_limit(key, 1, 60)
        second = await rate_limit.check_rate_limit(key, 1, 60)

        assert (first[0], first[1]) == (True, 0)
        assert (second[0], second[1]) == (False, 0)
        assert key in rate_limit._memory_limiter._windows

    async def test_f5_redis_restart_does_not_silently_switch_to_memory(self, rate_limit, redis_backend):
        """回归: Redis 重启之后 (脚本缓存清空) 限流应该继续走 Redis。

        启动时 SCRIPT LOAD 记下脚本的 SHA, 之后一直用 EVALSHA。Redis 重启后脚本缓存是空的, EVALSHA 报
        NOSCRIPT —— 现在这个错误被当成「Redis 挂了」吞掉: 限流悄悄退回进程内存, 直到应用重启都不会恢复,
        而多进程部署下内存限流的实际额度是「阈值 x 进程数」。正确做法是遇到 NOSCRIPT 重新加载脚本再试一次。
        """
        await rate_limit._load_lua_script()
        await redis_backend.script_flush()  # Redis 重启的效果: 连接还在, 脚本没了

        key = f"phase3:{uuid.uuid4().hex}"
        allowed, remaining, _ = await rate_limit.check_rate_limit(key, 5, 60)

        assert (allowed, remaining) == (True, 4)
        assert await redis_backend.zcard("ratelimit:" + key) == 1, "这次判定没有记进 Redis"
        assert key not in rate_limit._memory_limiter._windows

    async def test_f6_requests_are_limited_through_redis_end_to_end(
        self, api_client, redis_backend, rate_limit_enabled, monkeypatch
    ):
        """完整请求栈: 匿名额度用完 → 429, 计数落在 Redis 的 ratelimit:* 有序集合里"""
        monkeypatch.setattr(settings, "RATE_LIMIT_ANONYMOUS", 3)

        responses = [await api_client.get(LIST_KBS) for _ in range(4)]

        assert [r.status_code for r in responses] == [200, 200, 200, 429]
        (redis_key,) = await redis_backend.keys("ratelimit:*")
        assert redis_key.startswith("ratelimit:ip:")  # 匿名请求按客户端 IP 分桶
        assert await redis_backend.zcard(redis_key) == 3
        assert responses[-1].headers["X-RateLimit-Remaining"] == "0"


# ============================================================
#  G. 数据库连接池（无网络依赖）
# ============================================================
class TestDbPool:
    """异步 / 同步两个引擎都要能连上测试库 (同步引擎是 Celery worker 和 Alembic 用的)"""

    def test_g1_engines_exist(self):
        # 引擎是在 app.models.database 模块顶层创建的; 懒连接, import 时不会去连数据库
        from app.models.database import async_engine, sync_engine

        assert async_engine is not None
        assert sync_engine is not None

    @pytest.mark.asyncio
    async def test_g2_async_engine_connect(self, db_session):
        """有了 function-scope db_session fixture 就间接测了 async_engine 能连。"""
        from sqlalchemy import select

        result = await db_session.execute(select(1))
        assert result.scalar() == 1

    def test_g3_sync_engine_connect(self):
        from sqlalchemy import text

        from app.models.database import sync_engine

        with sync_engine.connect() as conn:
            assert conn.execute(text("SELECT 1")).scalar() == 1

    @pytest.mark.asyncio
    async def test_g4_concurrent_requests_no_server_error(self, api_client, test_user):
        """并发 20 个请求: 没有一个 5xx, P95 延迟也在正常范围内 (连接池够用, 不会互相把库锁死)"""
        latencies = []

        async def _one():
            started = time.perf_counter()
            resp = await api_client.get(LIST_KBS, headers=test_user.auth_headers)
            return (time.perf_counter() - started) * 1000, resp.status_code

        results = await asyncio.gather(*[_one() for _ in range(20)])

        assert [status for _, status in results] == [200] * 20
        latencies = sorted(elapsed for elapsed, _ in results)
        p95 = latencies[int(len(latencies) * 0.95)]
        assert p95 < 10_000, f"P95={p95:.0f}ms 过长"


# ============================================================
#  H. Celery 任务系统（不需要 Redis / PostgreSQL）
# ============================================================
class TestCeleryTasks:
    """Celery app 初始化 + 任务注册状态"""

    def test_h1_celery_app_loaded(self):
        from app.core.celery_app import celery_app

        # broker 可能连不上, 这里只看对象拿到了
        assert celery_app is not None
        assert hasattr(celery_app, "conf")
        # broker_url 必须存在（哪怕是 memory://）
        assert celery_app.conf.broker_url, "celery_app.conf.broker_url 为空"

    def test_h2_audit_task_registered(self):
        """审计任务注册在 Celery 里, 名字和队列都是固定的 (worker 按队列消费)"""
        from app.core.celery_app import celery_app
        from app.tasks.audit_tasks import write_audit_log

        assert celery_app.tasks["app.tasks.audit_tasks.write_audit_log"] is not None
        assert write_audit_log.name == "app.tasks.audit_tasks.write_audit_log"
        assert write_audit_log.queue == "audit"

    def test_h3_document_task_registered(self):
        from app.core.celery_app import celery_app
        from app.tasks.document_tasks import process_document

        assert celery_app.tasks["app.tasks.document_tasks.process_document"] is not None
        assert process_document.name == "app.tasks.document_tasks.process_document"
        assert process_document.queue == "document"
        assert celery_app.tasks["app.tasks.document_tasks.requeue_stuck_documents"] is not None
