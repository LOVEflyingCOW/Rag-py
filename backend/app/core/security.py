from __future__ import annotations

"""
安全模块 — Argon2id 密码哈希 + PyJWT 双 Token 机制

功能:
1. Argon2id 密码哈希与验证
2. Access Token (短时, 15min)
3. Refresh Token (长时, 7d, 支持轮换和撤销)
4. Token 黑名单 (Redis SET + EXPIRE, 内存降级)
5. Token 校验与用户提取
"""

import asyncio
import hashlib
import re
import time
import uuid
import warnings
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
try:
    from argon2.exceptions import InvalidHashError
except ImportError:
    from argon2.exceptions import InvalidHash as InvalidHashError

from app.core.config import settings


# ============================================================
#  Argon2id 密码哈希
# ============================================================

_pwd_hasher = PasswordHasher(
    time_cost=2,        # 迭代次数 (开发: 2, 生产: 3+)
    memory_cost=16384,  # 16MB (开发: 16MB, 生产: 64MB+)
    parallelism=2,      # 并行线程
    type=Type.ID,       # Argon2id
)


def hash_password(password: str) -> str:
    """使用 Argon2id 哈希密码"""
    return _pwd_hasher.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    """验证密码是否匹配哈希"""
    try:
        return _pwd_hasher.verify(hashed, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


# ============================================================
#  弱口令黑名单 + 输入黑名单
# ============================================================

_COMMON_PASSWORDS = frozenset({
    "123456", "123456789", "12345678", "1234567", "1234567890",
    "111111", "11111111", "123123", "000000", "112233", "654321",
    "666666", "888888", "5201314", "100200", "abc123", "aaa123",
    "password", "password1", "password123", "passw0rd", "passw0rd1",
    "qwerty", "qwerty123", "1q2w3e4r", "1qaz2wsx", "zaq12wsx", "asd123",
    "admin", "admin123", "administrator", "root", "toor", "test",
    "test123", "guest", "letmein", "welcome", "monkey", "dragon",
    "sunshine", "princess", "football", "master", "login", "secret",
    "changeme", "default", "iloveyou", "woaini", "superman", "batman",
    "trustno1", "qwe123", "123qwe", "aa123456", "a123456",
})

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_BLOCKED_INPUT_MARKERS = (
    "<script", "javascript:", "onerror=", "onclick=", "onload=",
    "<img", "<svg", "<iframe", "expression(", "document.cookie",
)


def is_weak_password(password: str) -> bool:
    """判断是否为常见/弱口令（黑名单 + 纯数字）。"""
    if not password:
        return True
    p = password.strip()
    if not p:
        return True
    if p.lower() in _COMMON_PASSWORDS:
        return True
    if p.isdigit():
        return True
    return False


def contains_blocked_input(value: str) -> bool:
    """输入黑名单检测：控制字符 + 常见 HTML/脚本注入标记。"""
    if not value:
        return False
    if _CONTROL_CHARS_RE.search(value):
        return True
    lowered = value.lower()
    return any(marker in lowered for marker in _BLOCKED_INPUT_MARKERS)


# ============================================================
#  Token 黑名单 (Redis SET + EXPIRE, 内存降级)
# ============================================================
#  Redis key: blacklist:{sha256(token)}
#  Value: "1"
#  TTL: 与 Token 剩余有效期一致 (自动过期, 不占内存)
# ============================================================

# 内存降级黑名单 (Redis 不可用时使用)
# value = 过期时间戳 (unix seconds)，随 token 剩余 TTL 自动清理
_blacklist: Dict[str, float] = {}

# Redis key 前缀
_BLACKLIST_PREFIX = "blacklist:"


def _token_hash(token: str) -> str:
    """对 Token 做 SHA-256 摘要 (作为 Redis key, 不存明文)"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _prune_blacklist() -> None:
    """清理已过期的内存黑名单条目，避免 Redis 不可用时无限增长"""
    now = time.time()
    for h in [h for h, exp in _blacklist.items() if exp <= now]:
        _blacklist.pop(h, None)


def revoke_token(token: str, ttl: Optional[int] = None) -> None:
    """将 Token 加入黑名单（同步版）

    ⚠️  硬约束（PHASE6 踩坑教训）：黑名单必须先写内存 dict，保证「撤销后下一毫秒立刻生效」；
        Redis 只是异步同步副本，任何异常都不能影响内存黑名单的立即可用性。

    Args:
        token: JWT Token 字符串
        ttl: 黑名单保留秒数 (默认 = Access Token 有效期 900s)
    """
    import warnings

    token_h = _token_hash(token)
    if ttl is None:
        ttl = settings.JWT_ACCESS_EXPIRE_MINUTES * 60

    # 1) 无条件先写内存（立即可用，不依赖任何中间件）
    _blacklist[token_h] = time.time() + ttl
    _prune_blacklist()

    # 2) 尽力写 Redis（异步调度 / 同步降级均可），失败只打 warning，不影响结果
    from app.core.redis import get_redis_client, is_redis_available
    if is_redis_available():
        redis = get_redis_client()
        if redis is not None:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    loop.create_task(redis.set(_BLACKLIST_PREFIX + token_h, "1", ex=ttl))
                else:
                    # 有 loop 但没跑（例如 alembic 脚本），同步等 set 完成
                    loop.run_until_complete(redis.set(_BLACKLIST_PREFIX + token_h, "1", ex=ttl))
            except RuntimeError as e:
                warnings.warn(
                    f"[revoke_token] 无法同步 Redis 黑名单 (内存已写入): {e}",
                    stacklevel=2,
                )
            except Exception as e:  # noqa: BLE001 - Redis 出错只警告
                warnings.warn(
                    f"[revoke_token] Redis.set 异常 (内存已写入): {type(e).__name__}: {e}",
                    stacklevel=2,
                )


async def revoke_token_async(token: str, ttl: Optional[int] = None) -> None:
    """异步将 Token 加入黑名单 (推荐在 async 路由中使用)"""
    token_h = _token_hash(token)
    if ttl is None:
        ttl = settings.JWT_ACCESS_EXPIRE_MINUTES * 60

    _blacklist[token_h] = time.time() + ttl
    _prune_blacklist()

    from app.core.redis import get_redis_client, is_redis_available
    if is_redis_available():
        redis = get_redis_client()
        if redis is not None:
            try:
                await redis.set(_BLACKLIST_PREFIX + token_h, "1", ex=ttl)
            except Exception as e:
                warnings.warn(
                    f"[revoke_token_async] Redis.set 异常 (内存已写入): {type(e).__name__}: {e}",
                    stacklevel=2,
                )


def is_token_revoked(token: str) -> bool:
    """检查 Token 是否在黑名单中 (同步, 可能存在 Redis 延迟)"""
    token_h = _token_hash(token)

    # 先检查内存 (覆盖 Redis 不可用 + 刚撤销尚未同步的情况)
    exp = _blacklist.get(token_h)
    if exp is not None:
        if exp > time.time():
            return True
        _blacklist.pop(token_h, None)

    # Redis 检查需要异步, 这里返回 False, 由异步路径 (extract_user_from_token_async) 精确检查
    return False


async def is_token_revoked_async(token: str) -> bool:
    """异步检查 Token 是否在黑名单中 (精确, 推荐)"""
    token_h = _token_hash(token)

    # 先检查内存
    exp = _blacklist.get(token_h)
    if exp is not None:
        if exp > time.time():
            return True
        _blacklist.pop(token_h, None)

    # 再检查 Redis
    from app.core.redis import get_redis_client, is_redis_available
    if is_redis_available():
        redis = get_redis_client()
        if redis is not None:
            try:
                exists = await redis.exists(_BLACKLIST_PREFIX + token_h)
                if exists:
                    _blacklist[token_h] = time.time() + settings.JWT_ACCESS_EXPIRE_MINUTES * 60
                    return True
            except Exception:
                pass

    return False


# ============================================================
#  Access Token (短时, 15min)
# ============================================================

def create_access_token(user_id: int, username: str, roles: Optional[list] = None) -> str:
    """创建 Access Token — 有效期取自 settings.JWT_ACCESS_EXPIRE_MINUTES"""
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "username": username,
        "roles": roles or [],
        "type": "access",
        "iat": now,
        "exp": now + settings.JWT_ACCESS_EXPIRE_MINUTES * 60,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


# ============================================================
#  Refresh Token (长时, 7d)
# ============================================================

def create_refresh_token(user_id: int) -> str:
    """创建 Refresh Token — 有效期取自 settings.JWT_REFRESH_EXPIRE_DAYS"""
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "type": "refresh",
        "iat": now,
        "exp": now + settings.JWT_REFRESH_EXPIRE_DAYS * 86400,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def hash_token(token: str) -> str:
    """对 Token 做 SHA-256 摘要 (存数据库用, 不存明文)"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ============================================================
#  Token 校验
# ============================================================

def decode_token(token: str) -> Optional[Dict[str, Any]]:
    """解码 JWT Token, 返回 payload 或 None"""
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
        return payload
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def extract_user_from_token(token: str) -> Optional[Dict[str, Any]]:
    """从 Access Token 提取用户信息 (同步, 仅检查内存黑名单)"""
    if is_token_revoked(token):
        return None

    payload = decode_token(token)
    if payload is None:
        return None

    if payload.get("type") != "access":
        return None

    try:
        return {
            "user_id": int(payload["sub"]),
            "username": payload.get("username", ""),
            "roles": payload.get("roles", []),
            "jti": payload.get("jti", ""),
        }
    except (KeyError, ValueError):
        return None


async def extract_user_from_token_async(token: str) -> Optional[Dict[str, Any]]:
    """从 Access Token 提取用户信息 (异步, 精确检查 Redis 黑名单)

    推荐在 FastAPI 依赖注入中使用此函数.
    """
    if await is_token_revoked_async(token):
        return None

    payload = decode_token(token)
    if payload is None:
        return None

    if payload.get("type") != "access":
        return None

    try:
        return {
            "user_id": int(payload["sub"]),
            "username": payload.get("username", ""),
            "roles": payload.get("roles", []),
            "jti": payload.get("jti", ""),
        }
    except (KeyError, ValueError):
        return None


def extract_user_from_refresh_token(token: str) -> Optional[Dict[str, Any]]:
    """从 Refresh Token 提取用户信息 (同步, 仅检查内存黑名单)"""
    if is_token_revoked(token):
        return None

    payload = decode_token(token)
    if payload is None:
        return None

    if payload.get("type") != "refresh":
        return None

    try:
        return {
            "user_id": int(payload["sub"]),
            "jti": payload.get("jti", ""),
            "exp": payload.get("exp", 0),
        }
    except (KeyError, ValueError):
        return None


async def extract_user_from_refresh_token_async(token: str) -> Optional[Dict[str, Any]]:
    """从 Refresh Token 提取用户信息 (异步, 精确检查 Redis 黑名单)"""
    if await is_token_revoked_async(token):
        return None

    payload = decode_token(token)
    if payload is None:
        return None

    if payload.get("type") != "refresh":
        return None

    try:
        return {
            "user_id": int(payload["sub"]),
            "jti": payload.get("jti", ""),
            "exp": payload.get("exp", 0),
        }
    except (KeyError, ValueError):
        return None


# ============================================================
#  兼容: 旧版 create_token (Phase 1 测试用)
# ============================================================

def create_token(user_id: int, username: str) -> str:
    """旧版兼容接口 — 等同于 create_access_token"""
    return create_access_token(user_id, username)
