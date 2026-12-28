from __future__ import annotations

import asyncio

from typing import List, Optional, Tuple

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities.knowledge_base import KnowledgeBase
from app.models.schemas import KnowledgeBaseCreate, KnowledgeBaseUpdate
from app.processors.embedding.embedding_service import get_embedding_service, is_legacy_embedding_label
from app.services.access import (
    get_user_tenant_id,
    kb_readable,
    requires_kb_owner_or_admin,
)


class KnowledgeBaseService:
    """知识库服务 - 封装所有知识库的业务逻辑"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, payload: KnowledgeBaseCreate, user_id: Optional[int]) -> KnowledgeBase:
        """创建知识库"""
        tenant_id = await get_user_tenant_id(self.db, user_id)
        # embedding_model 这一列记的是「这个库的向量是哪个 embedding 算的」指纹, 由服务端填。
        # 一个库只能有一套 embedding (两套向量的相似度不可比), 所以调用方指定别的模型没有意义。
        signature = get_embedding_service().signature
        requested = (payload.embedding_model or "").strip()
        if requested and not is_legacy_embedding_label(requested) and requested != signature:
            raise ValueError(
                "知识库的向量统一由服务端当前的 embedding (%s) 生成, 不能单独指定 %r" % (signature, requested)
            )
        kb = KnowledgeBase(
            name=payload.name,
            description=payload.description,
            user_id=user_id,
            tenant_id=tenant_id,
            embedding_model=signature,
            chunk_size=payload.chunk_size or 500,
            chunk_overlap=payload.chunk_overlap or 50,
            is_public=payload.is_public or False,
            status="active",
            total_documents=0,
            total_chunks=0,
        )
        self.db.add(kb)
        await self.db.commit()
        await self.db.refresh(kb)
        return kb

    async def get_by_id(self, kb_id: int, user_id: Optional[int] = None) -> Optional[KnowledgeBase]:
        """通过 ID 获取知识库（用户仅能访问自己/同租户的或公开的）

        访问过滤耦合了用户身份与租户，统一走 access.kb_readable，
        避免使用仅以 kb_id 为 key 的缓存导致跨用户/跨租户元数据泄漏。
        """
        return await kb_readable(self.db, kb_id, user_id)

    async def list(
        self, user_id: Optional[int] = None, page: int = 1, page_size: int = 20, keyword: Optional[str] = None
    ) -> Tuple[List[KnowledgeBase], int]:
        """获取知识库列表

        Returns:
            (知识库列表, 总条数)
        """
        conditions = []
        requester_tenant_id: Optional[int] = None

        if user_id is not None:
            requester_tenant_id = await get_user_tenant_id(self.db, user_id)
            # 自己的知识库（无论公共/私有、是否绑定租户）都可访问
            # 其他知识库仅当：公开 且（未绑定租户 或 与请求者同租户）
            public_cond = and_(
                KnowledgeBase.is_public.is_(True),
                or_(
                    KnowledgeBase.tenant_id.is_(None),
                    KnowledgeBase.tenant_id == requester_tenant_id,
                ),
            )
            conditions.append(
                or_(
                    KnowledgeBase.user_id == user_id,
                    public_cond,
                )
            )
        else:
            # 匿名：仅公开且未绑定租户的“全局公开”知识库
            conditions.append(
                and_(
                    KnowledgeBase.is_public.is_(True),
                    KnowledgeBase.tenant_id.is_(None),
                )
            )

        if keyword:
            like_pattern = "%" + keyword + "%"
            conditions.append(
                or_(
                    KnowledgeBase.name.like(like_pattern),
                    KnowledgeBase.description.like(like_pattern),
                )
            )

        # 总条数
        count_stmt = select(func.count()).select_from(KnowledgeBase)
        for cond in conditions:
            count_stmt = count_stmt.where(cond)
        total_result = await self.db.execute(count_stmt)
        total = total_result.scalar()

        # 分页列表
        items_stmt = select(KnowledgeBase)
        for cond in conditions:
            items_stmt = items_stmt.where(cond)
        items_stmt = (
            items_stmt.order_by(KnowledgeBase.updated_at.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        items_result = await self.db.execute(items_stmt)
        items = items_result.scalars().all()

        return items, total

    async def update(
        self,
        kb_id: int,
        payload: KnowledgeBaseUpdate,
        user_id: int,
        is_admin: bool = False,
    ) -> Optional[KnowledgeBase]:
        """更新知识库（仅限所有者或管理员）"""
        kb = await requires_kb_owner_or_admin(self.db, kb_id, user_id=user_id, is_admin=is_admin)

        if kb is None:
            return None

        update_data = payload.dict(exclude_unset=True)
        # embedding 指纹是派生的 (换 embedding 走服务端配置 + 重建), 不接受通过更新接口修改
        requested_model = (update_data.pop("embedding_model", None) or "").strip()
        if (
            requested_model
            and not is_legacy_embedding_label(requested_model)
            and requested_model != (kb.embedding_model or "").strip()
        ):
            raise ValueError(
                "embedding_model 不能通过更新接口修改: 换 embedding 需要改服务端配置并重建索引 (python -m app.cli reindex)"
            )
        for field, value in update_data.items():
            if value is not None:
                setattr(kb, field, value)

        await self.db.commit()
        await self.db.refresh(kb)

        # 失效缓存
        from app.core.cache import invalidate_kb_cache

        await invalidate_kb_cache(kb_id)

        return kb

    async def delete(self, kb_id: int, user_id: int, is_admin: bool = False) -> bool:
        """删除知识库（仅限所有者或管理员）

        级联删除：文档分块 → 文档 → 会话消息 → 会话 → 知识库
        """
        kb = await requires_kb_owner_or_admin(self.db, kb_id, user_id=user_id, is_admin=is_admin)

        if kb is None:
            return False

        from app.models.entities.conversation import ChatMessageRecord, Conversation
        from app.models.entities.document import Document, DocumentChunk
        from app.services import ingestion
        from app.services.vector_index import invalidate_kb

        # 1) 删除所有分块（通过 knowledge_base_id 直接关联; 向量存在分块行里, 随之一起删除）
        await self.db.execute(delete(DocumentChunk).where(DocumentChunk.knowledge_base_id == kb_id))

        # 2) 删除所有文档
        await self.db.execute(delete(Document).where(Document.knowledge_base_id == kb_id))

        # 3) 删除会话消息（先查会话 ID，再删消息）
        conv_stmt = select(Conversation).where(Conversation.knowledge_base_id == kb_id)
        conv_result = await self.db.execute(conv_stmt)
        conv_ids = [c.id for c in conv_result.scalars().all()]
        if conv_ids:
            await self.db.execute(delete(ChatMessageRecord).where(ChatMessageRecord.conversation_id.in_(conv_ids)))

        # 4) 删除会话
        await self.db.execute(delete(Conversation).where(Conversation.knowledge_base_id == kb_id))

        # 5) 删除知识库本身
        await self.db.delete(kb)
        await self.db.commit()

        # 6) 磁盘上的上传文件 (以前删知识库不删文件, data/uploads 里越积越多)
        await asyncio.to_thread(ingestion.remove_kb_files, kb_id)

        # 7) 进程内缓存
        invalidate_kb(kb_id)
        from app.services.retrieval_service import _keyword_cache

        _keyword_cache.pop(kb_id, None)

        # 失效缓存
        from app.core.cache import invalidate_kb_cache

        await invalidate_kb_cache(kb_id)

        return True

    async def increment_documents(self, kb_id: int, delta: int = 1) -> None:
        """更新文档计数"""
        result = await self.db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
        kb = result.scalars().first()
        if kb:
            kb.total_documents = max(0, kb.total_documents + delta)
            await self.db.commit()

    async def increment_chunks(self, kb_id: int, delta: int = 1) -> None:
        """更新分块计数"""
        result = await self.db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
        kb = result.scalars().first()
        if kb:
            kb.total_chunks = max(0, kb.total_chunks + delta)
            await self.db.commit()
