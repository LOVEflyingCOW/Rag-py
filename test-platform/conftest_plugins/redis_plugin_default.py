"""默认 Redis 插件：内存 FakeRedis，覆盖 sync + async API"""
from __future__ import annotations

import time
from typing import Any, Dict


class FakeRedis:
    """最小 Redis in-memory 假实现（set/get/delete/expire/exists + TTL + sync/async）"""

    def __init__(self) -> None:
        self._store: Dict[str, bytes] = {}
        self._ttl: Dict[str, float] = {}

    def _is_expired(self, key: str) -> bool:
        ttl = self._ttl.get(key)
        if ttl is None:
            return False
        if time.time() > ttl:
            self._store.pop(key, None)
            self._ttl.pop(key, None)
            return True
        return False

    # ---- sync ----
    def set(self, key: str, value, ex=None, px=None, nx=False, xx=False):  # type: ignore[override]
        if nx and key in self._store:
            return False
        if xx and key not in self._store:
            return False
        self._store[key] = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        ttl_s = ex or (px / 1000 if px else None)
        if ttl_s:
            self._ttl[key] = time.time() + ttl_s
        return True

    def get(self, key: str):
        if self._is_expired(key):
            return None
        return self._store.get(key)

    def delete(self, *keys: str):
        for k in keys:
            self._store.pop(k, None)
            self._ttl.pop(k, None)
        return True

    def expire(self, key: str, seconds: int):
        if key in self._store:
            self._ttl[key] = time.time() + seconds
        return True

    def exists(self, key: str):
        return 1 if self.get(key) is not None else 0

    # ---- async ----
    async def aget(self, key: str):
        return self.get(key)

    async def aset(self, key: str, value, ex=None, px=None, nx=False, xx=False):  # type: ignore[override]
        return self.set(key, value, ex=ex, px=px, nx=nx, xx=xx)

    async def adelete(self, *keys: str):
        return self.delete(*keys)

    async def aexists(self, key: str):
        return self.exists(key)


def register_fixtures(registry, cfg: dict) -> None:
    """fake_redis + mock_redis_module 两个 fixture"""
    import pytest

    # ---- fake_redis (per-test 独立实例) ----
    def fake_redis() -> FakeRedis:
        return FakeRedis()

    # ---- mock_redis_module (对齐 app.core.redis 当前 API: get_redis_client / is_redis_available) ----
    def mock_redis_module(fake_redis: FakeRedis, monkeypatch):
        class _AsyncClient:
            """包装 sync FakeRedis，暴露 redis.asyncio.Redis 所需的 await 风格方法"""

            def __init__(self, store: FakeRedis):
                self._store = store

            async def set(self, key, value, ex=None, px=None, nx=False, xx=False):
                return self._store.set(key, value, ex=ex, px=px, nx=nx, xx=xx)

            async def get(self, key):
                return self._store.get(key)

            async def delete(self, *keys):
                return self._store.delete(*keys)

            async def exists(self, key):
                return self._store.exists(key)

            async def ping(self):
                return True

            async def info(self, section=None):
                return {}

            async def scan_iter(self, match=None, count=None):
                if False:  # pragma: no cover — 空异步生成器
                    yield None

        client = _AsyncClient(fake_redis)
        # 关键约定：默认 is_redis_available() == False，security/cache/rate_limit
        # 全部走内存降级路径，不碰真实 Redis（这正好是 redis.py 的优雅降级设计）。
        try:
            m = __import__("app.core.redis", fromlist=["*"])
            monkeypatch.setattr(m, "_redis_client", client, raising=False)
            monkeypatch.setattr(m, "_redis_available", False, raising=False)
            monkeypatch.setattr(m, "get_redis_client", lambda *a, **kw: client, raising=False)
            monkeypatch.setattr(m, "is_redis_available", lambda *a, **kw: False, raising=False)
        except Exception:
            pass
        return client

    registry.register("fake_redis", fake_redis, scope="function")
    registry.register("mock_redis_module", mock_redis_module, scope="function")

    # 把 FakeRedis 类也暴露出去，方便极个别测试直接 import
    registry._g["FakeRedis"] = FakeRedis
