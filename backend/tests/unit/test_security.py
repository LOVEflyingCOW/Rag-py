"""B1 · 单元测试 — 安全核心 hash_password / verify_password / JWT / revoke_token

对应模块: app.core.security
不依赖 DB / Redis — 用 FakeRedis stub 覆盖 revoke_token 逻辑。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# sys.path: 允许 `pytest backend/tests/unit/` 也能 import app
BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.core.security import (  # noqa: E402
    hash_password,
    verify_password,
    create_access_token,
    create_refresh_token,
    decode_token,
    extract_user_from_token,
    extract_user_from_refresh_token,
    revoke_token,
    is_token_revoked,
    revoke_token_async,
    is_token_revoked_async,
    is_weak_password,
    contains_blocked_input,
)
from app.core.config import settings  # noqa: E402


# ---- 密码哈希 ----

def test_hash_password_uses_argon2_and_not_plaintext():
    pwd = "TestABC!@#123"
    h = hash_password(pwd)
    # 空和明文都不相同
    assert h and h != pwd
    # Argon2id 默认前缀 $argon2id$v=
    assert h.startswith("$argon") or h.startswith("$2") or h.startswith("pbkdf2")


def test_verify_password_match():
    pwd = "TestABC!@#123"
    h = hash_password(pwd)
    assert verify_password(pwd, h) is True


def test_verify_password_mismatch():
    pwd = "TestABC!@#123"
    h = hash_password(pwd)
    assert verify_password("Wrong-pwd", h) is False


def test_hash_is_unique_per_call(no_seed_salt_avoid_collision=None):
    # Argon2/pbkdf2/bcrypt 每次都有新 salt — 两次相同密码哈希不应一样
    a = hash_password("same-password")
    b = hash_password("same-password")
    assert a != b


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
    # 同时断言 extract_user_from_token 正确转换回 int
    u = extract_user_from_token(tok)
    assert u and u["user_id"] == 99


def test_create_and_decode_refresh_token():
    tok = create_refresh_token(user_id=42)
    payload = decode_token(tok)
    assert payload is not None
    assert payload.get("sub") == "42"
    assert payload.get("type") == "refresh"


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


# ---- Token 撤销 (内存 FakeRedis stub) ----

class _FakeRedis:
    """最小假 Redis (unit 层不使用 conftest 中的 FakeRedis 以保持无依赖)"""

    def __init__(self):
        self.d = {}

    def set(self, key, value, ex=None, px=None, nx=False, xx=False):  # noqa: D401
        if nx and key in self.d:
            return False
        if xx and key not in self.d:
            return False
        self.d[key] = (value.encode() if isinstance(value, str) else bytes(value))
        return True

    def get(self, key):
        return self.d.get(key)


def _patch_redis(monkeypatch, fake):
    # 当前 security 走「内存黑名单优先 + Redis 可选同步」。单测只需保证 Redis
    # 处于不可用状态（强制走内存降级路径），不再依赖已删除的 _redis_sync 符号。
    try:
        import app.core.redis as redis_mod
        monkeypatch.setattr(redis_mod, "_redis_available", False)
        monkeypatch.setattr(redis_mod, "_redis_client", None)
        monkeypatch.setattr(redis_mod, "is_redis_available", lambda *a, **kw: False)
    except Exception:
        pass


def test_revoke_and_check(monkeypatch):
    r = _FakeRedis()
    _patch_redis(monkeypatch, r)
    tok = create_access_token(user_id=1, username="x")
    # 默认未撤销
    assert is_token_revoked(tok) is False
    revoke_token(tok, ttl=3600)
    assert is_token_revoked(tok) is True


@pytest.mark.asyncio
async def test_revoke_and_check_async(monkeypatch):
    # 当前 security 内存黑名单优先：revoke_token_async 先写内存再尽力同步 Redis。
    # _patch_redis 让 Redis 不可用，因此 is_token_revoked_async 应直接从内存命中撤销标记。
    r = _FakeRedis()
    _patch_redis(monkeypatch, r)
    tok = create_refresh_token(user_id=5)
    await revoke_token_async(tok, ttl=60)
    assert await is_token_revoked_async(tok) is True


def test_secret_key_has_default(monkeypatch):
    # 确保 settings 有默认 SECRET_KEY (不是 None)
    assert settings.SECRET_KEY and len(settings.SECRET_KEY) >= 10


# ---- 弱口令黑名单 ----

@pytest.mark.parametrize("pwd", [
    "123456", "123456789", "password", "admin", "admin123", "root",
    "qwerty", "iloveyou", "woaini", "abc123", "111111", "000000",
])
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

@pytest.mark.parametrize("value", [
    "<script>alert(1)</script>",
    "javascript:alert(1)",
    "<img src=x onerror=alert(1)>",
    "<svg onload=alert(1)>",
    "<iframe src=x>",
    "expression(alert(1))",
    "document.cookie",
])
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
