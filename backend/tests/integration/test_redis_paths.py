"""Redis 真实路径: 限流的 Lua 脚本、令牌黑名单、幂等键

redis_backend fixture 在本机连 fakeredis (带 Lua 支持), 在 CI 里 (设置了 TEST_REDIS_URL) 连真实的 Redis。
断言两边一样 —— 这几条路径以前只在「Redis 不可用」的进程内降级模式下被测过,
多进程部署真正依赖的恰恰是 Redis 这一份。
"""

from __future__ import annotations

import hashlib
import time

import pytest

from app.core.config import settings


async def _ttls(redis, pattern: str) -> dict[str, int]:
    keys = sorted(await redis.keys(pattern))
    ttls = {}
    for key in keys:
        ttls[key if isinstance(key, str) else key.decode()] = await redis.ttl(key)
    return ttls


class TestRateLimitOnRedis:
    async def test_window_is_kept_in_redis_with_a_ttl(self, api_client, rate_limit_enabled, redis_backend, monkeypatch):
        monkeypatch.setattr(settings, "RATE_LIMIT_ANONYMOUS", 3)
        monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60)

        responses = [await api_client.get("/api/v1/auth/me") for _ in range(5)]
        assert [r.status_code for r in responses] == [401, 401, 401, 429, 429]
        limited = responses[3]
        assert limited.headers["X-RateLimit-Limit"] == "3"
        assert limited.headers["Retry-After"] and int(limited.headers["Retry-After"]) <= 60

        # 窗口是 Redis 里的一个键 (Lua 脚本写的), 过期时间就是窗口长度 (脚本多给 1 秒余量)
        ttls = await _ttls(redis_backend, "ratelimit:*")
        assert len(ttls) == 1, ttls
        (ttl,) = ttls.values()
        assert 0 < ttl <= 61


class TestTokenBlacklistOnRedis:
    async def test_logout_blacklists_the_token_for_every_process(self, api_client, redis_backend):
        """撤销写进 Redis 的是令牌的 SHA-256 摘要; 另一个进程 (内存里什么都没有) 靠它拒绝这个令牌"""
        import app.core.security as security

        from app.core.security import is_token_revoked_async

        username = "redis_%d" % time.time_ns()
        password = "Str0ng-Passw0rd!"
        await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": username,
                "email": username + "@test.local",
                "password": password,
                "confirm_password": password,
            },
        )
        data = (await api_client.post("/api/v1/auth/login", json={"username": username, "password": password})).json()[
            "data"
        ]
        token, refresh_token = data["access_token"], data["refresh_token"]

        r = await api_client.post(
            "/api/v1/auth/logout", json={"refresh_token": refresh_token}, headers={"Authorization": f"Bearer {token}"}
        )
        assert r.status_code == 200, r.text

        expected_key = "blacklist:" + hashlib.sha256(token.encode()).hexdigest()
        ttls = await _ttls(redis_backend, "blacklist:*")
        assert expected_key in ttls, ttls
        assert 0 < ttls[expected_key] <= settings.JWT_ACCESS_EXPIRE_MINUTES * 60

        # 模拟「另一个进程」: 清空本进程的内存黑名单, 只剩 Redis
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(security, "_blacklist", {})
            assert await is_token_revoked_async(token) is True
            assert await is_token_revoked_async(refresh_token[:-4] + "abcd") is False

    async def test_raw_token_is_never_stored_in_redis(self, api_client, redis_backend):
        username = "redis_%d" % time.time_ns()
        password = "Str0ng-Passw0rd!"
        await api_client.post(
            "/api/v1/auth/register",
            json={
                "username": username,
                "email": username + "@test.local",
                "password": password,
                "confirm_password": password,
            },
        )
        data = (await api_client.post("/api/v1/auth/login", json={"username": username, "password": password})).json()[
            "data"
        ]
        await api_client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": data["refresh_token"]},
            headers={"Authorization": f"Bearer {data['access_token']}"},
        )
        dumped = " ".join("%s=%s" % (k, v) for k, v in (await _ttls(redis_backend, "*")).items())
        for secret in (data["access_token"], data["refresh_token"], password):
            assert secret not in dumped


class TestIdempotencyOnRedis:
    async def test_replay_returns_the_first_response_without_repeating_the_write(
        self, api_client, redis_backend, test_user, db_session
    ):
        from sqlalchemy import func, select

        from app.models.entities.conversation import Conversation

        headers = {**test_user.auth_headers, "Idempotency-Key": "create-conversation-order-42"}
        payload = {"title": "只应该被创建一次"}
        first = await api_client.post("/api/v1/conversation", json=payload, headers=headers)
        second = await api_client.post("/api/v1/conversation", json=payload, headers=headers)

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert second.json() == first.json()
        assert "Idempotency-Replayed" not in first.headers
        assert second.headers["Idempotency-Replayed"] == "true"

        created = (
            await db_session.execute(
                select(func.count()).select_from(Conversation).where(Conversation.user_id == test_user.id)
            )
        ).scalar()
        assert created == 1

        # 缓存的是成功响应, 有效期一小时; 「正在处理」的标记在请求结束后已经删掉
        ttls = await _ttls(redis_backend, "idem:*")
        assert len(ttls) == 1 and not next(iter(ttls)).endswith(":inflight"), ttls
        assert 0 < next(iter(ttls.values())) <= 3600

    async def test_same_key_from_another_user_is_not_a_replay(
        self, api_client, redis_backend, test_user, viewer_user, grant_role, db_session
    ):
        # 幂等键绑定调用方: 另一个用户用同一个键, 是他自己的新请求
        await grant_role(db_session, viewer_user, "editor")  # 建会话需要 conversation:create
        headers = {**test_user.auth_headers, "Idempotency-Key": "shared-key-between-users"}
        other = {**viewer_user.auth_headers, "Idempotency-Key": "shared-key-between-users"}
        first = await api_client.post("/api/v1/conversation", json={"title": "mine"}, headers=headers)
        second = await api_client.post("/api/v1/conversation", json={"title": "theirs"}, headers=other)

        assert "Idempotency-Replayed" not in second.headers
        assert second.json()["data"]["title"] == "theirs"
        assert first.json()["data"]["title"] == "mine"

    async def test_same_key_with_a_different_body_is_a_new_request(self, api_client, redis_backend, test_user):
        headers = {**test_user.auth_headers, "Idempotency-Key": "same-key-different-body"}
        first = await api_client.post("/api/v1/conversation", json={"title": "A"}, headers=headers)
        second = await api_client.post("/api/v1/conversation", json={"title": "B"}, headers=headers)
        assert "Idempotency-Replayed" not in second.headers
        assert first.json()["data"]["id"] != second.json()["data"]["id"]

    @pytest.mark.parametrize("key", ["short", "x" * 201])
    async def test_keys_without_enough_distinctiveness_are_ignored(self, api_client, redis_backend, test_user, key):
        headers = {**test_user.auth_headers, "Idempotency-Key": key}
        first = await api_client.post("/api/v1/conversation", json={"title": "same"}, headers=headers)
        second = await api_client.post("/api/v1/conversation", json={"title": "same"}, headers=headers)
        assert "Idempotency-Replayed" not in second.headers
        assert first.json()["data"]["id"] != second.json()["data"]["id"]
        assert await _ttls(redis_backend, "idem:*") == {}
