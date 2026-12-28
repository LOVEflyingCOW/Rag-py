"""知识库的 embedding 指纹: 换了 embedding 之后旧向量自动作废、重算

真实场景: 开发时用内置的字面哈希向量, 后来换成真实模型。所有知识库必须整体切过去 —— 新旧向量不能混在一个库里
(相似度不可比, 检索出来的是噪声)。做法是知识库上记着「这些向量是哪个 embedding 算的」(knowledge_bases.embedding_model),
入库 (ingestion.align_kb_embedding) 和检索 (VectorIndex.align_embedding) 两条路都先核对它, 对不上就清掉旧向量。

这里用两个离线、确定性的 provider 模拟「换模型」: 字面哈希 (384 维, 指纹 hash/-/384) 和测试用的 MockEmbeddingProvider
(同样 384 维, 指纹 mock/-/384)。维度故意保持一致 —— PostgreSQL 的向量列是 vector(384), 换了维度根本写不进去,
那不是这组用例要验证的东西 (换维度走 python -m app.cli reindex --dim N, 下面另有 PostgreSQL 专属的用例)。
"""

from __future__ import annotations

import pytest

from sqlalchemy import select

from app.core.config import settings
from app.models.entities.document import Document
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.models.schemas import KnowledgeBaseCreate, KnowledgeBaseUpdate
from app.processors.embedding import embedding_service as embedding_module
from app.processors.embedding.embedding_service import EmbeddingService, HashEmbeddingProvider, MockEmbeddingProvider
from app.services import ingestion
from app.services.document_service import DocumentService
from app.services.kb_service import KnowledgeBaseService
from app.services.retrieval_service import RetrievalService, clear_keyword_cache
from app.services.vector_index import VectorDimensionMismatch, VectorIndex, clear_cache


REFUND_TEXT = "退款流程：用户在订单详情页点击申请退款，客服在一个工作日内审核，审核通过后原路退回。"
INVOICE_TEXT = "发票开具：下单时填写抬头和税号，电子发票在发货后二十四小时内发送到预留邮箱。"
PARKING_TEXT = "停车月卡每月三百元，在行政系统申请。"
SIGNATURE_HASH = "hash/-/384"
SIGNATURE_MOCK = "mock/-/384"


def use_embedding(monkeypatch, provider) -> EmbeddingService:
    """让 get_embedding_service() 返回指定的 provider (相当于换了一次 embedding)"""
    service = EmbeddingService(provider=provider, use_cache=False)
    monkeypatch.setattr(embedding_module, "_embedding_service", service)
    return service


@pytest.fixture(autouse=True)
def retrieval_defaults(monkeypatch):
    """开发机的 .env 可能改过这些; 检索结果只取决于这里钉住的值"""
    for name, value in {
        "RAG_MIN_SCORE_OVERRIDES": "",
        "RAG_KEYWORD_MIN_COVERAGE": 0.5,
        "RAG_RERANK_ENABLED": False,
    }.items():
        monkeypatch.setattr(embedding_module.settings, name, value)
    yield
    embedding_module.reset_embedding_service()
    clear_cache()
    clear_keyword_cache()


@pytest.fixture
def first_embedding(monkeypatch):
    return use_embedding(monkeypatch, HashEmbeddingProvider(dim=384))


@pytest.fixture
def switch_embedding(monkeypatch):
    """换成另一个 embedding (维度相同、算法不同)。返回新 service"""

    def _switch() -> EmbeddingService:
        # 换 embedding 等于换了一个进程: 进程内的向量 / 关键词索引缓存都要清
        clear_cache()
        clear_keyword_cache()
        return use_embedding(monkeypatch, MockEmbeddingProvider(dim=384))

    return _switch


@pytest.fixture
def refresh(db_session):
    """文档在线程里入库 (另一个会话): 知识库对象上的计数 / 指纹要从数据库重新读"""
    return db_session.refresh


@pytest.fixture
async def ingest(db_session):
    async def _ingest(kb: KnowledgeBase, text: str, filename: str) -> Document:
        document = await DocumentService(db_session).ingest_text(kb.id, filename, text)
        assert document is not None and document.status == "processed", document.error_message
        return document

    return _ingest


@pytest.fixture
async def vectors_of(db_session):
    """{文档 id: (chunk id, 向量)}; 向量是 None 表示被清掉了"""

    async def _vectors_of(*documents):
        rows = (
            await db_session.execute(
                select(Chunk.id, Chunk.document_id, Chunk.embedding).where(
                    Chunk.document_id.in_([document.id for document in documents])
                )
            )
        ).all()
        return {
            document_id: (chunk_id, list(vector) if vector is not None else None)
            for chunk_id, document_id, vector in rows
        }

    return _vectors_of


@pytest.fixture
async def kb_vectors(db_session):
    """{chunk id: 向量} —— 给定知识库的全部 chunk"""

    async def _kb_vectors(kb: KnowledgeBase) -> dict:
        rows = (
            await db_session.execute(select(Chunk.id, Chunk.embedding).where(Chunk.knowledge_base_id == kb.id))
        ).all()
        return {chunk_id: list(vector) if vector is not None else None for chunk_id, vector in rows}

    return _kb_vectors


@pytest.fixture
async def search(db_session, test_kb, test_user):
    async def _search(query: str = "退款 流程"):
        hits = await RetrievalService(db_session).search(test_kb.id, query, user_id=test_user.id)
        return [hit.document_filename for hit in hits]

    return _search


@pytest.fixture
async def missing_vectors(db_session, test_kb):
    async def _missing() -> int:
        return (await VectorIndex(db_session, embedding_module.get_embedding_service()).status(test_kb.id))[
            "missing_chunks"
        ]

    return _missing


# ============================================================
#  入库: 指纹写进知识库
# ============================================================
class TestIngesting:
    async def test_ingesting_records_the_signature_and_the_vectors(
        self, test_kb, first_embedding, ingest, vectors_of, missing_vectors, refresh
    ):
        document = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        await refresh(test_kb)

        assert test_kb.embedding_model == SIGNATURE_HASH == first_embedding.signature
        _chunk_id, vector = (await vectors_of(document))[document.id]
        assert vector is not None and len(vector) == 384
        assert await missing_vectors() == 0

    async def test_same_embedding_keeps_everything(self, test_kb, first_embedding, ingest, vectors_of, refresh):
        refund = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        invoice = await ingest(test_kb, INVOICE_TEXT, "invoice.txt")

        vectors = await vectors_of(refund, invoice)

        assert all(vector is not None for _chunk_id, vector in vectors.values()), "同一个 embedding: 已有的向量不动"
        await refresh(test_kb)
        assert test_kb.embedding_model == SIGNATURE_HASH

    async def test_ingesting_with_another_embedding_clears_the_old_vectors(
        self, test_kb, first_embedding, switch_embedding, ingest, vectors_of, search, refresh
    ):
        refund = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        invoice = await ingest(test_kb, INVOICE_TEXT, "invoice.txt")

        switched = switch_embedding()
        parking = await ingest(test_kb, PARKING_TEXT, "parking.txt")

        vectors = await vectors_of(refund, invoice, parking)
        assert vectors[refund.id][1] is None and vectors[invoice.id][1] is None, "旧 embedding 的向量作废"
        assert vectors[parking.id][1] == pytest.approx(switched.encode_single(PARKING_TEXT))
        await refresh(test_kb)
        assert test_kb.embedding_model == SIGNATURE_MOCK

        # 检索时把作废的两篇按新 embedding 补回来: 三篇都是新向量, 旧问题照样答得上
        assert await search() == ["refund.txt"]
        vectors = await vectors_of(refund, invoice, parking)
        assert vectors[refund.id][1] == pytest.approx(switched.encode_single(REFUND_TEXT))
        assert vectors[invoice.id][1] == pytest.approx(switched.encode_single(INVOICE_TEXT))


# ============================================================
#  检索: 对不上就重算
# ============================================================
class TestSearching:
    async def test_search_rebuilds_a_kb_embedded_with_another_model(
        self, test_kb, first_embedding, switch_embedding, ingest, vectors_of, search, missing_vectors, refresh
    ):
        document = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        switched = switch_embedding()

        assert await search() == ["refund.txt"]

        _chunk_id, vector = (await vectors_of(document))[document.id]
        assert vector == pytest.approx(switched.encode_single(REFUND_TEXT)), "旧向量被替换成新 embedding 算的"
        await refresh(test_kb)
        assert test_kb.embedding_model == SIGNATURE_MOCK
        assert await missing_vectors() == 0

    async def test_same_embedding_does_not_touch_the_vectors(
        self, test_kb, first_embedding, ingest, search, vectors_of
    ):
        document = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        before = (await vectors_of(document))[document.id][1]

        assert await search() == ["refund.txt"]

        assert (await vectors_of(document))[document.id][1] == before

    async def test_legacy_placeholder_label_means_hash_vectors(
        self, test_kb, first_embedding, ingest, search, db_session, missing_vectors, refresh
    ):
        """旧版本在知识库里存的是调用方随手填的 "default": 当时的向量只可能是字面哈希算的, 还是 hash 就不用重算"""
        await ingest(test_kb, REFUND_TEXT, "refund.txt")
        test_kb.embedding_model = "default"
        await db_session.commit()
        clear_cache()  # 模拟新进程: 检索必须靠库里的指纹, 不能靠内存里的状态

        assert await search() == ["refund.txt"]

        await refresh(test_kb)
        assert test_kb.embedding_model == SIGNATURE_HASH, "顺手把指纹补上"
        assert await missing_vectors() == 0

    async def test_legacy_vectors_are_rebuilt_when_leaving_the_hash_embedding(
        self, test_kb, first_embedding, switch_embedding, ingest, search, db_session, refresh, kb_vectors
    ):
        """占位名字 + 换成了别的 embedding: 旧向量一律过期"""
        await ingest(test_kb, REFUND_TEXT, "refund.txt")
        test_kb.embedding_model = "default"
        await db_session.commit()
        switched = switch_embedding()

        assert await search() == ["refund.txt"]

        await refresh(test_kb)
        assert test_kb.embedding_model == SIGNATURE_MOCK
        (vector,) = (await kb_vectors(test_kb)).values()
        assert vector == pytest.approx(switched.encode_single(REFUND_TEXT))

    @pytest.mark.skipif(
        not settings.is_sqlite, reason="PostgreSQL 的向量列维度固定, 换维度走 python -m app.cli reindex --dim N"
    )
    async def test_legacy_vectors_of_another_dimension_are_rebuilt(
        self, test_kb, first_embedding, ingest, search, db_session, refresh, kb_vectors, monkeypatch
    ):
        """同样是字面哈希, 维度变了 (EMBEDDING_DEFAULT_DIM 改过) 旧向量也不能留: 两套向量不可比"""
        await ingest(test_kb, REFUND_TEXT, "refund.txt")
        test_kb.embedding_model = "default"
        await db_session.commit()
        use_embedding(monkeypatch, HashEmbeddingProvider(dim=256))
        clear_cache()

        assert await search() == ["refund.txt"]

        await refresh(test_kb)
        assert test_kb.embedding_model == "hash/-/256"
        (vector,) = (await kb_vectors(test_kb)).values()
        assert len(vector) == 256


@pytest.mark.skipif(settings.is_sqlite, reason="只有 PostgreSQL 的向量列有固定维度")
class TestPostgresDimensionIsFixed:
    async def test_another_dimension_is_reported_on_the_document_and_by_search(
        self, test_kb, first_embedding, db_session, monkeypatch
    ):
        """PostgreSQL 上换了维度的模型: 入库被数据库拒绝 → 文档 failed 并写明原因; 补算旧 chunk 时给出改列的命令"""
        use_embedding(monkeypatch, HashEmbeddingProvider(dim=256))

        document = await DocumentService(db_session).ingest_text(test_kb.id, "refund.txt", REFUND_TEXT)

        assert document.status == "failed", document.status
        assert "dimension" in (document.error_message or ""), document.error_message

        # 老数据: 有 chunk 行、没有向量。检索时补算, 新模型算出来的是 256 维 → 被拦下, 提示先改列
        legacy = Document(knowledge_base_id=test_kb.id, filename="old.txt", status="processed", total_chunks=1)
        db_session.add(legacy)
        await db_session.flush()
        db_session.add(
            Chunk(
                document_id=legacy.id, knowledge_base_id=test_kb.id, content=REFUND_TEXT, chunk_index=0, embedding=None
            )
        )
        await db_session.commit()
        with pytest.raises(VectorDimensionMismatch, match="reindex --dim 256"):
            await RetrievalService(db_session).search(test_kb.id, "退款 流程", access_checked=True)


# ============================================================
#  入库失败: 落在文档上, 不向外抛, 原因不被盖掉
# ============================================================
class TestFailuresLandOnTheDocument:
    async def test_a_failed_flush_marks_the_document_and_keeps_the_real_cause(
        self, test_kb, first_embedding, db_session
    ):
        """flush 失败之后会话里的对象是过期的: 失败处理不能去碰它们。

        以前 except 分支里一句日志的 doc.id 就会抛 PendingRollbackError (PostgreSQL 上在 CI 里暴露):
        真正的原因被盖掉, 异常还漏到了调用方 —— 和「任何失败都落在文档的 status=failed 上」的约定相反。
        这里让 chunk 正文为 None, 由数据库的 NOT NULL 约束在 flush 时拒绝。
        """
        with pytest.MonkeyPatch.context() as poison:
            poison.setattr(
                ingestion, "split_text", lambda *args, **kwargs: [{"index": 0, "content": None, "char_count": 0}]
            )
            document = await DocumentService(db_session).ingest_text(test_kb.id, "refund.txt", REFUND_TEXT)

        assert document is not None
        assert document.status == "failed", document.status
        assert "IntegrityError" in (document.error_message or ""), document.error_message

        # 会话没有留在坏掉的状态里: 这个库之后还能正常入库
        recovered = await DocumentService(db_session).ingest_text(test_kb.id, "ok.txt", INVOICE_TEXT)
        assert recovered.status == "processed", recovered.error_message


# ============================================================
#  知识库接口: embedding_model 是服务端填的, 调用方改不了
# ============================================================
class TestKnowledgeBaseApi:
    async def test_create_records_the_current_signature(self, db_session, test_user, first_embedding):
        service = KnowledgeBaseService(db_session)
        by_default = await service.create(
            KnowledgeBaseCreate(name="kb", embedding_model="default"), user_id=test_user.id
        )
        explicit = await service.create(
            KnowledgeBaseCreate(name="kb2", embedding_model=SIGNATURE_HASH), user_id=test_user.id
        )

        assert (by_default.embedding_model, explicit.embedding_model) == (SIGNATURE_HASH, SIGNATURE_HASH)

    async def test_create_rejects_a_model_the_server_is_not_using(self, db_session, test_user, first_embedding):
        with pytest.raises(ValueError, match="不能单独指定"):
            await KnowledgeBaseService(db_session).create(
                KnowledgeBaseCreate(name="kb", embedding_model="text-embedding-3-small"), user_id=test_user.id
            )

    async def test_update_cannot_change_the_embedding(self, db_session, test_kb, test_user, first_embedding):
        service = KnowledgeBaseService(db_session)

        with pytest.raises(ValueError, match="不能通过更新接口修改"):
            await service.update(
                test_kb.id, KnowledgeBaseUpdate(embedding_model="text-embedding-3-small"), user_id=test_user.id
            )

        # 传占位名字 (旧客户端的默认值) 等于没传: 不会把指纹改坏
        before = test_kb.embedding_model
        updated = await service.update(test_kb.id, KnowledgeBaseUpdate(embedding_model="default"), user_id=test_user.id)
        assert updated is not None and updated.embedding_model == before
