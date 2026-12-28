"""B1 · 单元测试 — 安全核心: 密码哈希 (Argon2id + 早期的 PBKDF2) / JWT / 令牌撤销 / 登录锁定计数 / 输入黑名单

对应模块: app.core.security
令牌撤销有两条路径, 都按真实实现测 (不再用手写的假 Redis):
  - Redis 不可用 (mock_redis_module): 黑名单只在进程内存里
  - Redis 可用 (redis_backend: fakeredis): 黑名单同步到 Redis 并带 TTL, 别的进程也看得到
"""

from __future__ import annotations

import asyncio
import hashlib
import time

import jwt
import pytest

from app.core import security
from app.core.config import settings
from app.core.security import (
    _token_hash,
    contains_blocked_input,
    create_access_token,
    create_refresh_token,
    decode_token,
    extract_user_from_refresh_token,
    extract_user_from_refresh_token_async,
    extract_user_from_token,
    hash_password,
    is_legacy_password_hash,
    is_token_revoked,
    is_token_revoked_async,
    is_weak_password,
    login_failure_key,
    needs_rehash,
    revoke_token,
    revoke_token_async,
    verify_password,
)


# ---- 密码哈希 ----


def test_hash_password_is_argon2id_with_a_fresh_salt_per_call():
    first = hash_password("same-password")
    second = hash_password("same-password")
    # 不是明文, 也不是早期算法的格式
    assert first.startswith("$argon2id$")
    assert second.startswith("$argon2id$")
    # 每次哈希都有新的 salt: 同一个密码两次的结果不一样
    assert first != second


def test_verify_password_match():
    h = hash_password("TestABC!@#123")
    assert verify_password("TestABC!@#123", h) is True


def test_verify_password_mismatch():
    h = hash_password("TestABC!@#123")
    assert verify_password("Wrong-pwd", h) is False


# ---- 早期 PBKDF2 哈希 (D20 / M1-5) ----


def _legacy_hash(password: str, iterations: int = 100_000, salt: str = "legacy-salt") -> str:
    """早期版本的存法: pbkdf2_sha256$迭代次数$salt$哈希(十六进制)"""
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, salt, digest)


def test_legacy_pbkdf2_hash_is_recognised_and_verified():
    legacy = _legacy_hash("Test123456")

    assert legacy.startswith("pbkdf2_sha256$")
    assert is_legacy_password_hash(legacy) is True
    assert verify_password("Test123456", legacy) is True
    assert verify_password("WrongPass", legacy) is False
    # 密码对了就该升级
    assert needs_rehash(legacy) is True


def test_argon2id_hash_is_neither_legacy_nor_in_need_of_rehash():
    h = hash_password("Test123456")
    assert is_legacy_password_hash(h) is False
    assert needs_rehash(h) is False


def test_is_legacy_password_hash_only_matches_the_old_format():
    assert is_legacy_password_hash("pbkdf2_sha256$1$salt$ab") is True
    assert is_legacy_password_hash("pbkdf2_sha256") is False
    assert is_legacy_password_hash(hash_password("x")) is False
    assert is_legacy_password_hash(None) is False
    assert is_legacy_password_hash(123) is False


@pytest.mark.parametrize(
    "bad_hash",
    [
        "",
        None,
        "plaintext",
        "pbkdf2_sha256$not-a-number$salt$abc",
        "pbkdf2_sha256$100$salt",  # 缺一段
        "pbkdf2_sha256$100$salt$zz",  # 不是十六进制
        "$argon2id$garbage",
    ],
)
def test_malformed_or_empty_hashes_never_verify(bad_hash):
    assert verify_password("Test123456", bad_hash) is False


def test_needs_rehash_is_false_for_strings_that_are_not_hashes():
    assert needs_rehash("not-a-hash") is False
    assert needs_rehash("") is False


# ---- JWT ----


def test_create_and_decode_access_token():
    tok = create_access_token(user_id=99, username="alice", roles=["a", "b"])
    payload = decode_token(tok)
    assert payload is not None
    # JWT 标准字段: sub 存字符串 user_id
    assert payload.get("sub") == "99"
    assert payload.get("username") == "alice"
    assert payload.get("roles") == ["a", "b"]
    assert payload.get("type") == "access"
    assert payload.get("jti")
    # 有效期来自配置
    assert payload["exp"] - payload["iat"] == settings.JWT_ACCESS_EXPIRE_MINUTES * 60
    # 同时断言 extract_user_from_token 正确转换回 int
    u = extract_user_from_token(tok)
    assert u and u["user_id"] == 99


def test_create_and_decode_refresh_token():
    tok = create_refresh_token(user_id=42)
    payload = decode_token(tok)
    assert payload is not None
    assert payload.get("sub") == "42"
    assert payload.get("type") == "refresh"
    assert payload["exp"] - payload["iat"] == settings.JWT_REFRESH_EXPIRE_DAYS * 86400


def test_extract_user_from_token_returns_dict():
    tok = create_access_token(user_id=7, username="bob", roles=["x"])
    u = extract_user_from_token(tok)
    assert isinstance(u, dict)
    assert u["user_id"] == 7
    assert u["username"] == "bob"


def test_extract_user_from_access_token_refuses_refresh():
    refresh = create_refresh_token(user_id=1)
    assert extract_user_from_token(refresh) is None


def test_extract_user_from_refresh_token_accepts_refresh_and_refuses_access():
    refresh = create_refresh_token(user_id=3)
    access = create_access_token(user_id=3, username="x")
    assert extract_user_from_refresh_token(refresh) is not None
    assert extract_user_from_refresh_token(access) is None


def test_decode_invalid_token_returns_none():
    assert decode_token("not.a.real-jwt") is None
    assert decode_token("") is None


def test_expired_access_token_is_rejected():
    """过期的令牌和乱写的令牌一样无效 (限流也会把它归到匿名)"""
    now = int(time.time())
    claims = {
        "sub": "99",
        "username": "alice",
        "roles": ["editor"],
        "type": "access",
        "iat": now - 7200,
        "exp": now - 3600,
        "jti": "old",
    }
    tok = jwt.encode(claims, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    assert decode_token(tok) is None
    assert extract_user_from_token(tok) is None
    assert extract_user_from_refresh_token(tok) is None


def test_token_signed_with_another_key_is_rejected():
    """令牌是用 settings.SECRET_KEY 签的; 换一个密钥签出来的一律不认"""
    now = int(time.time())
    claims = {
        "sub": "99",
        "username": "alice",
        "roles": ["admin"],
        "type": "access",
        "iat": now,
        "exp": now + 900,
        "jti": "forged",
    }
    tok = jwt.encode(claims, "another-secret-that-is-not-the-settings-key", algorithm=settings.JWT_ALGORITHM)

    assert decode_token(tok) is None
    assert extract_user_from_token(tok) is None


# ---- 令牌撤销: Redis 不可用, 黑名单在进程内存里 ----


def test_revoke_and_check_in_memory(mock_redis_module):
    tok = create_access_token(user_id=1, username="x")
    assert is_token_revoked(tok) is False
    revoke_token(tok, ttl=3600)
    assert is_token_revoked(tok) is True
    # 只撤销了这一个令牌
    assert is_token_revoked(create_access_token(user_id=1, username="x")) is False


def test_revoked_token_no_longer_extracts_a_user(mock_redis_module):
    tok = create_access_token(user_id=7, username="x")
    revoke_token(tok, ttl=60)
    assert extract_user_from_token(tok) is None
    refresh = create_refresh_token(user_id=7)
    revoke_token(refresh, ttl=60)
    assert extract_user_from_refresh_token(refresh) is None


def test_default_blacklist_ttl_is_the_access_token_lifetime(mock_redis_module):
    tok = create_access_token(user_id=2, username="x")
    revoke_token(tok)
    assert security._blacklist[_token_hash(tok)] == pytest.approx(time.time() + settings.JWT_ACCESS_EXPIRE_MINUTES * 60)


def test_expired_blacklist_entry_is_dropped(mock_redis_module):
    tok = create_access_token(user_id=2, username="x")
    revoke_token(tok, ttl=3600)
    token_hash = _token_hash(tok)
    # 时间往前拨: 这条撤销记录已经过了保留期
    security._blacklist[token_hash] = time.time() - 1

    assert is_token_revoked(tok) is False
    assert token_hash not in security._blacklist  # 过期的条目会被清掉, 内存不会一直涨


async def test_revoke_and_check_in_memory_async(mock_redis_module):
    tok = create_refresh_token(user_id=5)
    assert await is_token_revoked_async(tok) is False
    await revoke_token_async(tok, ttl=60)
    assert await is_token_revoked_async(tok) is True
    assert await extract_user_from_refresh_token_async(tok) is None


# ---- 令牌撤销: Redis 可用, 黑名单同步到 Redis ----


async def test_revocation_is_shared_through_redis_and_expires(redis_backend):
    tok = create_access_token(user_id=9, username="x")
    redis_key = "blacklist:" + _token_hash(tok)

    await revoke_token_async(tok, ttl=1)

    assert await redis_backend.get(redis_key) == "1"
    assert 0 < await redis_backend.pttl(redis_key) <= 1000
    # 别的进程: 内存里没有这条记录, 靠 Redis 也能认出它被撤销了
    security._blacklist.clear()
    assert await is_token_revoked_async(tok) is True
    assert await is_token_revoked_async(create_access_token(user_id=9, username="x")) is False

    # 保留期过去之后: Redis 里的记录过期, 令牌不再被视为已撤销 (它自己的有效期也早就过了)
    await asyncio.sleep(1.3)
    security._blacklist.clear()
    assert await redis_backend.exists(redis_key) == 0
    assert await is_token_revoked_async(tok) is False


# ---- 登录失败计数的 key ----


def test_login_failure_key_is_lowercased_and_defaults_the_ip():
    assert login_failure_key(" Alice ", "1.2.3.4") == "alice:1.2.3.4"
    assert login_failure_key("bob", None) == "bob:unknown"
    assert login_failure_key(None, None) == ":unknown"


# ---- 弱口令黑名单 ----


@pytest.mark.parametrize(
    "pwd",
    [
        "123456",
        "123456789",
        "password",
        "admin",
        "admin123",
        "root",
        "qwerty",
        "iloveyou",
        "woaini",
        "abc123",
        "111111",
        "000000",
    ],
)
def test_common_password_is_weak(pwd):
    assert is_weak_password(pwd) is True


def test_all_digits_password_is_weak():
    assert is_weak_password("987654321") is True


def test_empty_and_blank_password_weak():
    assert is_weak_password("") is True
    assert is_weak_password("   ") is True


def test_strong_password_not_weak():
    assert is_weak_password("Str0ng!Pass-2024") is False


# ---- 输入黑名单 ----


@pytest.mark.parametrize(
    "value",
    [
        "<script>alert(1)</script>",
        "javascript:alert(1)",
        "<img src=x onerror=alert(1)>",
        "<svg onload=alert(1)>",
        "<iframe src=x>",
        "expression(alert(1))",
        "document.cookie",
    ],
)
def test_blocked_input_markers(value):
    assert contains_blocked_input(value) is True


def test_control_chars_blocked():
    assert contains_blocked_input("hello\x00world") is True
    assert contains_blocked_input("a\x1fb") is True


def test_benign_input_not_blocked():
    assert contains_blocked_input("正常的中文用户名123") is False
    assert contains_blocked_input("user@example.com") is False
    assert contains_blocked_input("") is False
    assert contains_blocked_input(None) is False
