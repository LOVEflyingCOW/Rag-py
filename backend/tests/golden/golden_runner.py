"""Golden Set 的建库与测量 —— snapshot 里的每个数字都来自这里

建库: 走应用真实的入库链路，不绕过任何一步
      KnowledgeBaseService.create → DocumentService.ingest_text
      → (线程里) ingestion.process_document: 分块 + hash 向量 → 写进 chunks.embedding
测量: 每条查询跑两遍 ——
      RetrievalService.search   混合检索 (向量 + BM25, RRF 融合), 相关性下限走应用默认值 (min_score=None)
      RAGPipeline.answer         检索 → 组装上下文 → Mock LLM
      整理成只含「文件名 / 查询文本 / round 过的分数」的记录: 没有时间戳，没有自增 id，
      跨运行、跨机器稳定。

为什么分数要 round:
  向量相似度是 float32 矩阵乘的结果，不同 CPU 上 BLAS 的求和顺序不同，末几位会抖 → 只保留 4 位小数;
  BM25 / 关键词覆盖率 / RRF 融合分是 float64 的纯 Python 算术 → 保留 6 位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities.document import Document
from app.models.entities.document import DocumentChunk as Chunk
from app.models.schemas.kb_schemas import KnowledgeBaseCreate
from app.processors.embedding.embedding_service import EmbeddingService
from app.processors.llm.llm_service import BaseLLMProvider
from app.services import ingestion
from app.services.chat_service import RAGPipeline
from app.services.document_service import DocumentService
from app.services.kb_service import KnowledgeBaseService
from app.services.retrieval_service import RetrievalService, RetrievedHit
from tests.golden.golden_dataset import GOLDEN_CONFIG, GOLDEN_DOCUMENTS, GOLDEN_QUERIES, expected_filenames


VECTOR_SCORE_DECIMALS = 4
SCORE_DECIMALS = 6


# ============================================================
#  数据结构
# ============================================================
@dataclass
class GoldenKb:
    """建好的 golden 知识库"""

    kb_id: int
    user_id: int
    chunk_size: int
    chunk_overlap: int
    # filename -> 入库后的文档行 (已 refresh)
    documents: Dict[str, Document] = field(default_factory=dict)


@dataclass
class CaseMeasurement:
    """一条查询的测量结果: record 进 snapshot, 其余字段给断言用"""

    case: Dict[str, Any]
    record: Dict[str, Any]
    hits: List[RetrievedHit]
    success: bool
    error: Optional[str]
    refused: bool
    model: str
    answer_text: str

    @property
    def filenames(self) -> List[str]:
        """检索结果的文件名, 按名次"""
        return [hit.document_filename for hit in self.hits]

    def raw_signature(self) -> Tuple[Any, ...]:
        """全精度的结果 (不 round, 不含 chunk id): 同一台机器上两次运行必须逐位相等"""
        return (
            self.success,
            self.error,
            self.refused,
            self.model,
            self.answer_text,
            tuple(
                (h.document_filename, h.vector_score, h.bm25_score, h.keyword_score, h.final_score, h.rank)
                for h in self.hits
            ),
        )


# ============================================================
#  建库
# ============================================================
async def build_golden_kb(db: AsyncSession, user_id: int, *, name: str = "golden-set") -> GoldenKb:
    """建一个 golden 知识库并把语料全部入库 (真实入库链路, 向量写进 chunks.embedding)

    任何一篇文档没有处理成功都直接抛错: 后面的测量没有意义, 错误信息里带上文档和原因。
    """
    chunk_size: int = GOLDEN_CONFIG["chunk_size"]
    chunk_overlap: int = GOLDEN_CONFIG["chunk_overlap"]
    kb = await KnowledgeBaseService(db).create(
        KnowledgeBaseCreate(
            name=name,
            description="Golden Set RAG snapshot 回归语料",
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        ),
        user_id,
    )
    golden = GoldenKb(kb_id=kb.id, user_id=user_id, chunk_size=chunk_size, chunk_overlap=chunk_overlap)

    service = DocumentService(db)
    for spec in GOLDEN_DOCUMENTS:
        doc = await service.ingest_text(kb.id, spec["filename"], spec["content"])
        if doc is None:
            raise RuntimeError("golden 文档入库失败: %s (DocumentService.ingest_text 返回 None)" % spec["filename"])
        await db.refresh(doc)
        if doc.status != ingestion.STATUS_PROCESSED:
            raise RuntimeError(
                "golden 文档入库失败: %s status=%s error=%s" % (doc.filename, doc.status, doc.error_message)
            )
        golden.documents[doc.filename] = doc
    return golden


async def fetch_chunks(db: AsyncSession, kb_id: int) -> List[Tuple[Document, Chunk]]:
    """知识库里的全部 (文档, chunk), 按 chunk id 排序"""
    rows = await db.execute(
        select(Document, Chunk)
        .join(Chunk, Chunk.document_id == Document.id)
        .where(Chunk.knowledge_base_id == kb_id)
        .order_by(Chunk.id)
    )
    return [(row[0], row[1]) for row in rows.all()]


# ============================================================
#  测量
# ============================================================
def _search_kwargs() -> Dict[str, Any]:
    """top_k 显式传入; min_score=None = 应用自己的默认相关性下限 (settings.RAG_MIN_SCORE)

    相关性下限和关键词覆盖率下限 (RAG_KEYWORD_MIN_COVERAGE) 故意不钉死:
    snapshot 守的是用户实际拿到的检索结果, 实际生效的值记在 snapshot 的 meta.retrieval 里。
    """
    return {"top_k": GOLDEN_CONFIG["rag_top_k"], "min_score": None}


def hit_record(hit: RetrievedHit) -> Dict[str, Any]:
    """一条命中 → 可进 snapshot 的记录 (只有文件名和 round 过的分数, 没有 chunk id / 文档 id)"""
    return {
        "rank": hit.rank,
        "filename": hit.document_filename,
        "vector_score": round(hit.vector_score, VECTOR_SCORE_DECIMALS),
        "bm25_score": round(hit.bm25_score, SCORE_DECIMALS),
        "keyword_score": round(hit.keyword_score, SCORE_DECIMALS),
        "final_score": round(hit.final_score, SCORE_DECIMALS),
    }


async def measure_case(
    db: AsyncSession,
    kb: GoldenKb,
    case: Dict[str, Any],
    *,
    embedding: EmbeddingService,
    llm: BaseLLMProvider,
) -> CaseMeasurement:
    """跑一条查询: RetrievalService.search 一次, RAGPipeline.answer 一次

    两个调用各自 new 自己的服务对象, 和生产请求一样 (不共享检索器, 不预热缓存)。
    """
    query: str = case["query"]
    hits = await RetrievalService(db, embedding).search(kb.kb_id, query, user_id=kb.user_id, **_search_kwargs())
    result = await RAGPipeline(db, embedding=embedding, llm=llm).answer(
        kb.kb_id, query, user_id=kb.user_id, **_search_kwargs()
    )

    expected = expected_filenames(case)
    filenames = [hit.document_filename for hit in hits]
    hit_expected = [name for name in expected if name in filenames]
    record = {
        "description": case["description"],
        "expected": expected,
        "expected_hit": hit_expected,
        "expected_missed": [name for name in expected if name not in filenames],
        "first_expected_rank": min((filenames.index(name) + 1 for name in hit_expected), default=None),
        "hits": [hit_record(hit) for hit in hits],
        "answer": {
            "refused": result.refused,
            "model": result.model,
            "filenames": [chunk.document_filename for chunk in result.retrieved_chunks],
            "text": result.llm_answer,
        },
    }
    return CaseMeasurement(
        case=case,
        record=record,
        hits=hits,
        success=result.success,
        error=result.error,
        refused=result.refused,
        model=result.model,
        answer_text=result.llm_answer,
    )


async def measure_all(
    db: AsyncSession,
    kb: GoldenKb,
    *,
    embedding: EmbeddingService,
    llm: BaseLLMProvider,
) -> List[CaseMeasurement]:
    """按 golden_dataset.yaml 里的顺序跑完全部查询"""
    return [await measure_case(db, kb, case, embedding=embedding, llm=llm) for case in GOLDEN_QUERIES]


def snapshot_queries(measurements: List[CaseMeasurement]) -> Dict[str, Dict[str, Any]]:
    """测量结果 → snapshot 的 queries 段 (key 是查询文本)"""
    return {measurement.case["query"]: measurement.record for measurement in measurements}
