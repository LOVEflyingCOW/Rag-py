"""统一的租户与知识库访问控制辅助函数。

集中放置 H7 多租户隔离逻辑，供 KB / Document / Retrieval / Chat / Agent 各层复用，
避免每处各自实现一套权限判断导致漏校验。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities.user import User
from app.models.entities.knowledge_base import KnowledgeBase


async def get_user_tenant_id(db: AsyncSession, user_id: Optional[int]) -> Optional[int]:
    """获取用户的 tenant_id。

    user_id 为空或用户不存在时返回 None（匿名访问）。
    """
    if user_id is None:
        return None
    result = await db.execute(select(User.tenant_id).where(User.id == user_id))
    row = result.first()
    return row.tenant_id if row else None


def tenant_denies_access(kb: KnowledgeBase, requester_tenant_id: Optional[int]) -> bool:
    """租户隔离检查。

    - 知识库未绑定租户（历史数据，tenant_id IS NULL）→ 不隔离，沿用 owner/public 规则。
    - 知识库绑定租户 → 仅同租户可访问；匿名或未知租户一律拒绝。
    """
    if kb.tenant_id is None:
        return False
    if requester_tenant_id is None:
        return True
    return kb.tenant_id != requester_tenant_id


def user_can_read_kb(
    kb: Optional[KnowledgeBase],
    user_id: Optional[int],
    requester_tenant_id: Optional[int],
) -> bool:
    """读取权限：同租户下的公开库或所有者可见。"""
    if kb is None:
        return False
    if tenant_denies_access(kb, requester_tenant_id):
        return False
    if kb.is_public:
        return True
    if user_id is not None and kb.user_id == user_id:
        return True
    return False


async def kb_readable(
    db: AsyncSession,
    kb_id: int,
    user_id: Optional[int],
) -> Optional[KnowledgeBase]:
    """基于用户 ID 检查知识库读取权限，返回可访问的 KB 或 None。"""
    result = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
    kb = result.scalars().first()
    if kb is None:
        return None
    requester_tenant_id = await get_user_tenant_id(db, user_id)
    return kb if user_can_read_kb(kb, user_id, requester_tenant_id) else None


async def requires_kb_owner_or_admin(
    db: AsyncSession,
    kb_id: int,
    user_id: Optional[int] = None,
    is_admin: bool = False,
) -> Optional[KnowledgeBase]:
    """写/管理权限：知识库所有者或全局管理员。

    以整数 user_id + is_admin 布尔值入参，兼容服务层现有签名，
    避免将 CurrentUser/JWT 对象耦合进 Service 层。
    """
    result = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
    kb = result.scalars().first()
    if kb is None:
        return None
    if is_admin:
        return kb
    if user_id is not None and kb.user_id == user_id:
        return kb
    return None