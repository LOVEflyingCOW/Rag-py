"""B1 · 单元测试 — OAuth state + nonce 绑定与消费

对应模块: app.api.v1.oauth
仅覆盖纯函数 / 内存降级存储逻辑，不触发真实三方请求。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.api.v1.oauth import (  # noqa: E402
    _store_state,
    _consume_state,
    _extract_id_token_nonce,
    _auth_state,
)


@pytest.mark.asyncio
async def test_state_nonce_roundtrip_and_single_use(monkeypatch):
    # 关闭 Redis 分支，只测内存降级存储
    monkeypatch.setattr("app.api.v1.oauth.is_redis_available", lambda: False)
    _auth_state.clear()

    await _store_state("state-abc", "github", "nonce-xyz")
    nonce = await _consume_state("state-abc", "github")
    assert nonce == "nonce-xyz"

    # state 一次性消费: 第二次必须返回 None (防重放)
    assert await _consume_state("state-abc", "github") is None


@pytest.mark.asyncio
async def test_state_provider_mismatch_rejected(monkeypatch):
    monkeypatch.setattr("app.api.v1.oauth.is_redis_available", lambda: False)
    _auth_state.clear()

    await _store_state("state-def", "github", "nonce-1")
    # 用 google 去消费 github 的 state → 拒绝
    assert await _consume_state("state-def", "google") is None


def test_extract_id_token_nonce():
    payload = base64.urlsafe_b64encode(
        json.dumps({"nonce": "abc123"}).encode("utf-8")
    ).decode("utf-8").rstrip("=")
    id_token = f"header.{payload}.signature"
    assert _extract_id_token_nonce(id_token) == "abc123"


def test_extract_id_token_nonce_missing_claim():
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "user-1"}).encode("utf-8")
    ).decode("utf-8").rstrip("=")
    id_token = f"header.{payload}.signature"
    assert _extract_id_token_nonce(id_token) is None


def test_extract_id_token_nonce_malformed():
    assert _extract_id_token_nonce("not-a-jwt") is None
    assert _extract_id_token_nonce("") is None
    assert _extract_id_token_nonce(None) is None