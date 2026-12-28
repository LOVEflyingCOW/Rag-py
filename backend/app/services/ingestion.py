"""文档入库: 提取文本 → 分块 → 向量化 → 写入 chunks (连同向量)

这里是同步实现, 在线程或 Celery worker 里跑; 接口层通过 asyncio.to_thread 调用,
所以大文件的处理不会卡住事件循环。接口层和 Celery 用的是同一份逻辑。

幂等: 同一篇文档重复处理时, 先删掉它旧的 chunk 再写入新的, 结果不会越跑越多
(chunks 上还有 (document_id, chunk_index) 唯一约束兜底)。
"""

from __future__ import annotations

import json
import os
import shutil

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import List, Optional, Sequence

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.config import settings
from app.core.logging import logger
from app.models.entities.document import Document
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors import DocumentProcessor, EmbeddingService, get_embedding_service
from app.processors.document.document_processor import DocumentExtractionError
from app.processors.embedding.embedding_service import (
    EmbeddingUnavailable,
    is_legacy_embedding_label,
)
from app.services.vector_index import VectorDimensionMismatch, embedding_stale, invalidate_kb


STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_PROCESSED = "processed"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
# submit_upload 的返回值之一 (不是文档状态): 已经交给 Celery
STATUS_QUEUED_MODE = "queued"

# 正文短于这个长度的文档不值得索引 (比如空文件、只有一个标题)
_MIN_TEXT_LENGTH = 10
_MAX_STORED_TEXT = 500000
_MAX_ERROR_LENGTH = 2000


@dataclass
class IngestResult:
    """一次文档处理的结果"""

    status: str
    total_chunks: int = 0
    error: Optional[str] = None
    # 失败是否值得重试: 文件本身解析不了 (缺解析库、扫描件、维度不匹配) 重试多少次都一样
    retryable: bool = True

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_PROCESSED, STATUS_SKIPPED)


# ============================================================
#  计数与文件
# ============================================================


def recompute_kb_counters(db: Session, kb_id: int) -> None:
    """知识库上的文档数 / 分块数按实际数据重算 (以前是加减维护的, 出过错就对不上了)"""
    kb = db.get(KnowledgeBase, kb_id)
    if kb is None:
        return
    # 会话是 autoflush=False 的: 刚写入 / 删除的 chunk 还在会话里没发到数据库, 不先 flush 的话
    # COUNT 查的是上一次提交的状态, 知识库上的分块数会永远慢一个文档
    db.flush()
    kb.total_documents = db.execute(select(func.count(Document.id)).where(Document.knowledge_base_id == kb_id)).scalar()
    kb.total_chunks = db.execute(select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb_id)).scalar()


def kb_upload_dir(kb_id: int) -> str:
    return os.path.join(settings.UPLOAD_DIR, "kb_%d" % kb_id)


def save_upload(kb_id: int, filename: str, content: bytes) -> str:
    """把上传的文件存到磁盘, 返回路径。文件名带一个随机前缀, 不可能出现路径穿越。"""
    target_dir = kb_upload_dir(kb_id)
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    safe_name = "%s_%s" % (os.urandom(4).hex(), Path(filename or "unnamed.txt").name)
    file_path = os.path.join(target_dir, safe_name)
    with open(file_path, "wb") as fh:
        fh.write(content)
    return file_path


def remove_upload_file(file_path: Optional[str]) -> None:
    if file_path and os.path.isfile(file_path):
        try:
            os.remove(file_path)
        except OSError as exc:
            logger.warning("could not remove upload file %s: %s", file_path, exc)


def remove_kb_files(kb_id: int) -> None:
    """删除知识库的上传目录 (删知识库时调用)"""
    shutil.rmtree(kb_upload_dir(kb_id), ignore_errors=True)


# ============================================================
#  核心: 处理一篇文档
# ============================================================


def _load_text(doc: Document, processor: DocumentProcessor) -> str:
    if doc.file_path:
        return processor.extract_text(doc.file_path)
    if doc.content_text:
        # 没有原始文件的文档 (webhook 同步进来的文本): 文本第一次入库时已经存下
        return doc.content_text
    raise DocumentExtractionError("原始文件不存在，无法重新处理")


def _replace_chunks(
    db: Session, doc_id: int, kb_id: int, chunks: Sequence[dict], vectors: Sequence[List[float]]
) -> None:
    """用新的 chunk 替换这篇文档原有的全部 chunk"""
    db.execute(delete(Chunk).where(Chunk.document_id == doc_id))
    for position, (chunk, vector) in enumerate(zip(chunks, vectors)):
        db.add(
            Chunk(
                document_id=doc_id,
                knowledge_base_id=kb_id,
                content=chunk["content"],
                chunk_index=chunk["index"],
                vector_index=position,
                # 分块器给的附加信息 (策略; Markdown 分块时还有所属标题), JSON 文本
                metadata_=json.dumps(chunk["metadata"], ensure_ascii=False) if chunk.get("metadata") else None,
                embedding=list(vector),
            )
        )


def _mark_failed(db: Session, doc_id: int, error: str, retryable: bool = True) -> IngestResult:
    """处理失败: 回滚这次写入, 把文档标成 failed 并记下原因

    参数是文档 id 而不是 Document 对象: flush 失败之后会话里的对象是过期状态, 在回滚之前碰它的任何属性
    (哪怕只是日志里取一个 doc.id) 都会抛 PendingRollbackError, 真正的失败原因就被盖掉了。
    """
    db.rollback()
    doc = db.get(Document, doc_id)
    if doc is not None:
        doc.status = STATUS_FAILED
        doc.error_message = error[:_MAX_ERROR_LENGTH]
        if doc.knowledge_base_id is not None:
            recompute_kb_counters(db, doc.knowledge_base_id)
        db.commit()
    _record_metric(STATUS_FAILED)
    return IngestResult(STATUS_FAILED, 0, error, retryable=retryable)


def _forget_cached_index(kb_id: int) -> None:
    """这个知识库的 chunk 变了: 进程内的向量 / 关键词缓存作废"""
    invalidate_kb(kb_id)
    from app.services.retrieval_service import _keyword_cache

    _keyword_cache.pop(kb_id, None)


def _record_metric(status: str) -> None:
    from app.core.metrics import record_document_processed

    record_document_processed(status)


def split_text(
    text: str, *, strategy: Optional[str] = None, chunk_size: int = 500, chunk_overlap: int = 0
) -> List[dict]:
    """按配置的策略分块。返回 [{"index": 0, "content": "...", "char_count": N}, ...]

    strategy 默认 paragraph —— 项目一直以来的分块方式; 其它策略走 ChunkerFactory。
    """
    strategy = (strategy or "paragraph").strip().lower()
    if strategy == "paragraph":
        return DocumentProcessor(chunk_size=chunk_size, chunk_overlap=chunk_overlap).split_chunks(text)

    from app.processors.document.chunker_factory import ChunkerFactory

    try:
        chunker = ChunkerFactory.create(strategy, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    except ValueError:
        raise UnsupportedChunkingStrategy("未知的分块策略 '%s'" % strategy) from None
    pieces = chunker.split(text)
    return [
        {"index": i, "content": piece.content, "char_count": len(piece.content), "metadata": dict(piece.metadata or {})}
        for i, piece in enumerate(pieces)
    ]


class UnsupportedChunkingStrategy(ValueError):
    """配置了不存在的分块策略"""


def align_kb_embedding(db: Session, kb: KnowledgeBase, embedding_service: EmbeddingService) -> bool:
    """(同步版, 入库路径用) 规则和 VectorIndex.align_embedding 完全一样

    知识库里已有的向量是别的 embedding 算的时, 把它们清空 —— 两套向量的相似度不可比,
    新写入的向量不能和它们混在一个知识库里。返回是否清过。
    """
    current = embedding_service.signature
    recorded = (kb.embedding_model or "").strip()
    vector_count = (
        db.execute(
            select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb.id, Chunk.embedding.is_not(None))
        ).scalar()
        or 0
    )
    stored_dim = None
    if vector_count and is_legacy_embedding_label(recorded):
        stored = (
            db.execute(
                select(Chunk.embedding).where(Chunk.knowledge_base_id == kb.id, Chunk.embedding.is_not(None)).limit(1)
            )
        ).scalar()
        stored_dim = len(stored) if stored else None
    stale, _dimension_changed = embedding_stale(
        recorded, vector_count, stored_dim, current, embedding_service.provider_name, embedding_service.dim
    )
    if stale:
        cleared_result = db.execute(
            update(Chunk).where(Chunk.knowledge_base_id == kb.id, Chunk.embedding.is_not(None)).values(embedding=None)
        )
        cleared = int(getattr(cleared_result, "rowcount", 0) or 0)
        logger.warning(
            "kb %d: embedding 换了 (%s -> %s), 清掉 %d 条旧向量, 按当前 embedding 重新计算",
            kb.id,
            recorded or "未记录",
            current,
            cleared,
        )
    if recorded != current and (is_legacy_embedding_label(recorded) or stale or vector_count == 0):
        kb.embedding_model = current  # type: ignore[assignment]  # SQLAlchemy 列标注成 Column[str]
        db.flush()
    return stale


def process_document(
    db: Session,
    doc_id: int,
    *,
    chunk_size: Optional[int] = None,
    chunk_overlap: Optional[int] = None,
    embedding: Optional[EmbeddingService] = None,
) -> IngestResult:
    """处理 (或重新处理) 一篇文档。任何失败都落在文档的 status=failed + error_message 上, 不向外抛。"""
    doc = db.get(Document, doc_id)
    if doc is None:
        return IngestResult(STATUS_FAILED, 0, "document %d not found" % doc_id)
    kb = db.get(KnowledgeBase, doc.knowledge_base_id) if doc.knowledge_base_id is not None else None
    if kb is None:
        return _mark_failed(db, doc_id, "knowledge base not found")

    try:
        size = chunk_size if chunk_size else (kb.chunk_size or 500)
        overlap = chunk_overlap if chunk_overlap is not None else (kb.chunk_overlap or 0)
        embedding_service = embedding or get_embedding_service()
        align_kb_embedding(db, kb, embedding_service)
        processor = DocumentProcessor(chunk_size=size, chunk_overlap=overlap)

        text = _load_text(doc, processor)
        if len(text.strip()) < _MIN_TEXT_LENGTH:
            _replace_chunks(db, doc.id, kb.id, [], [])
            doc.content_text = text[:_MAX_STORED_TEXT]
            doc.status, doc.total_chunks, doc.error_message = STATUS_SKIPPED, 0, None
            recompute_kb_counters(db, kb.id)
            db.commit()
            _forget_cached_index(kb.id)
            _record_metric(STATUS_SKIPPED)
            return IngestResult(STATUS_SKIPPED, 0)

        doc.content_text = text[:_MAX_STORED_TEXT]
        chunks = split_text(text, strategy=settings.CHUNKING_STRATEGY, chunk_size=size, chunk_overlap=overlap)
        vectors = embedding_service.encode([chunk["content"] for chunk in chunks]) if chunks else []

        _replace_chunks(db, doc.id, kb.id, chunks, vectors)
        doc.status, doc.total_chunks, doc.error_message = STATUS_PROCESSED, len(chunks), None
        recompute_kb_counters(db, kb.id)
        db.commit()
        _forget_cached_index(kb.id)
        _record_metric(STATUS_PROCESSED)
        logger.info("document %d processed: %d chunks (kb %d)", doc.id, len(chunks), kb.id)
        return IngestResult(STATUS_PROCESSED, len(chunks))

    except (DocumentExtractionError, VectorDimensionMismatch, EmbeddingUnavailable) as exc:
        # 预期之内的失败: 文件解析不了 / 维度不匹配 / embedding 不可用, 原因直接给用户看
        logger.warning("document %d failed: %s", doc.id, exc)
        return _mark_failed(db, doc_id, str(exc), retryable=isinstance(exc, EmbeddingUnavailable))
    except Exception as exc:
        logger.exception("document %d failed unexpectedly", doc_id)
        return _mark_failed(db, doc_id, "%s: %s" % (type(exc).__name__, str(exc)[:500]))


def create_pending_document(
    db: Session,
    kb_id: int,
    filename: str,
    *,
    file_path: Optional[str] = None,
    file_type: str = "txt",
    file_size: int = 0,
    description: Optional[str] = None,
    content_text: Optional[str] = None,
) -> Document:
    """建一条 status=processing 的文档记录 (还没有 chunk)"""
    doc = Document(
        knowledge_base_id=kb_id,
        filename=Path(filename or "unnamed.txt").name,
        file_path=file_path,
        file_type=file_type,
        file_size=file_size,
        description=description,
        content_text=content_text[:_MAX_STORED_TEXT] if content_text else None,
        status=STATUS_PROCESSING,
        total_chunks=0,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def find_stuck_documents(db: Session, older_than_seconds: Optional[int] = None) -> List[Document]:
    """处理中断的文档: 状态还是 processing, 但已经很久没有更新了"""
    threshold = utcnow() - timedelta(seconds=older_than_seconds or settings.DOCUMENT_STUCK_SECONDS)
    return list(
        db.execute(
            select(Document)
            .where(Document.status == STATUS_PROCESSING, Document.updated_at < threshold)
            .order_by(Document.id)
        )
        .scalars()
        .all()
    )


__all__ = [
    "IngestResult",
    "process_document",
    "create_pending_document",
    "recompute_kb_counters",
    "find_stuck_documents",
    "save_upload",
    "remove_upload_file",
    "remove_kb_files",
    "kb_upload_dir",
]
