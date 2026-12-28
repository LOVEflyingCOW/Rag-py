"""Conversation API - 对话会话历史管理

所有接口都需要登录, 并按操作检查 conversation:read / create / delete 权限。
无权访问、不存在等情况返回真正的 HTTP 状态码 (403 / 404), 而不是 200 里带一个 code 字段。
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_db_dep, require_permission
from app.models.response import ApiResponse
from app.services.conversation_service import ConversationService


router = APIRouter(prefix="/conversation", tags=["Conversation"])


# --- Pydantic Schemas ---


class ConversationCreate(BaseModel):
    """创建会话"""

    title: Optional[str] = Field(default="新对话", max_length=80)
    knowledge_base_id: Optional[int] = None


class ConversationItem(BaseModel):
    """会话列表项"""

    id: int
    title: str
    knowledge_base_id: Optional[int] = None
    message_count: int = 0
    updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class MessageItem(BaseModel):
    """单条消息"""

    id: int
    role: str
    content: str
    metadata: Optional[dict] = None
    created_at: Optional[datetime] = None


def _conversation_not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在或无权访问")


@router.get("", response_model=ApiResponse[List[ConversationItem]])
async def list_conversations(
    user: CurrentUser = Depends(require_permission("conversation", "read")),
    db: AsyncSession = Depends(get_db_dep),
):
    """列出当前用户的所有会话"""
    service = ConversationService(db)
    raw = await service.list_conversations(user.user_id)
    items = [
        ConversationItem(
            id=r["id"],
            title=r["title"],
            knowledge_base_id=r["knowledge_base_id"],
            message_count=r.get("message_count", 0),
            created_at=r.get("created_at"),
            updated_at=r.get("updated_at"),
        )
        for r in raw
    ]
    return ApiResponse[List[ConversationItem]](data=items)


@router.post("", response_model=ApiResponse[ConversationItem])
async def create_conversation(
    payload: ConversationCreate,
    user: CurrentUser = Depends(require_permission("conversation", "create")),
    db: AsyncSession = Depends(get_db_dep),
):
    """创建一个新会话 (指定知识库时, 调用者必须对该知识库有读权限)"""
    service = ConversationService(db)
    conv = await service.create_conversation(
        user_id=user.user_id,
        title=payload.title or "新对话",
        knowledge_base_id=payload.knowledge_base_id,
    )
    if conv is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="知识库不存在或无权访问")
    return ApiResponse[ConversationItem](
        data=ConversationItem(
            id=conv.id,
            title=conv.title,
            knowledge_base_id=conv.knowledge_base_id,
            message_count=0,
            created_at=conv.created_at,
            updated_at=conv.updated_at,
        )
    )


@router.get("/{conv_id}", response_model=ApiResponse[List[MessageItem]])
async def get_messages(
    conv_id: int,
    user: CurrentUser = Depends(require_permission("conversation", "read")),
    db: AsyncSession = Depends(get_db_dep),
    limit: int = 50,
):
    """获取一个会话最近的消息 (按时间顺序, 最新的在末尾)"""
    service = ConversationService(db)

    conv = await service.get_conversation(conv_id, user.user_id)
    if conv is None:
        raise _conversation_not_found()

    raw = await service.get_messages(conv_id, user.user_id, limit=max(1, min(limit, 500)))
    items = [
        MessageItem(
            id=m["id"],
            role=m["role"],
            content=m["content"],
            metadata=m.get("metadata"),
            created_at=m.get("created_at"),
        )
        for m in raw
    ]
    return ApiResponse[List[MessageItem]](data=items)


@router.delete("/{conv_id}", response_model=ApiResponse[bool])
async def delete_conversation(
    conv_id: int,
    user: CurrentUser = Depends(require_permission("conversation", "delete")),
    db: AsyncSession = Depends(get_db_dep),
):
    """删除一个会话及其所有消息"""
    service = ConversationService(db)
    ok = await service.delete_conversation(conv_id, user.user_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在或无权删除")
    return ApiResponse[bool](data=True, message="已删除")


__all__ = ["router"]
