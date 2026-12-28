"""文档处理 Celery 任务 — 大文件异步入库

设计:
1. API 接收上传: 存盘, 建一条 Document (status="processing")
2. 大文件投递 process_document 任务 (小文件在请求里直接处理)
3. Worker 执行 app.services.ingestion.process_document —— 和接口里当场处理是同一份逻辑:
   提取文本 → 分块 → 向量化 → 写入 chunks (连同向量) → 更新 Document 状态
4. 处理完成: Document.status = "processed" / "skipped"
   处理失败: Document.status = "failed", 原因写在 Document.error_message

幂等: 任务用的是 acks_late (worker 中途挂掉, 任务会被重新投递), 所以 process_document
重复执行必须是安全的 —— 它会先删掉这篇文档旧的 chunk 再写入新的。

任务使用同步 DB Session (Celery 是同步进程, 不碰事件循环)。
"""

from __future__ import annotations

from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.logging import logger


@celery_app.task(
    bind=True,
    name="app.tasks.document_tasks.process_document",
    queue="document",
    max_retries=2,
    default_retry_delay=30,
    acks_late=True,
)
def process_document(
    self,
    doc_id: int,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
) -> dict:
    """异步处理一篇文档: 提取文本 → 分块 → 向量化 → 写入 chunks

    Args:
        doc_id: Document 记录 ID
        chunk_size: 分块大小; 不传用知识库的配置
        chunk_overlap: 分块重叠; 不传用知识库的配置

    Returns:
        dict: {"success": bool, "doc_id": int, "status": str, "total_chunks": int, "error": str | None}
    """
    from app.models.database import SessionLocal
    from app.models.entities.document import Document
    from app.services.ingestion import process_document as run_ingestion

    with SessionLocal() as db:
        doc = db.get(Document, doc_id)
        if doc is None:
            logger.error("CELERY_PROCESS_DOC doc_id=%d not found", doc_id)
            return {
                "success": False,
                "doc_id": doc_id,
                "status": "missing",
                "total_chunks": 0,
                "error": "Document not found",
            }

        # 任务被重复投递时 (acks_late / 对账重排), 已经处理完的文档不用再做一遍
        if doc.status in ("processed", "skipped"):
            return {
                "success": True,
                "doc_id": doc_id,
                "status": doc.status,
                "total_chunks": doc.total_chunks,
                "error": None,
            }

        logger.info("CELERY_PROCESS_DOC doc_id=%d kb_id=%d file=%s", doc_id, doc.knowledge_base_id, doc.filename)
        result = run_ingestion(db, doc_id, chunk_size=chunk_size, chunk_overlap=chunk_overlap)

    if result.ok:
        logger.info("CELERY_DOC_PROCESSED doc_id=%d status=%s chunks=%d", doc_id, result.status, result.total_chunks)
        return {
            "success": True,
            "doc_id": doc_id,
            "status": result.status,
            "total_chunks": result.total_chunks,
            "error": None,
        }

    logger.warning("CELERY_DOC_ERROR doc_id=%d error=%s", doc_id, result.error)
    if result.retryable and self.request.retries < self.max_retries:
        # 瞬时故障 (数据库、远程 embedding API 等): 退避后重试
        raise self.retry(countdown=30 * (2**self.request.retries))
    return {"success": False, "doc_id": doc_id, "status": result.status, "total_chunks": 0, "error": result.error}


@celery_app.task(
    bind=True,
    name="app.tasks.document_tasks.requeue_stuck_documents",
    queue="document",
)
def requeue_stuck_documents(self) -> dict:
    """对账: 处理中断、一直停在 processing 的文档重新处理一遍 (由 Celery Beat 定时触发)

    worker 在处理途中崩溃、或者 broker 丢消息, 都会留下这种文档。
    """
    from app.models.database import SessionLocal
    from app.services.ingestion import find_stuck_documents
    from app.services.ingestion import process_document as run_ingestion

    with SessionLocal() as db:
        stuck = find_stuck_documents(db)
        stuck_ids = [doc.id for doc in stuck]

    for doc_id in stuck_ids:
        # 这个任务本身就在 worker 里跑: 直接着处理, 不再绕一圈 broker
        with SessionLocal() as db:
            result = run_ingestion(db, doc_id)
        logger.info("stuck document %d reprocessed: status=%s", doc_id, result.status)

    logger.info("requeued %d stuck document(s) (threshold %ss)", len(stuck_ids), settings.DOCUMENT_STUCK_SECONDS)
    return {"success": True, "count": len(stuck_ids), "doc_ids": stuck_ids}


__all__ = ["process_document", "requeue_stuck_documents"]
