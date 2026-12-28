"""Document Service - 文档业务服务

上传、分块、向量化、检索、删除的业务流程。实际的入库逻辑在 app.services.ingestion
(同步实现, 这里通过线程调用), Celery 任务用的是同一份逻辑。

删除: chunk 行带着向量一起删掉。向量只存在 chunks 表里, 所以不存在「文档删了还能搜到」的情况。
"""

from __future__ import annotations

import asyncio

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.core.task_dispatch import dispatch, workers_alive
from app.models.entities.document import Document
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors import DocumentProcessor
from app.processors.embedding.embedding_service import get_embedding_service
from app.services import ingestion
from app.services.access import kb_readable, requires_kb_owner_or_admin
from app.services.retrieval_service import RetrievalService
from app.services.vector_index import invalidate_kb


class UnsupportedDocumentError(ValueError):
    """文件类型不支持 (带用户可读的原因)"""


def _forget_cached_index(kb_id: Optional[int]) -> None:
    if kb_id is None:
        return
    invalidate_kb(kb_id)
    from app.services.retrieval_service import _keyword_cache

    _keyword_cache.pop(kb_id, None)


class DocumentService:
    """文档服务"""

    def __init__(self, db: AsyncSession):
        self.db = db
        self._processor: Optional[DocumentProcessor] = None

    # ============================================================
    # 依赖的处理器
    # ============================================================
    @property
    def processor(self) -> DocumentProcessor:
        if self._processor is None:
            self._processor = DocumentProcessor(chunk_size=500, chunk_overlap=50)
        return self._processor

    @property
    def embedding(self):
        return get_embedding_service()

    @property
    def ASYNC_THRESHOLD(self) -> int:
        """超过这个大小的文件交给 Celery; 否则当场处理"""
        return settings.UPLOAD_INLINE_MAX_BYTES

    # ============================================================
    #  权限检查
    # ============================================================
    async def _check_kb_owner(self, kb_id: int, user_id: int, is_admin: bool = False) -> Optional[KnowledgeBase]:
        return await requires_kb_owner_or_admin(self.db, kb_id, user_id=user_id, is_admin=is_admin)

    async def _check_document_owner(self, doc_id: int, user_id: int, is_admin: bool = False) -> Optional[Document]:
        doc = await self.db.get(Document, doc_id)
        if doc is None:
            return None
        kb = await requires_kb_owner_or_admin(self.db, doc.knowledge_base_id, user_id=user_id, is_admin=is_admin)
        return doc if kb else None

    # ============================================================
    #  处理 (在线程里跑同步逻辑)
    # ============================================================
    @staticmethod
    def _process_inline(doc_id: int, chunk_size: Optional[int], chunk_overlap: Optional[int]):
        """用同步引擎另开会话处理文档。必须在独立线程里调用 (它是同步的)。"""
        from app.models.database import SessionLocal

        with SessionLocal() as sync_db:
            return ingestion.process_document(sync_db, doc_id, chunk_size=chunk_size, chunk_overlap=chunk_overlap)

    async def _run_inline(self, doc_id: int, chunk_size: Optional[int] = None, chunk_overlap: Optional[int] = None):
        # 请求自己的会话不能有未提交的写: SQLite 下会锁住库, 让线程里的写入等锁
        await self.db.commit()
        return await asyncio.to_thread(self._process_inline, doc_id, chunk_size, chunk_overlap)

    # ============================================================
    #  文件上传
    # ============================================================
    async def submit_upload(
        self,
        kb_id: int,
        user_id: int,
        filename: str,
        file_content: bytes,
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
        is_admin: bool = False,
    ) -> Optional[Tuple[Document, str]]:
        """上传并处理一个文件

        Returns:
            (document, mode): mode 是 "processed" / "skipped" / "failed" (当场处理) 或 "queued" (交给 Celery);
            没有权限时返回 None

        Raises:
            UnsupportedDocumentError: 文件类型不在支持列表里
        """
        kb = await self._check_kb_owner(kb_id, user_id, is_admin=is_admin)
        if kb is None:
            return None

        reason = self.processor.unsupported_reason(filename)
        if reason:
            raise UnsupportedDocumentError(reason)

        # 存盘 + 建记录
        file_path = await asyncio.to_thread(ingestion.save_upload, kb_id, filename, file_content)
        file_type = self.processor.detect_file_type(file_path)
        doc = Document(
            knowledge_base_id=kb_id,
            filename=Path(filename or "unnamed.txt").name,
            file_path=file_path,
            file_type=file_type,
            file_size=len(file_content),
            status=ingestion.STATUS_PROCESSING,
            total_chunks=0,
        )
        self.db.add(doc)
        await self.db.commit()
        await self.db.refresh(doc)

        use_size = chunk_size or kb.chunk_size or 500
        use_overlap = chunk_overlap if chunk_overlap is not None else (kb.chunk_overlap or 0)

        # 大文件交给 Celery —— 前提是 broker 能连上、而且确实有 worker 在跑;
        # 否则任务排了队也没人处理, 还不如当场处理
        if len(file_content) > settings.UPLOAD_INLINE_MAX_BYTES:
            from app.tasks.document_tasks import process_document

            if await asyncio.to_thread(workers_alive) and dispatch(
                process_document, doc.id, chunk_size=use_size, chunk_overlap=use_overlap
            ):
                logger.info("document %d queued for async processing (%d bytes)", doc.id, len(file_content))
                return doc, ingestion.STATUS_QUEUED_MODE

        # 当场处理 (线程里)
        result = await self._run_inline(doc.id, use_size, use_overlap)
        await self.db.refresh(doc)
        if result is None:
            return doc, ingestion.STATUS_PROCESSING
        return doc, result.status

    async def process_upload(
        self,
        kb_id: int,
        user_id: int,
        filename: str,
        file_content: bytes,
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
        is_admin: bool = False,
    ) -> Optional[Document]:
        """上传并当场处理 (不经过 Celery)。返回的 document.status 是处理结果。"""
        submitted = await self.submit_upload(
            kb_id,
            user_id,
            filename,
            file_content,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            is_admin=is_admin,
        )
        return submitted[0] if submitted is not None else None

    async def prepare_upload(
        self,
        kb_id: int,
        user_id: int,
        filename: str,
        file_content: bytes,
        is_admin: bool = False,
    ) -> Optional[Tuple[Document, str]]:
        """只存文件、建一条 processing 记录, 不处理 (兼容旧接口; 新代码用 submit_upload)"""
        kb = await self._check_kb_owner(kb_id, user_id, is_admin=is_admin)
        if kb is None:
            return None
        reason = self.processor.unsupported_reason(filename)
        if reason:
            raise UnsupportedDocumentError(reason)
        file_path = await asyncio.to_thread(ingestion.save_upload, kb_id, filename, file_content)
        doc = Document(
            knowledge_base_id=kb_id,
            filename=Path(filename or "unnamed.txt").name,
            file_path=file_path,
            file_type=self.processor.detect_file_type(file_path),
            file_size=len(file_content),
            status=ingestion.STATUS_PROCESSING,
            total_chunks=0,
        )
        self.db.add(doc)
        await self.db.commit()
        await self.db.refresh(doc)
        return doc, file_path

    async def ingest_text(
        self,
        kb_id: int,
        filename: str,
        text: str,
        description: Optional[str] = None,
    ) -> Optional[Document]:
        """把一段文本作为文档入库 (webhook 同步进来的订单、商品等)。目标知识库不存在时返回 None。"""
        kb = await self.db.get(KnowledgeBase, kb_id)
        if kb is None:
            return None
        if not text or len(text.strip()) < 10:
            return None

        doc = Document(
            knowledge_base_id=kb_id,
            filename=Path(filename or "unnamed.txt").name,
            file_path=None,
            file_type="txt",
            description=description,
            content_text=text[:500000],
            status=ingestion.STATUS_PROCESSING,
            total_chunks=0,
        )
        self.db.add(doc)
        await self.db.commit()
        await self.db.refresh(doc)

        await self._run_inline(doc.id, kb.chunk_size or 500, kb.chunk_overlap or 0)
        await self.db.refresh(doc)
        return doc

    # ============================================================
    #  查询
    # ============================================================
    async def list_documents(
        self,
        kb_id: int,
        user_id: Optional[int],
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Document], int]:
        """获取知识库的文档列表"""
        kb = await kb_readable(self.db, kb_id, user_id)
        if kb is None:
            return [], 0

        total_result = await self.db.execute(
            select(func.count()).select_from(Document).where(Document.knowledge_base_id == kb_id)
        )
        total = total_result.scalar()

        docs_result = await self.db.execute(
            select(Document)
            .where(Document.knowledge_base_id == kb_id)
            .order_by(Document.created_at.desc(), Document.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(docs_result.scalars().all()), int(total or 0)

    async def get_document(self, doc_id: int, user_id: Optional[int]) -> Optional[Document]:
        """获取单个文档"""
        doc = await self.db.get(Document, doc_id)
        if doc is None:
            return None
        kb = await kb_readable(self.db, doc.knowledge_base_id, user_id)
        return doc if kb else None

    async def get_document_chunks(
        self,
        doc_id: int,
        user_id: Optional[int],
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Chunk], int]:
        """获取文档的分块列表"""
        doc = await self.get_document(doc_id, user_id)
        if doc is None:
            return [], 0

        total_result = await self.db.execute(select(func.count()).select_from(Chunk).where(Chunk.document_id == doc_id))
        total = total_result.scalar()

        chunks_result = await self.db.execute(
            select(Chunk)
            .where(Chunk.document_id == doc_id)
            .order_by(Chunk.chunk_index.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(chunks_result.scalars().all()), int(total or 0)

    # ============================================================
    #  删除
    # ============================================================
    async def delete_document(self, doc_id: int, user_id: int, is_admin: bool = False) -> bool:
        """删除文档及其全部分块 (仅知识库所有者或管理员)"""
        doc = await self._check_document_owner(doc_id, user_id, is_admin=is_admin)
        if doc is None:
            return False

        kb_id = doc.knowledge_base_id
        ingestion.remove_upload_file(doc.file_path)

        # 直接按条件批量删除 (不经过「先查出来再逐个 delete」: 那种写法在 autoflush=False 时,
        # 紧接着的查询仍会看到这些行, 以前重建向量索引时就把刚删掉的 chunk 又写了回去)
        await self.db.execute(delete(Chunk).where(Chunk.document_id == doc_id))
        await self.db.delete(doc)
        await self.db.flush()

        await self._refresh_kb_counters(kb_id)
        await self.db.commit()
        _forget_cached_index(kb_id)
        return True

    async def delete_all_for_kb(self, kb_id: int, user_id: int, is_admin: bool = False) -> int:
        """删除知识库下的所有文档 (不含知识库本身)"""
        kb = await self._check_kb_owner(kb_id, user_id, is_admin=is_admin)
        if kb is None:
            return 0

        docs = (
            await self.db.execute(select(Document.id, Document.file_path).where(Document.knowledge_base_id == kb_id))
        ).all()
        if not docs:
            return 0

        await self.db.execute(delete(Chunk).where(Chunk.knowledge_base_id == kb_id))
        await self.db.execute(delete(Document).where(Document.knowledge_base_id == kb_id))
        await self._refresh_kb_counters(kb_id)
        await self.db.commit()

        for _doc_id, file_path in docs:
            ingestion.remove_upload_file(file_path)
        _forget_cached_index(kb_id)
        return len(docs)

    async def _refresh_kb_counters(self, kb_id: Optional[int]) -> None:
        if kb_id is None:
            return
        kb = await self.db.get(KnowledgeBase, kb_id)
        if kb is None:
            return
        kb.total_documents = (
            await self.db.execute(select(func.count(Document.id)).where(Document.knowledge_base_id == kb_id))
        ).scalar()
        kb.total_chunks = (
            await self.db.execute(select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb_id))
        ).scalar()

    # ============================================================
    #  向量搜索
    # ============================================================
    async def search_in_kb(
        self,
        kb_id: int,
        user_id: Optional[int],
        query_text: str,
        top_k: int = 5,
        min_score: Optional[float] = 0.0,
    ) -> List[Dict[str, Any]]:
        """在知识库中检索。默认不过滤相关性 (min_score=0), 传 None 用配置里的默认下限。"""
        hits = await RetrievalService(self.db, self.embedding).search(
            kb_id, query_text, user_id=user_id, top_k=top_k, min_score=min_score
        )
        return [
            {
                "chunk_id": hit.chunk_id,
                "document_id": hit.document_id,
                "knowledge_base_id": hit.knowledge_base_id,
                "content": hit.content,
                "score": hit.final_score,
                "vector_score": hit.vector_score,
                "document_filename": hit.document_filename,
            }
            for hit in hits
        ]

    async def _rebuild_vector_index(self, kb_id: int) -> bool:
        """按当前 embedding 模型重建知识库的向量 (兼容旧名字)"""
        return await RetrievalService(self.db, self.embedding).rebuild_index(kb_id, user_id=0, is_admin=True)


__all__ = ["DocumentService", "UnsupportedDocumentError"]
