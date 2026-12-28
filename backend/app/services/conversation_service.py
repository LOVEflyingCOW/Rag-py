"""对话服务 —— 持久化用户的多轮对话历史

说明:
- Conversation: 一次"对话"容器（类似会话）
- ChatMessageRecord: 单条消息（user / assistant / system）
- 为 RAG 提供历史上下文 + 后续检索优化依据
"""

from __future__ import annotations

import json

from collections.abc import Sequence
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.logging import logger
from app.models.entities.conversation import ChatMessageRecord as Message
from app.models.entities.conversation import Conversation
from app.processors import ChatMessage as LlmChatMessage
from app.services.access import kb_readable


class ConversationService:
    """对话历史服务"""

    MAX_MESSAGES_PER_CONVERSATION = 200
    MAX_CONVERSATIONS_PER_USER = 50

    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------- 会话: 创建 / 查询 ----------
    async def create_conversation(
        self,
        user_id: int,
        title: str = "新对话",
        knowledge_base_id: Optional[int] = None,
    ) -> Optional[Conversation]:
        """创建一个新的对话会话

        若指定了 knowledge_base_id，会先校验用户对该知识库的读取权限（含租户隔离）。
        """
        if knowledge_base_id is not None:
            kb = await kb_readable(self.db, knowledge_base_id, user_id)
            if kb is None:
                return None

        # 超限清理：删除最旧的
        result = await self.db.execute(
            select(func.count()).select_from(Conversation).where(Conversation.user_id == user_id)
        )
        total = result.scalar()
        if total >= self.MAX_CONVERSATIONS_PER_USER:
            result = await self.db.execute(
                select(Conversation).where(Conversation.user_id == user_id).order_by(Conversation.updated_at.asc())
            )
            oldest = result.scalars().first()
            if oldest:
                await self.db.execute(delete(Message).where(Message.conversation_id == oldest.id))
                await self.db.delete(oldest)
                await self.db.commit()
                logger.info("ConversationService: 清理用户 %d 最旧的会话 %d", user_id, oldest.id)

        conv = Conversation(
            user_id=user_id,
            title=title[:80] or "新对话",
            knowledge_base_id=knowledge_base_id,
        )
        self.db.add(conv)
        await self.db.commit()
        await self.db.refresh(conv)
        return conv

    async def list_conversations(self, user_id: int) -> List[Dict[str, Any]]:
        """列出用户的所有会话（按更新时间倒序），消息数一次性聚合查询"""
        stmt = (
            select(Conversation, func.count(Message.id).label("message_count"))
            .outerjoin(Message, Message.conversation_id == Conversation.id)
            .where(Conversation.user_id == user_id)
            .group_by(Conversation.id)
            .order_by(Conversation.updated_at.desc())
        )
        result = await self.db.execute(stmt)
        out: List[Dict[str, Any]] = []
        for c, msg_count in result.all():
            out.append(
                {
                    "id": c.id,
                    "title": c.title,
                    "knowledge_base_id": c.knowledge_base_id,
                    "created_at": c.created_at,
                    "updated_at": c.updated_at,
                    "message_count": msg_count,
                }
            )
        return out

    async def get_conversation(self, conv_id: int, user_id: Optional[int]) -> Optional[Conversation]:
        """获取单个会话（带所属校验；user_id=None 表示已在外部校验过）"""
        result = await self.db.execute(select(Conversation).where(Conversation.id == conv_id))
        conv = result.scalars().first()
        if conv is None:
            return None
        if user_id is not None and conv.user_id != user_id:
            return None
        return conv

    async def rename_conversation(self, conv_id: int, user_id: int, new_title: str) -> Optional[Conversation]:
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return None
        conv.title = (new_title or "")[:80] or "新对话"
        conv.updated_at = utcnow()
        await self.db.commit()
        await self.db.refresh(conv)
        return conv

    async def delete_conversation(self, conv_id: int, user_id: int) -> bool:
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return False
        await self.db.execute(delete(Message).where(Message.conversation_id == conv.id))
        await self.db.delete(conv)
        await self.db.commit()
        return True

    # ---------- 消息: 追加 / 查询 ----------
    async def append_user_message(
        self, conv_id: int, content: str, user_id: int, extra: Optional[Dict[str, Any]] = None
    ) -> Optional[Message]:
        """追加一条 user 消息"""
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return None
        msg = await self._append_message(conv_id=conv.id, role="user", content=content, extra=extra)
        conv.updated_at = utcnow()
        cnt_result = await self.db.execute(
            select(func.count()).select_from(Message).where(Message.conversation_id == conv.id)
        )
        msg_count = cnt_result.scalar()
        if msg_count <= 2 and (conv.title in ("新对话", "New Conversation", None, "")):
            conv.title = content[:30]
        await self.db.commit()
        return msg

    async def append_assistant_message(
        self,
        conv_id: int,
        content: str,
        user_id: int,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[Message]:
        """追加一条 assistant 消息"""
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return None
        msg = await self._append_message(conv_id=conv.id, role="assistant", content=content, extra=extra)
        conv.updated_at = utcnow()
        await self.db.commit()
        return msg

    async def _append_message(
        self, conv_id: int, role: str, content: str, extra: Optional[Dict[str, Any]] = None
    ) -> Message:
        msg = Message(
            conversation_id=conv_id,
            role=role,
            content=content,
            retrieved_contexts=json.dumps(extra or {}, ensure_ascii=False) if extra else None,
        )
        self.db.add(msg)

        # 超限：删除最早的超出部分
        cnt_result = await self.db.execute(
            select(func.count()).select_from(Message).where(Message.conversation_id == conv_id)
        )
        total = cnt_result.scalar()
        if total > self.MAX_MESSAGES_PER_CONVERSATION:
            result = await self.db.execute(
                select(Message)
                .where(Message.conversation_id == conv_id)
                .order_by(Message.id.asc())
                .limit(total - self.MAX_MESSAGES_PER_CONVERSATION)
            )
            to_remove = result.scalars().all()
            for m in to_remove:
                await self.db.delete(m)

        await self.db.flush()
        await self.db.commit()
        await self.db.refresh(msg)
        return msg

    async def get_messages(
        self,
        conv_id: int,
        user_id: int,
        limit: int = 50,
        roles: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """获取一个会话最近 limit 条消息（按时间顺序，最新的在末尾）

        先按倒序取出最近的 limit 条, 再按正序返回。
        以前的写法是「升序 + limit」, 取到的是最早的 limit 条: 会话一长, 接口和 LLM 上下文里
        看到的永远是开头那几条, 最新聊的内容反而看不到。

        Args:
            roles: 只要这些角色的消息 (在 SQL 里过滤, 非对话消息不会占掉 limit 的名额)
        """
        conv = await self.get_conversation(conv_id, user_id)
        if conv is None:
            return []
        limit = max(1, int(limit))
        conditions = [Message.conversation_id == conv.id]
        if roles:
            conditions.append(Message.role.in_(tuple(roles)))
        latest_ids = select(Message.id).where(*conditions).order_by(Message.id.desc()).limit(limit).subquery()
        result = await self.db.execute(
            select(Message).where(Message.id.in_(select(latest_ids.c.id))).order_by(Message.id.asc())
        )
        msgs = result.scalars().all()
        out: List[Dict[str, Any]] = []
        for m in msgs:
            try:
                meta = json.loads(m.retrieved_contexts) if m.retrieved_contexts else {}
            except Exception:
                meta = {}
            out.append(
                {
                    "id": m.id,
                    "conversation_id": m.conversation_id,
                    "role": m.role,
                    "content": m.content,
                    "metadata": meta,
                    "created_at": m.created_at,
                }
            )
        return out

    async def get_llm_context(
        self,
        conv_id: int,
        user_id: int,
        max_turns: int = 6,
    ) -> List[LlmChatMessage]:
        """获取给 LLM 作为上下文的最近若干轮对话 (只有 user / assistant 两种角色)"""
        messages = await self.get_messages(conv_id, user_id, limit=max_turns * 2, roles=("user", "assistant"))
        return [LlmChatMessage(role=m["role"], content=m["content"]) for m in messages]


__all__ = ["ConversationService"]
