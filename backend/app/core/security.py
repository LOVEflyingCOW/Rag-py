"""
安全模块 — Argon2id 密码哈希 + PyJWT 双 Token 机制

功能:
1. Argon2id 密码哈希与验证
2. Access Token (短时, 15min)
3. Refresh Token (长时, 7d, 支持轮换和撤销)
4. Token 黑名单 (Redis SET + EXPIRE, 内存降级)
5. Token 校验与用户提取
"""

from __future__ import annotations

import hashlib
import hmac
import re
import threading
import time
import uuid

from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

import jwt

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError


try:
    from argon2.exceptions import InvalidHashError
except ImportError:
    from argon2.exceptions import InvalidHash as InvalidHashError

import contextlib

from app.core.client_ip import UNKNOWN_IP
from app.core.config import settings
from app.core.logging import logger


# ============================================================
#  密码哈希
# ============================================================
# 现在用 Argon2id。
# 早期版本用的是 PBKDF2-SHA256, 格式: pbkdf2_sha256$迭代次数$salt$哈希(十六进制)。
# 换成 argon2 之后旧格式的哈希校验直接返回 False —— 那批用户从此无法登录。
# 现在 verify_password 认得两种格式; 调用方在登录成功后用 needs_rehash() 判断并升级成 argon2id。
# ============================================================

_pwd_hasher = PasswordHasher(
    time_cost=2,  # 迭代次数 (开发: 2, 生产: 3+)
    memory_cost=16384,  # 16MB (开发: 16MB, 生产: 64MB+)
    parallelism=2,  # 并行线程
    type=Type.ID,  # Argon2id
)

_LEGACY_HASH_PREFIX = "pbkdf2_sha256$"


def hash_password(password: str) -> str:
    """使用 Argon2id 哈希密码"""
    return _pwd_hasher.hash(password)


def is_legacy_password_hash(hashed: str) -> bool:
    """是不是早期 PBKDF2 格式的哈希"""
    return isinstance(hashed, str) and hashed.startswith(_LEGACY_HASH_PREFIX)


def _verify_pbkdf2_sha256(password: str, hashed: str) -> bool:
    """校验早期格式的哈希: pbkdf2_sha256$迭代次数$salt$哈希(十六进制)"""
    try:
        _, iterations, salt, stored_hex = hashed.split("$", 3)
        computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations))
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(computed.hex(), stored_hex.lower())


def verify_password(password: str, hashed: str) -> bool:
    """验证密码是否匹配哈希 (Argon2id 和早期的 PBKDF2 都认)"""
    if not hashed:
        return False
    if is_legacy_password_hash(hashed):
        return _verify_pbkdf2_sha256(password, hashed)
    try:
        return _pwd_hasher.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        # VerificationError 覆盖「密码不对」和「哈希根本解不开」(库里存的是坏数据) —— 两种都只是登录失败
        return False


def needs_rehash(hashed: str) -> bool:
    """密码哈希是否应该在用户下次登录成功时升级 (旧算法, 或 argon2 参数已调整)"""
    if is_legacy_password_hash(hashed):
        return True
    try:
        return _pwd_hasher.check_needs_rehash(hashed)
    except (VerificationError, InvalidHashError, ValueError):
        return False


# ============================================================
#  登录失败锁定
# ============================================================
# 同一个「用户名 + 客户端 IP」连续失败达到 LOGIN_MAX_FAILURES 次后, 这个组合被锁定
# LOGIN_LOCKOUT_SECONDS 秒。按 IP 区分, 别人从别处尝试不会把正常用户锁在外面。
# Redis 可用时跨进程共享计数; 否则只在进程内计数。
# ============================================================

_login_failures: Dict[str, Deque[float]] = {}  # key -> 失败时间戳 (内存降级)
_login_failures_lock = threading.Lock()
_LOGIN_FAILURE_PREFIX = "loginfail:"


def login_failure_key(username: str, client_ip: Optional[str] = None) -> str:
    return "%s:%s" % ((username or "").strip().lower()[:100], client_ip or UNKNOWN_IP)


async def _login_failure_count(redis, key: str, window: int) -> int:
    if redis is not None:
        try:
            return int(await redis.get(_LOGIN_FAILURE_PREFIX + key) or 0)
        except Exception:
            pass
    now = time.time()
    with _login_failures_lock:
        failures = [t for t in _login_failures.get(key, ()) if t > now - window]
        if failures:
            _login_failures[key] = failures
        else:
            _login_failures.pop(key, None)
        return len(failures)


async def is_login_blocked(key: str) -> Tuple[bool, int]:
    """这个「用户名 + IP」当前是否被锁定。返回 (是否锁定, 还剩多少秒)"""
    if settings.LOGIN_MAX_FAILURES <= 0:
        return False, 0
    window = max(settings.LOGIN_LOCKOUT_SECONDS, 1)
    redis = _redis_client_if_available()
    count = await _login_failure_count(redis, key, window)
    if count < settings.LOGIN_MAX_FAILURES:
        return False, 0
    if redis is not None:
        try:
            ttl = int(await redis.ttl(_LOGIN_FAILURE_PREFIX + key))
            if ttl > 0:
                return True, ttl
        except Exception:
            pass
    now = time.time()
    with _login_failures_lock:
        failures = _login_failures.get(key, ())
        last_failure = failures[-1] if failures else now
    return True, max(1, int(last_failure + window - now))


async def record_login_failure(key: str) -> None:
    """记录一次登录失败"""
    if settings.LOGIN_MAX_FAILURES <= 0:
        return
    window = max(settings.LOGIN_LOCKOUT_SECONDS, 1)
    redis = _redis_client_if_available()
    if redis is not None:
        try:
            redis_key = _LOGIN_FAILURE_PREFIX + key
            await redis.incr(redis_key)
            await redis.expire(redis_key, window)
            return
        except Exception:
            pass
    with _login_failures_lock:
        _login_failures.setdefault(key, deque()).append(time.time())


async def clear_login_failures(key: str) -> None:
    """登录成功: 清掉这个「用户名 + IP」的失败计数"""
    redis = _redis_client_if_available()
    if redis is not None:
        with contextlib.suppress(Exception):
            await redis.delete(_LOGIN_FAILURE_PREFIX + key)
    with _login_failures_lock:
        _login_failures.pop(key, None)


def _redis_client_if_available():
    from app.core.redis import get_redis_client, is_redis_available

    if not is_redis_available():
        return None
    return get_redis_client()


# ============================================================
#  弱口令黑名单 + 输入黑名单
# ============================================================

_COMMON_PASSWORDS = frozenset(
    {
        "123456",
        "123456789",
        "12345678",
        "1234567",
        "1234567890",
        "111111",
        "11111111",
        "123123",
        "000000",
        "112233",
        "654321",
        "666666",
        "888888",
        "5201314",
        "100200",
        "abc123",
        "aaa123",
        "password",
        "password1",
        "password123",
        "passw0rd",
        "passw0rd1",
        "qwerty",
        "qwerty123",
        "1q2w3e4r",
        "1qaz2wsx",
        "zaq12wsx",
        "asd123",
        "admin",
        "admin123",
        "administrator",
        "root",
        "toor",
        "test",
        "test123",
        "guest",
        "letmein",
        "welcome",
        "monkey",
        "dragon",
        "sunshine",
        "princess",
        "football",
        "master",
        "login",
        "secret",
        "changeme",
        "default",
        "iloveyou",
        "woaini",
        "superman",
        "batman",
        "trustno1",
        "qwe123",
        "123qwe",
        "aa123456",
        "a123456",
    }
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_BLOCKED_INPUT_MARKERS = (
    "<script",
    "javascript:",
    "onerror=",
    "onclick=",
    "onload=",
    "<img",
    "<svg",
    "<iframe",
    "expression(",
    "document.cookie",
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
    return p.isdigit()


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
    """将 Token 加入本进程的内存黑名单（同步版）

    只写内存:
      - 撤销后立刻在本进程生效, 不依赖 Redis, 也不碰事件循环
        (以前的实现在这里取事件循环、在「循环没在跑」时 run_until_complete 去 await Redis,
         在请求处理中调用会直接出问题)
      - 要让撤销同步到 Redis (多进程部署必须), 用异步版 revoke_token_async

    Args:
        token: JWT Token 字符串
        ttl: 黑名单保留秒数 (默认 = Access Token 有效期)
    """
    if ttl is None:
        ttl = settings.JWT_ACCESS_EXPIRE_MINUTES * 60
    _blacklist[_token_hash(token)] = time.time() + ttl
    _prune_blacklist()


async def revoke_token_async(token: str, ttl: Optional[int] = None) -> None:
    """撤销 Token: 先写本进程内存 (立刻生效), 再同步到 Redis (其它进程可见)

    接口里一律用这个版本。
    """
    token_h = _token_hash(token)
    if ttl is None:
        ttl = settings.JWT_ACCESS_EXPIRE_MINUTES * 60

    _blacklist[token_h] = time.time() + ttl
    _prune_blacklist()

    redis = _redis_client_if_available()
    if redis is not None:
        try:
            await redis.set(_BLACKLIST_PREFIX + token_h, "1", ex=ttl)
        except Exception as e:
            logger.warning("撤销令牌时写 Redis 失败 (本进程内已生效): %s: %s", type(e).__name__, e)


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
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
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
