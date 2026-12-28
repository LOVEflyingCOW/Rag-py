"""限流中间件 — 滑动窗口 (Redis ZSET + Lua 原子操作; Redis 不可用时降级到进程内存)

策略 (阈值都可以用环境变量改):
- 匿名请求:       RATE_LIMIT_ANONYMOUS        默认 30 次 / 分钟
- 已登录请求:     RATE_LIMIT_AUTHENTICATED    默认 120 次 / 分钟
- 管理员请求:     RATE_LIMIT_ADMIN            默认 600 次 / 分钟
- 全部:           RATE_LIMIT_WINDOW_SECONDS   默认 60

哪些请求算「已登录」: 带了一个能通过签名和有效期校验的 access token。
    - 按用户分桶 (不是按令牌字符串分桶): 以前不校验令牌、按令牌哈希分桶,
      每个请求随便换一个长字符串就能拿到一个新桶, 限流等于没有。
    - 校验不过的令牌一律按匿名处理 (和客户端 IP 共用一个桶)。

哪些路径不限流: 首页、文档、/health 前缀下的所有探针。
    - 健康探针是 Kubernetes 按固定频率轮询的, 被限流返回 429 会被判定为故障并触发重启。
    - 以前 /api/v1/embeddings* 也被豁免, 而那是一组不需要登录的接口。

多进程部署注意: Redis 不可用时每个进程各有一份内存窗口, 实际额度是「阈值 x 进程数」。
多 worker 部署请配置 Redis。

压测 / 测试时用 RATE_LIMIT_ENABLED=false 整体关闭。
"""

from __future__ import annotations

import threading
import time
import uuid

from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.client_ip import get_client_ip
from app.core.config import settings
from app.core.logging import logger
from app.core.redis import get_redis_client, is_redis_available
from app.core.security import decode_token


# 不需要限流的路径 (精确匹配) 和前缀
EXEMPT_PATHS = {"/", "/docs", "/openapi.json", "/redoc"}
EXEMPT_PREFIXES = ("/health",)

# Redis key 前缀
_REDIS_PREFIX = "ratelimit:"


def is_exempt(path: str) -> bool:
    return path in EXEMPT_PATHS or any(path == p or path.startswith(p + "/") for p in EXEMPT_PREFIXES)


def rate_limits() -> Dict[str, Dict[str, int]]:
    """当前的限流策略 {策略名: {"limit": n, "window": 秒}} (每次从配置读取, 便于运行时调整和测试)"""
    return {
        "anonymous": {"limit": settings.RATE_LIMIT_ANONYMOUS, "window": settings.RATE_LIMIT_WINDOW_SECONDS},
        "authenticated": {"limit": settings.RATE_LIMIT_AUTHENTICATED, "window": settings.RATE_LIMIT_WINDOW_SECONDS},
        "admin": {"limit": settings.RATE_LIMIT_ADMIN, "window": settings.RATE_LIMIT_WINDOW_SECONDS},
    }


# ============================================================
#  Lua 脚本 — 原子滑动窗口限流
# ============================================================
#  KEYS[1] = 限流 key (ZSET)
#  ARGV[1] = now (当前时间戳, float)
#  ARGV[2] = window (窗口大小, 秒)
#  ARGV[3] = limit (最大请求数)
#  ARGV[4] = member (唯一成员标识)
#
#  返回: {allowed(1/0), remaining, reset_at}
# ============================================================
_LUA_SLIDING_WINDOW = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local window_start = now - window

-- 清理过期记录
redis.call('ZREMRANGEBYSCORE', key, '-inf', window_start)

-- 当前窗口内的请求数
local count = redis.call('ZCARD', key)

if count < limit then
    -- 允许: 添加当前请求
    redis.call('ZADD', key, now, member)
    -- 设置 key 过期时间 (窗口 + 1 秒缓冲)
    redis.call('EXPIRE', key, window + 1)
    return {1, limit - count - 1, now + window}
else
    -- 拒绝: 返回最早请求的过期时间
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local reset_at = now + window
    if oldest[2] then
        reset_at = tonumber(oldest[2]) + window
    end
    return {0, 0, reset_at}
end
"""


# ============================================================
#  内存降级限流器 (Redis 不可用时使用)
# ============================================================


class _MemoryRateLimiter:
    """内存滑动窗口限流器 (降级用)"""

    # 每隔这么久清理一次「窗口里已经没有有效请求」的 key, 防止内存无限增长
    SWEEP_INTERVAL = 30.0

    def __init__(self):
        self._windows: Dict[str, List[float]] = defaultdict(list)
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def check(self, key: str, limit: int, window: int = 60) -> Tuple[bool, int, float]:
        now = time.time()
        window_start = now - window

        with self._lock:
            self._sweep_if_due(now)
            entries = self._windows[key]
            if entries and entries[0] <= window_start:
                entries = [t for t in entries if t > window_start]
                if entries:
                    self._windows[key] = entries
                else:
                    del self._windows[key]

            current_count = len(entries)
            if current_count < limit:
                self._windows[key].append(now)
                remaining = limit - current_count - 1
                return True, remaining, now + window
            return False, 0, entries[0] + window

    def _sweep_if_due(self, now: float) -> None:
        if time.monotonic() - self._last_sweep < self.SWEEP_INTERVAL:
            return
        self._last_sweep = time.monotonic()
        for key in [
            k for k, ts in self._windows.items() if not ts or ts[-1] <= now - settings.RATE_LIMIT_WINDOW_SECONDS
        ]:
            del self._windows[key]

    def clear(self) -> None:
        with self._lock:
            self._windows.clear()


# 全局内存限流器 (降级用)
_memory_limiter = _MemoryRateLimiter()

# 预加载的 Lua 脚本 SHA (启动时 SCRIPT LOAD)
_lua_sha: Optional[str] = None


async def _load_lua_script() -> Optional[str]:
    """预加载 Lua 脚本到 Redis, 返回 SHA 值"""
    global _lua_sha
    redis = get_redis_client()
    if redis is None:
        return None
    try:
        _lua_sha = await redis.script_load(_LUA_SLIDING_WINDOW)
        logger.info("Rate limit Lua script loaded: %s", _lua_sha[:12])
        return _lua_sha
    except Exception as e:
        logger.warning("Failed to load Lua script: %s", str(e))
        return None


async def _redis_check(key: str, limit: int, window: int) -> Tuple[bool, int, float]:
    """通过 Redis ZSET + Lua 脚本检查限流 (原子操作)"""
    global _lua_sha
    redis = get_redis_client()
    if redis is None:
        return _memory_limiter.check(key, limit, window)

    redis_key = _REDIS_PREFIX + key
    now = time.time()
    member = "%s:%s" % (str(now), uuid.uuid4().hex[:8])

    try:
        # 使用 EVALSHA (如果已加载) 或 EVAL (回退)
        if _lua_sha:
            result = await redis.evalsha(_lua_sha, 1, redis_key, str(now), str(window), str(limit), member)
        else:
            result = await redis.eval(_LUA_SLIDING_WINDOW, 1, redis_key, str(now), str(window), str(limit), member)
        return bool(result[0]), int(result[1]), float(result[2])
    except Exception as e:
        if type(e).__name__ == "NoScriptError":
            # Redis 重启 / SCRIPT FLUSH 之后脚本缓存是空的。这里不能降级到内存: 内存里的窗口会一直用到进程重启,
            # 多 worker 部署下实际限额就变成了「阈值 x 进程数」。重新加载脚本, 这一次直接用 EVAL 重试。
            await _load_lua_script()
            try:
                result = await redis.eval(_LUA_SLIDING_WINDOW, 1, redis_key, str(now), str(window), str(limit), member)
                return bool(result[0]), int(result[1]), float(result[2])
            except Exception as retry_error:
                logger.warning("Redis rate limit retry failed, falling back to memory: %s", str(retry_error))
                return _memory_limiter.check(key, limit, window)
        # 其它 Redis 异常 → 降级到内存
        logger.warning("Redis rate limit failed, falling back to memory: %s", str(e))
        return _memory_limiter.check(key, limit, window)


async def check_rate_limit(key: str, limit: int, window: int = 60) -> Tuple[bool, int, float]:
    """检查限流 — 自动选择 Redis 或内存模式

    Returns:
        (allowed, remaining, reset_at)
    """
    if is_redis_available():
        return await _redis_check(key, limit, window)
    return _memory_limiter.check(key, limit, window)


def classify_request(request: Request) -> Tuple[str, str]:
    """判断一个请求适用哪条限流策略。返回 (策略名, 限流 key)。

    只有能通过签名和有效期校验的 access token 才算「已登录」, 并按用户分桶;
    其余 (没带令牌、令牌无效或过期) 一律匿名, 按客户端 IP 分桶。

    管理员档位看的是 JWT 里的 roles 声明 (限流在所有数据库访问之前执行, 不查库): 它只影响限额大小,
    不授予任何权限 —— 权限判断一律以数据库为准 (app.api.dependencies)。
    """
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        payload = decode_token(auth_header[7:].strip())
        if payload is not None and payload.get("type") == "access":
            try:
                user_id = int(payload["sub"])
            except (KeyError, TypeError, ValueError):
                user_id = None
            if user_id is not None:
                if "admin" in (payload.get("roles") or []):
                    return "admin", "uid:%d" % user_id
                return "authenticated", "uid:%d" % user_id

    return "anonymous", "ip:%s" % get_client_ip(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """API 限流中间件 (Redis 分布式 + 内存降级)"""

    async def dispatch(self, request: Request, call_next):
        if not settings.RATE_LIMIT_ENABLED:
            return await call_next(request)

        path = request.url.path
        if is_exempt(path):
            return await call_next(request)

        policy_name, limit_key = classify_request(request)
        policy = rate_limits()[policy_name]

        allowed, remaining, reset_at = await check_rate_limit(limit_key, policy["limit"], policy["window"])

        if not allowed:
            logger.warning(
                "Rate limit exceeded for %s (%s): %d/%d in %ds",
                limit_key,
                policy_name,
                policy["limit"],
                policy["limit"],
                policy["window"],
            )
            retry_after = max(1, int(reset_at - time.time()))
            return JSONResponse(
                status_code=429,
                content={
                    "success": False,
                    "error": {"code": "RATE_LIMIT_EXCEEDED", "message": "请求过于频繁，请稍后重试"},
                    "detail": "Rate limit: %d requests per %ds" % (policy["limit"], policy["window"]),
                },
                headers={
                    "X-RateLimit-Limit": str(policy["limit"]),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(reset_at)),
                    "Retry-After": str(retry_after),
                },
            )

        response = await call_next(request)

        response.headers["X-RateLimit-Limit"] = str(policy["limit"])
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Reset"] = str(int(reset_at))

        return response
