"""知识库上的文档数 / 分块数在入库、删除、重新处理之后立刻就是对的

回归: 计数是用 COUNT 查询重算的, 而会话是 autoflush=False —— 新分块还没 flush 就去数,
数到的是上一次提交的状态, 知识库的 total_chunks 会永远慢一个文档。
"""

from __future__ import annotations

from app.models.entities.document import Document
from app.models.entities.knowledge_base import KnowledgeBase
from app.services.document_service import DocumentService
from app.services.ingestion import STATUS_PROCESSED, process_document


TEXTS = {
    "alpha.txt": "Alpha note: the weekly release train leaves on Tuesday and covers billing changes.",
    "beta.txt": "Beta note: on-call rotations switch every Friday at noon and last for one week.",
    "gamma.txt": "Gamma note: the data retention period for uploads is ninety days.",
}


async def _counters(db_session, kb) -> tuple[int, int]:
    await db_session.refresh(kb)
    return kb.total_documents, kb.total_chunks


class TestKnowledgeBaseCounters:
    async def test_counters_follow_each_ingested_document(self, db_session, test_kb):
        service = DocumentService(db_session)
        for index, (filename, text) in enumerate(TEXTS.items(), start=1):
            document = await service.ingest_text(test_kb.id, filename, text)
            assert document is not None and document.status == "processed"
            assert await _counters(db_session, test_kb) == (index, index)

    async def test_counters_follow_deletion(self, db_session, test_kb):
        service = DocumentService(db_session)
        documents = [await service.ingest_text(test_kb.id, name, text) for name, text in TEXTS.items()]
        assert await _counters(db_session, test_kb) == (3, 3)

        removed = await service.delete_document(documents[0].id, user_id=test_kb.user_id)
        assert removed is True
        assert await _counters(db_session, test_kb) == (2, 2)


class TestReprocessingIsIdempotent:
    async def test_reprocessing_a_document_does_not_duplicate_chunks(self, db_session, db_session_sync, test_kb):
        """同一个文档被处理两次 (任务重投、beat 的卡死重排): 分块先删后写, 计数不变"""
        document = await DocumentService(db_session).ingest_text(test_kb.id, "alpha.txt", TEXTS["alpha.txt"])
        assert document is not None

        for _ in range(2):
            result = process_document(db_session_sync, document.id, chunk_size=500, chunk_overlap=0)
            assert result.status == STATUS_PROCESSED, result.error
            db_session_sync.expire_all()
            kb = db_session_sync.get(KnowledgeBase, test_kb.id)
            chunks = db_session_sync.get(Document, document.id).total_chunks
            assert (kb.total_documents, kb.total_chunks, chunks) == (1, 1, 1)
