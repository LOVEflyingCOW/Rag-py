"""请求幂等性中间件 — 基于 Idempotency-Key 头

设计:
1. 客户端在 POST/PUT/PATCH 请求中携带 Idempotency-Key 头
2. 中间件用 Redis 判断这个「幂等键 + 请求」是否已经处理过:
   - 已处理: 直接返回缓存的响应 (不重复执行)
   - 正在处理 (并发的重复请求): 返回 409, 让客户端稍后重试
   - 没处理过: 执行请求, 缓存 2xx 响应 (TTL=1h)
3. 没带 Idempotency-Key 的请求直接放行

缓存键的构成: 调用者 (用户 id, 匿名则用 IP) + HTTP 方法 + 路径 + 请求体哈希 + 幂等键。
以前只用幂等键本身: 两个用户 (或两个接口) 碰巧用了同一个键, 后来者会直接拿到前者的响应 ——
包括登录响应里的令牌。

降级:
  - Redis 不可用时直接放行 (不保证幂等性, 但不影响请求)
  - 响应体过大 (>100KB) 不缓存
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.client_ip import get_client_ip
from app.core.logging import logger
from app.core.redis import get_redis_client, is_redis_available
from app.core.security import decode_token


# 配置
_IDEM_PREFIX = "idem:"
_IDEM_TTL = 3600  # 1 小时
_MAX_BODY_CACHE = 100 * 1024  # 100KB: 超过不缓存
_MAX_BODY_FOR_HASH = 1024 * 1024  # 超过 1MB 的请求体不读出来算哈希
_INFLIGHT_TTL = 30  # 「正在处理」标记的有效期 (秒); 请求处理完会立刻删掉
_METHODS = {"POST", "PUT", "PATCH"}


def _caller_scope(request: Request) -> str:
    """这个请求算谁的: 已登录用户按用户 id, 其它按客户端 IP"""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        payload = decode_token(auth_header[7:])
        if payload and payload.get("type") == "access" and payload.get("sub"):
            return "u:%s" % payload["sub"]
    return "ip:%s" % get_client_ip(request)


def _cache_key(request: Request, idem_key: str, body_hash: str) -> str:
    scope = _caller_scope(request)
    material = "|".join([scope, request.method, request.url.path, body_hash, idem_key])
    return "%s%s:%s" % (
        _IDEM_PREFIX,
        scope.replace(":", "_"),
        hashlib.sha256(material.encode("utf-8")).hexdigest()[:32],
    )


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """请求幂等性中间件

    通过 Idempotency-Key 头实现 POST/PUT/PATCH 请求的幂等性。
    """

    async def dispatch(self, request: Request, call_next):
        # 仅对写方法生效
        if request.method not in _METHODS:
            return await call_next(request)

        idem_key = (request.headers.get("Idempotency-Key") or "").strip()
        # 太短的键没有区分度 (容易撞), 太长的可能是误用; 这两种情况当没带来处理
        if not (8 <= len(idem_key) <= 200):
            return await call_next(request)

        # Redis 不可用时直接放行
        if not is_redis_available():
            return await call_next(request)

        redis = get_redis_client()
        if redis is None:
            return await call_next(request)

        # 请求体哈希 (用来把「同一个键但内容不同」的请求区分开)
        body_hash = ""
        content_length = request.headers.get("content-length", "")
        if content_length.isdigit() and 0 < int(content_length) <= _MAX_BODY_FOR_HASH:
            try:
                raw_body = await request.body()
                body_hash = hashlib.sha256(raw_body).hexdigest()[:16]

                async def _replay_body() -> dict:
                    return {"type": "http.request", "body": raw_body, "more_body": False}

                request = Request(request.scope, receive=_replay_body)
            except Exception:
                body_hash = ""

        redis_key = _cache_key(request, idem_key, body_hash)
        inflight_key = redis_key + ":inflight"

        # 0. 占「正在处理」标记: 并发进来的重复请求拿不到标记, 直接 409
        try:
            acquired = await redis.set(inflight_key, "1", nx=True, ex=_INFLIGHT_TTL)
        except Exception as e:
            logger.debug("Idempotency in-flight check failed: %s", str(e))
            return await call_next(request)
        if not acquired:
            return JSONResponse(
                status_code=409,
                content={"success": False, "detail": "相同的请求正在处理中，请稍后重试", "code": 409},
                headers={"Retry-After": "1"},
            )

        try:
            # 1. 检查是否已处理
            try:
                cached = await redis.get(redis_key)
                if cached is not None:
                    cached_data = json.loads(cached if isinstance(cached, str) else cached.decode("utf-8"))
                    logger.info(
                        "IDEMPOTENCY_HIT path=%s status=%d", request.url.path, cached_data.get("status_code", 0)
                    )
                    return JSONResponse(
                        status_code=cached_data.get("status_code", 200),
                        content=cached_data.get("body"),
                        headers={**cached_data.get("headers", {}), "Idempotency-Replayed": "true"},
                    )
            except Exception as e:
                logger.debug("Idempotency check failed: %s", str(e))

            # 2. 执行请求
            response = await call_next(request)

            # 3. 缓存响应 (仅缓存成功的响应, 4xx/5xx 不缓存)
            if 200 <= response.status_code < 300:
                try:
                    response_body = b""
                    async for chunk in response.body_iterator:
                        response_body += chunk

                    if len(response_body) > _MAX_BODY_CACHE:
                        return Response(
                            content=response_body,
                            status_code=response.status_code,
                            headers=dict(response.headers),
                            media_type=response.media_type,
                        )

                    try:
                        body_json = json.loads(response_body)
                    except (json.JSONDecodeError, TypeError):
                        body_json = response_body.decode("utf-8", errors="replace")

                    cache_data = {
                        "status_code": response.status_code,
                        "headers": {
                            k: v
                            for k, v in response.headers.items()
                            if k.lower() not in ("content-length", "transfer-encoding")
                        },
                        "body": body_json,
                        "cached_at": time.time(),
                    }
                    await redis.set(redis_key, json.dumps(cache_data, ensure_ascii=False), ex=_IDEM_TTL)
                    logger.info(
                        "IDEMPOTENCY_STORE key=%s path=%s status=%d",
                        idem_key[:16],
                        request.url.path,
                        response.status_code,
                    )

                    return Response(
                        content=response_body,
                        status_code=response.status_code,
                        headers=dict(response.headers),
                        media_type=response.media_type,
                    )
                except Exception as e:
                    logger.warning("Idempotency cache failed: %s", str(e))

            return response
        finally:
            # 释放「正在处理」标记 (处理失败也释放, 让客户端可以重试)
            with contextlib.suppress(Exception):
                await redis.delete(inflight_key)
