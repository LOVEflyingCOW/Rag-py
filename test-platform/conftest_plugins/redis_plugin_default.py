"""默认 Redis 插件: fakeredis (内存里的 Redis, 同步 / 异步客户端共用一份数据)

fixture 一览:
    fake_redis          function 级: fakeredis 的 FakeServer (一个测试一个独立实例, 测试之间不串数据)
    redis_async         function 级: 异步客户端 (redis.asyncio.Redis 的接口, 连到 fake_redis)
    mock_redis_module   function 级 (默认): 让 app.core.redis 报告「Redis 不可用」——
                        限流 / 黑名单 / 幂等 / 缓存全部走进程内降级路径。不依赖网络, 结果确定,
                        所以需要登录用户的 fixture (test_user 等) 默认带上它。
    redis_backend       function 级 (按需): 让 app.core.redis 报告「可用」并返回异步客户端 ——
                        要测 Redis 真实路径 (键名 / TTL / 限流的 Lua 脚本) 的用例申请这个 fixture。
                        默认连 fakeredis; 设置了环境变量 TEST_REDIS_URL (CI 里) 就连那个真 Redis (专用库)。
    rate_limit_enabled  function 级 (按需): api_client 默认关闭限流 (连续发几十个请求的用例会被打成 429),
                        要测限流的用例同时申请 api_client 和它。

注意: app 里各模块是 `from app.core.redis import get_redis_client, is_redis_available` 按名字导入的,
事后替换模块属性对它们不起作用; 起作用的是这两个函数运行时读取的模块级变量 _redis_client /
_redis_available —— 这里 patch 的就是它们。
"""

from __future__ import annotations

import importlib

from typing import Any, AsyncGenerator


def register_fixtures(registry, cfg: dict) -> None:
    import pytest

    def fake_redis():
        import fakeredis

        return fakeredis.FakeServer()

    def redis_sync(fake_redis):
        import fakeredis

        return fakeredis.FakeRedis(server=fake_redis, decode_responses=True)

    async def redis_async(fake_redis) -> AsyncGenerator[Any, None]:
        import fakeredis.aioredis

        client = fakeredis.aioredis.FakeRedis(server=fake_redis, decode_responses=True)
        try:
            yield client
        finally:
            await client.aclose()

    def mock_redis_module(monkeypatch):
        """Redis 不可用: 应用走内存降级 (正是 redis.py 的优雅降级设计)"""
        redis_module = importlib.import_module("app.core.redis")
        monkeypatch.setattr(redis_module, "_redis_client", None, raising=False)
        monkeypatch.setattr(redis_module, "_redis_available", False, raising=False)
        return redis_module

    async def redis_backend(fake_redis, monkeypatch) -> AsyncGenerator[Any, Any]:
        """Redis 可用: 应用走真实 Redis 路径

        设置了环境变量 TEST_REDIS_URL (CI 里指向真实的 Redis, 用一个专用库号) 就连真 Redis ——
        限流的 Lua 脚本、SET NX 这类行为只有真 Redis 说了算; 没设置就用 fakeredis (需要 fakeredis[lua])。
        两种情况下这个库 / 实例都归当前用例独占: 进来先清空, 出去再清空。
        """
        import os

        redis_module = importlib.import_module("app.core.redis")
        real_url = os.environ.get("TEST_REDIS_URL", "").strip()
        if real_url:
            import redis.asyncio as aioredis

            client = aioredis.from_url(real_url, decode_responses=True)
        else:
            pytest.importorskip("lupa", reason="限流的 Lua 脚本需要 fakeredis[lua]: pip install 'fakeredis[lua]'")
            import fakeredis.aioredis

            client = fakeredis.aioredis.FakeRedis(server=fake_redis, decode_responses=True)
        await client.flushdb()
        monkeypatch.setattr(redis_module, "_redis_client", client, raising=False)
        monkeypatch.setattr(redis_module, "_redis_available", True, raising=False)
        try:
            yield client
        finally:
            await client.flushdb()
            await client.aclose()

    def rate_limit_enabled(api_client, monkeypatch):
        """重新打开限流 (api_client 把它关了; 这里依赖 api_client, 保证在它之后生效)"""
        settings = _get_settings(cfg)
        monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)

    registry.register("fake_redis", fake_redis, scope="function")
    registry.register("redis_sync", redis_sync, scope="function")
    registry.register("redis_async", redis_async, scope="function")
    registry.register("mock_redis_module", mock_redis_module, scope="function")
    registry.register("redis_backend", redis_backend, scope="function")
    registry.register("rate_limit_enabled", rate_limit_enabled, scope="function")


def _get_settings(cfg: dict):
    from conftest_plugins import import_attr

    settings_path = (((cfg or {}).get("project") or {}).get("settings_path")) or "app.core.config:settings"
    return import_attr(settings_path)
