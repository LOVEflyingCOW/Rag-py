"""外部集成渠道的访问令牌 (webhook token)

一条渠道配置 = 一个随机令牌。数据库只存令牌的 SHA-256, 明文只在创建时返回一次。

令牌是 secrets 生成的随机串 (不是从 SECRET_KEY 和日期算出来的), 所以:
  - 没有数据库就伪造不出令牌
  - 每个渠道一个令牌, 可以单独吊销
  - 默认不过期; 要过期就设 expires_at (WEBHOOK_TOKEN_TTL_DAYS)

旧实现的问题 (已废弃): 令牌是从 SECRET_KEY 和「当天日期」算出来的签名, 而且校验时还接受一个
写死在源码里的默认 salt —— 任何人都能为任意知识库算出当天有效的令牌; 另外令牌绑定日期, 一两天后就失效。
"""

from __future__ import annotations

import hashlib
import secrets

from datetime import timedelta
from typing import List, Optional, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.config import settings
from app.models.entities.auth import IntegrationChannel
from app.services.access import requires_kb_owner_or_admin


TOKEN_PREFIX = "whk_"
# last_used_at 最多每这么多秒更新一次 (别每个 webhook 请求都写库)
_LAST_USED_UPDATE_INTERVAL = 60

VALID_CHANNELS = {"generic_http", "shopify", "wechat", "slack", "custom"}


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token() -> Tuple[str, str, str]:
    """返回 (明文令牌, 令牌哈希, 用于展示的前几位)"""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return raw, _hash_token(raw), raw[:10]


async def create_channel(
    db: AsyncSession,
    kb_id: int,
    channel: str,
    created_by: int,
    label: Optional[str] = None,
    ttl_days: Optional[int] = None,
) -> Tuple[IntegrationChannel, str]:
    """给知识库创建一个渠道令牌。返回 (渠道记录, 明文令牌) —— 明文只在这时能拿到。"""
    if channel not in VALID_CHANNELS:
        raise ValueError("channel 必须是 %s 之一" % sorted(VALID_CHANNELS))
    raw, token_hash, hint = generate_token()
    days = settings.WEBHOOK_TOKEN_TTL_DAYS if ttl_days is None else ttl_days
    record = IntegrationChannel(
        knowledge_base_id=kb_id,
        channel=channel,
        label=(label or None),
        token_hash=token_hash,
        token_hint=hint,
        created_by=created_by,
        is_active=True,
        expires_at=(utcnow() + timedelta(days=days)) if days and days > 0 else None,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record, raw


async def authenticate(db: AsyncSession, raw_token: str) -> Optional[IntegrationChannel]:
    """按明文令牌找出对应的、仍然有效的渠道; 找不到或已失效返回 None"""
    if not raw_token or not raw_token.startswith(TOKEN_PREFIX):
        return None
    record = (
        (await db.execute(select(IntegrationChannel).where(IntegrationChannel.token_hash == _hash_token(raw_token))))
        .scalars()
        .first()
    )
    if record is None or not record.is_active:
        return None
    if record.expires_at is not None and record.expires_at <= utcnow():
        return None

    now = utcnow()
    if record.last_used_at is None or (now - record.last_used_at).total_seconds() >= _LAST_USED_UPDATE_INTERVAL:
        await db.execute(update(IntegrationChannel).where(IntegrationChannel.id == record.id).values(last_used_at=now))
        await db.commit()
    return record


async def list_channels(
    db: AsyncSession, kb_id: int, user_id: int, is_admin: bool = False
) -> Optional[List[IntegrationChannel]]:
    """列出知识库的渠道 (只给所有者 / 管理员)。没权限返回 None。"""
    kb = await requires_kb_owner_or_admin(db, kb_id, user_id=user_id, is_admin=is_admin)
    if kb is None:
        return None
    return list(
        (
            await db.execute(
                select(IntegrationChannel)
                .where(IntegrationChannel.knowledge_base_id == kb_id)
                .order_by(IntegrationChannel.id)
            )
        )
        .scalars()
        .all()
    )


async def revoke_channel(
    db: AsyncSession,
    channel_id: int,
    user_id: int,
    is_admin: bool = False,
    knowledge_base_id: Optional[int] = None,
) -> bool:
    """吊销一个渠道令牌 (只给所有者 / 管理员)

    Args:
        knowledge_base_id: 给出时, 渠道必须属于这个知识库 —— 路径里的 kb_id 不是装饰, 不能被忽略
    """
    record = await db.get(IntegrationChannel, channel_id)
    if record is None:
        return False
    if knowledge_base_id is not None and record.knowledge_base_id != knowledge_base_id:
        return False
    kb = await requires_kb_owner_or_admin(db, record.knowledge_base_id, user_id=user_id, is_admin=is_admin)
    if kb is None:
        return False
    record.is_active = False
    await db.commit()
    return True


def channel_summary(record: IntegrationChannel) -> dict:
    """对外展示用的渠道信息 (不含令牌)"""
    now = utcnow()
    expired = record.expires_at is not None and record.expires_at <= now
    return {
        "id": record.id,
        "channel": record.channel,
        "label": record.label,
        "knowledge_base_id": record.knowledge_base_id,
        "token_hint": record.token_hint,
        "is_active": record.is_active and not expired,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
    }


__all__ = [
    "VALID_CHANNELS",
    "TOKEN_PREFIX",
    "generate_token",
    "create_channel",
    "authenticate",
    "list_channels",
    "revoke_channel",
    "channel_summary",
]
