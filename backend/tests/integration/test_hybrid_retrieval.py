"""混合检索链路 (向量 + BM25, RRF 融合) 的集成测试

用的是真实的 RetrievalService / DocumentService / ingestion 和一次性的 SQLite, embedding 用应用内置的
hash (字符 n-gram 哈希, 离线、确定性), 不下载模型、不联网。

这里断言的相关性规则 (app/services/retrieval_service.py):
    片段被保留  <=>  余弦相似度 >= min_score  或  lexical_coverage(查询, 片段) >= RAG_KEYWORD_MIN_COVERAGE (默认 0.5)
    min_score 传 0 表示不过滤; 传 None 用配置里当前 embedding 的下限 (hash 是 0.35)。
    融合 (RRF) 时关键词这一路只收覆盖率 >= RAG_KEYWORD_MIN_COVERAGE 的候选: 一个泛词的 BM25 命中不算「字面上像」。
lexical_coverage (app/core/lexical.py): 英文 / 数字按整词匹配, 中文按字计 —— 一个字算「出现」的条件是
它和相邻一个字组成的双字组合出现在片段里。

相关配置 (RAG_MIN_SCORE / RAG_MIN_SCORE_OVERRIDES / RAG_KEYWORD_MIN_COVERAGE / RAG_RERANK_ENABLED /
CHUNKING_STRATEGY / embedding provider) 都由 autouse fixture 钉成代码里的默认值, 不受开发机 .env 影响。
"""

from __future__ import annotations

import time

from types import SimpleNamespace

import pytest

from sqlalchemy import func, select

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.models.entities.document import Document
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.user import User
from app.processors.embedding.embedding_service import get_embedding_service, reset_embedding_service
from app.services.document_service import DocumentService
from app.services.retrieval_service import RRF_K, RetrievalService, rrf_fuse
from app.services.vector_index import VectorIndex, clear_cache


DEFAULT_MIN_SCORE = 0.35
DEFAULT_MIN_COVERAGE = 0.5

# 每段都短于 chunk_size (500), 所以一个文档正好一个 chunk
CACHE_TEXT = (
    "在 Redis 里，缓存穿透是指查询一个不存在的键，缓存和数据库都不会命中，请求全部落到数据库上。"
    "解决缓存穿透的常用办法是缓存空值，并对参数做校验；也可以用布隆过滤器在入口处拦掉不存在的键。"
)
REFUND_TEXT = "退款流程：用户在订单详情页点击申请退款，客服在一个工作日内审核，审核通过后原路退回。"
INVOICE_TEXT = "发票开具：下单时填写抬头和税号，电子发票在发货后二十四小时内发送到预留邮箱。"

# 同一个 chunk (CACHE_TEXT) 的两种问法。覆盖率可以手算:
#   Q1「Redis缓存穿透怎么解决」: 词 redis 命中; 「缓存穿透怎么解决」8 个字里命中 缓存穿透 + 解决 6 个 → 7/9
#   Q2「Redis缓存穿透的监控报警怎么配置」: 词 redis 命中; 13 个字里命中 缓存穿透的 5 个 → 6/14
Q_HIGH_COVERAGE = "Redis缓存穿透怎么解决"
Q_LOW_COVERAGE = "Redis缓存穿透的监控报警怎么配置"

# BM25 噪声场景 (见 TestHybridFusion): 查询「VPN 权限怎么开通」。noise 只有「怎么开」和查询重合,
# 但这两个双字组合在库里是罕见的, BM25 给它的分比真正讲 VPN 的文档还高
NOISE_QUERY = "VPN 权限怎么开通"
NOISE_DOCS = {
    "vpn.txt": "远程办公需要先在 IT 门户提交 VPN 权限申请，由直属主管审批后开通。账号开通后请安装公司指定的客户端，并使用双因素认证登录。",
    "noise.txt": "不知道怎么开，先问一下主管。",
    "filler1.txt": "账号权限由管理员审批。",
    "filler2.txt": "VPN 客户端在 IT 门户下载。",
    "filler3.txt": "会议室预订需要在行政系统提交申请。",
}


# ============================================================
#  fixtures
# ============================================================
@pytest.fixture(autouse=True)
def retrieval_settings(monkeypatch):
    """把影响检索结果的配置钉成代码默认值 (开发机的 .env 可能改过它们)"""
    for name, value in {
        "EMBEDDING_API_URL": "",
        "EMBEDDING_API_KEY": "",
        "EMBEDDING_DEFAULT_DIM": 384,
        "RAG_MIN_SCORE": DEFAULT_MIN_SCORE,
        "RAG_MIN_SCORE_OVERRIDES": "",
        "RAG_KEYWORD_MIN_COVERAGE": DEFAULT_MIN_COVERAGE,
        "RAG_RERANK_ENABLED": False,  # 重排模型离线不可用; 开着的话 final_score 会变成重排分
        "CHUNKING_STRATEGY": "paragraph",
        "RAG_CANDIDATE_MULTIPLIER": 4,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return settings


@pytest.fixture(autouse=True)
async def _drain_audit_writes(monkeypatch):
    """用例结束前把审计中间件排在后台的写入做完, 不让它落到用例结束之后 (api_client 的用例会用到)。

    参数里的 monkeypatch 只用来定顺序: fixture 按设置的逆序拆除, 依赖项总是后拆, 所以本 fixture 收尾时
    api_client 打的补丁还在 (Celery 被钉成不可用, 审计直接写库)。
    """
    yield
    from app.core.middleware.audit import wait_for_pending_audit_writes

    await wait_for_pending_audit_writes(timeout=5.0)


@pytest.fixture
def embedding(retrieval_settings):
    """hash embedding (应用内置, 离线)。单例按钉好的配置重建, 入库和检索用的是同一个实例"""
    reset_embedding_service()
    service = get_embedding_service()
    assert service.provider_name == "hash", f"测试要求离线的字面哈希 embedding, 实际是 {service.provider_name}"
    assert service.dim == 384
    return service


@pytest.fixture
async def ingest(db_session, embedding):
    """用 DocumentService.ingest_text 入库一段文本, 返回处理后的 Document"""

    async def _ingest(kb, text: str, filename: str) -> Document:
        doc = await DocumentService(db_session).ingest_text(kb.id, filename, text)
        assert doc is not None, "文本太短或知识库不存在时 ingest_text 返回 None"
        assert doc.status == "processed", f"入库失败: {doc.error_message}"
        assert doc.total_chunks == 1, f"这段文本应该正好切出一个 chunk, 实际 {doc.total_chunks}"
        return doc

    return _ingest


@pytest.fixture
def search(db_session, embedding, test_kb, test_user):
    """在 test_kb 里、以所有者 test_user 的身份检索。

    默认用配置的相关性下限 (min_score=None) —— 和问答链路的默认行为一致; 要测「不过滤」或换身份 / 知识库,
    在调用时显式传 min_score / user_id / kb_id。
    """

    async def _search(query: str, **overrides):
        params = {"user_id": test_user.id, "top_k": 5, "min_score": None, "enable_rerank": True}
        params.update(overrides)
        kb_id = params.pop("kb_id", test_kb.id)
        return await RetrievalService(db_session, embedding).search(kb_id, query, **params)

    return _search


@pytest.fixture
async def chunk_of(db_session):
    """取一个文档 (唯一) 的那个 chunk 行"""

    async def _chunk_of(doc: Document) -> Chunk:
        rows = (
            (await db_session.execute(select(Chunk).where(Chunk.document_id == doc.id).order_by(Chunk.chunk_index)))
            .scalars()
            .all()
        )
        assert len(rows) == 1, f"文档 {doc.filename} 应该只有 1 个 chunk, 实际 {len(rows)}"
        return rows[0]

    return _chunk_of


@pytest.fixture
async def other_editor(db_session, grant_role):
    """第二个编辑者: 和 test_user 一样有 editor 角色, 但和 test_user 的数据没有任何关系"""
    username = f"other_editor_{time.time_ns()}"
    user = User(
        username=username,
        email=f"{username}@test.local",
        password_hash=hash_password("Test123456"),
        is_active=True,
        is_admin=False,
    )
    db_session.add(user)
    await db_session.flush()
    await grant_role(db_session, user, "editor")
    await db_session.commit()
    token = create_access_token(user.id, user.username, ["editor"])
    return SimpleNamespace(id=user.id, username=username, auth_headers={"Authorization": f"Bearer {token}"})


def cosine(embedding, a: str, b: str) -> float:
    return sum(x * y for x, y in zip(embedding.encode_single(a), embedding.encode_single(b), strict=True))


# ============================================================
#  lexical_coverage (纯函数)
# ============================================================
class TestLexicalCoverage:
    """查询内容在片段里的覆盖率 —— 不依赖向量的相关性证据"""

    def test_english_words_match_whole_word_only(self):
        from app.core.lexical import lexical_coverage

        assert lexical_coverage("refund policy", "Our refund policy states that refunds are issued.") == 1.0
        assert lexical_coverage("ai", "We use AI for search.") == 1.0  # 不区分大小写
        assert lexical_coverage("ai", "He said it works.") == 0.0, "said 里的 ai 不算"
        assert lexical_coverage("refund policy", "Refunds are issued within 14 days.") == 0.0, "refunds 不是 refund"
        assert lexical_coverage("refund policy", "Our refund takes 14 days.") == 0.5

    def test_stopwords_are_not_counted(self):
        from app.core.lexical import lexical_coverage

        assert lexical_coverage("what is the refund policy", "refund policy") == 1.0
        assert lexical_coverage("how to bake a chocolate cake", "Bake a chocolate cake at 180C.") == 1.0
        assert lexical_coverage("quarterly tax filings", "Bake a chocolate cake at 180C.") == 0.0

    def test_chinese_is_counted_per_character(self):
        from app.core.lexical import lexical_coverage

        # 「缓存穿透」4 个字: 缓存 命中 → 缓、存 算出现; 存穿 / 穿透 都不在 → 穿、透 不算
        assert lexical_coverage("缓存穿透", "缓存和数据库都不会命中，解决办法") == 0.5
        assert lexical_coverage("缓存穿透", "解决缓存穿透的办法") == 1.0
        # 双字组合在片段里都出现就算, 不要求连在一起成词
        assert lexical_coverage("退款流程", "流程结束后发起退款") == 1.0
        # 中英混合: 词和字各算各的
        assert lexical_coverage("Redis 缓存穿透", CACHE_TEXT) == 1.0

    def test_bounds(self):
        from app.core.lexical import lexical_coverage

        assert lexical_coverage(REFUND_TEXT, REFUND_TEXT) == 1.0
        assert lexical_coverage("quarterly tax filings", REFUND_TEXT) == 0.0
        assert lexical_coverage("", REFUND_TEXT) == 0.0
        assert lexical_coverage("退款", "") == 0.0


# ============================================================
#  (a) 关键词覆盖率够高的片段不受向量下限约束
# ============================================================
class TestKeywordCoverageSurvivesVectorThreshold:
    async def test_high_coverage_chunk_is_kept_despite_low_cosine(self, test_kb, ingest, chunk_of, search, embedding):
        doc = await ingest(test_kb, CACHE_TEXT, "cache.txt")
        chunk = await chunk_of(doc)
        threshold = settings.RAG_MIN_SCORE

        # 前提: 余弦相似度不到下限 —— 只靠向量这一条, 这个 chunk 会被滤掉
        assert cosine(embedding, Q_HIGH_COVERAGE, chunk.content) < threshold

        hits = await search(Q_HIGH_COVERAGE)

        assert [hit.chunk_id for hit in hits] == [chunk.id]
        assert hits[0].vector_score < threshold
        assert hits[0].keyword_score == pytest.approx(7 / 9)
        assert hits[0].keyword_score >= settings.RAG_KEYWORD_MIN_COVERAGE

    async def test_low_coverage_chunk_below_the_threshold_is_dropped(
        self, test_kb, ingest, chunk_of, search, embedding
    ):
        doc = await ingest(test_kb, CACHE_TEXT, "cache.txt")
        chunk = await chunk_of(doc)
        assert cosine(embedding, Q_LOW_COVERAGE, chunk.content) < settings.RAG_MIN_SCORE

        assert await search(Q_LOW_COVERAGE) == []

    async def test_min_score_zero_disables_the_filter(self, test_kb, ingest, chunk_of, search):
        doc = await ingest(test_kb, CACHE_TEXT, "cache.txt")
        chunk = await chunk_of(doc)

        hits = await search(Q_LOW_COVERAGE, min_score=0.0)

        assert [hit.chunk_id for hit in hits] == [chunk.id]
        # 它确实是被相关性规则 (而不是别的什么) 拦下的: 余弦不到下限, 覆盖率也不到一半
        assert hits[0].vector_score < settings.RAG_MIN_SCORE
        assert hits[0].keyword_score == pytest.approx(6 / 14)
        assert hits[0].keyword_score < settings.RAG_KEYWORD_MIN_COVERAGE


# ============================================================
#  (b) 融合: 两路都命中的排在只有一路命中的前面
# ============================================================
class TestHybridFusion:
    async def test_chunk_found_by_both_lists_outranks_vector_only_chunk(self, test_kb, ingest, search, embedding):
        """B 的余弦更高, 但只有 A 被关键词 (BM25) 这一路找到 —— 融合后 A 在前。

        A: 含有整词 indexer → 进了关键词这一路
        B: 只有词形变体 (indexers / indexing / reindexed), 整词 indexer 并没有出现 → 关键词这一路找不到它
        """
        query = "indexer"
        text_a = "The indexer reads every document and writes chunks to the database."
        text_b = "indexers indexing reindexed"
        doc_a = await ingest(test_kb, text_a, "a.txt")
        doc_b = await ingest(test_kb, text_b, "b.txt")

        assert cosine(embedding, query, text_b) > cosine(embedding, query, text_a)

        hits = await search(query, min_score=0.0, top_k=5)

        assert [(hit.document_id, hit.document_filename) for hit in hits] == [(doc_a.id, "a.txt"), (doc_b.id, "b.txt")]
        first, second = hits
        # 向量这一路 B 在前; 关键词这一路只有 A
        assert first.vector_score < second.vector_score
        assert (first.bm25_score, second.bm25_score) == (1.0, 0.0)
        assert (first.keyword_score, second.keyword_score) == (1.0, 0.0)
        # RRF: A = 1/(K+2) + 1/(K+1), B = 1/(K+1); 归一化之后「两路都排第一」才是 1.0
        norm = 2 / (RRF_K + 1)
        assert first.final_score == pytest.approx((1 / (RRF_K + 2) + 1 / (RRF_K + 1)) / norm)
        assert second.final_score == pytest.approx((1 / (RRF_K + 1)) / norm)
        assert [hit.rank for hit in hits] == [1, 2]
        assert {hit.search_type for hit in hits} == {"hybrid"}

    async def test_bm25_hit_on_a_partial_match_cannot_outrank_the_real_match(
        self, test_kb, ingest, search, chunk_of, db_session, embedding, monkeypatch
    ):
        """BM25 这一路的第一名如果只是碰上了查询里的一两个词, 不能在融合里压过真正匹配的片段。

        noise.txt 的 BM25 得分最高 (「怎么」「么开」在库里很少见, idf 高), 向量相似度也最高 (哈希向量看字面重合),
        但它的关键词覆盖率不到一半 —— 查询问的是 VPN 权限, 它一句都没答上。vpn.txt 两路都排得上, 融合后必须在前。
        """
        docs = {}
        for filename, text in NOISE_DOCS.items():
            docs[filename] = await ingest(test_kb, text, filename)
        chunk_ids = {filename: (await chunk_of(doc)).id for filename, doc in docs.items()}

        # 前提: 单看 BM25、单看向量, noise 都排在 vpn 前面
        keyword_hits = await RetrievalService(db_session, embedding)._keyword_search(test_kb.id, NOISE_QUERY, 10)
        bm25_order = [chunk_id for chunk_id, _score in keyword_hits]
        assert bm25_order[0] == chunk_ids["noise.txt"]
        assert bm25_order.index(chunk_ids["noise.txt"]) < bm25_order.index(chunk_ids["vpn.txt"])
        vector_hits = await VectorIndex(db_session, embedding).search(
            test_kb.id, embedding.encode_single(NOISE_QUERY), 10
        )
        vector_order = [hit.chunk_id for hit in vector_hits]
        assert vector_order.index(chunk_ids["noise.txt"]) < vector_order.index(chunk_ids["vpn.txt"])

        hits = await search(NOISE_QUERY, min_score=0.0, top_k=5)
        ranked = {hit.document_filename: hit for hit in hits}

        assert ranked["noise.txt"].keyword_score < settings.RAG_KEYWORD_MIN_COVERAGE
        assert ranked["vpn.txt"].keyword_score >= settings.RAG_KEYWORD_MIN_COVERAGE
        assert [hit.document_filename for hit in hits[:2]] == ["vpn.txt", "noise.txt"]
        # vpn: 向量第 3 + 关键词 (够格的候选里) 第 1; noise: 只剩向量第 1
        assert ranked["vpn.txt"].final_score == pytest.approx((1 / (RRF_K + 3) + 1 / (RRF_K + 1)) / (2 / (RRF_K + 1)))
        assert ranked["noise.txt"].final_score == pytest.approx(0.5)

        # 把门槛拿掉, 问题就回来了: noise 两路都排第一, 融合分 1.0, 排到最前面
        monkeypatch.setattr(settings, "RAG_KEYWORD_MIN_COVERAGE", 0.0)
        ungated = await search(NOISE_QUERY, min_score=0.0, top_k=5)

        assert [hit.document_filename for hit in ungated[:2]] == ["noise.txt", "vpn.txt"]
        assert ungated[0].final_score == pytest.approx(1.0)


class TestRRFFuse:
    """rrf_fuse: 多路候选按名次融合的纯函数"""

    def test_one_list_ranks_by_position_and_normalizes_to_one(self):
        ordered, scores = rrf_fuse([[7, 3, 9]])

        assert ordered == [7, 3, 9]
        assert scores[7] == pytest.approx(1.0)
        assert scores[3] == pytest.approx((RRF_K + 1) / (RRF_K + 2))
        assert scores[9] == pytest.approx((RRF_K + 1) / (RRF_K + 3))

    def test_chunk_in_both_lists_wins_and_a_perfect_agreement_scores_one(self):
        ordered, scores = rrf_fuse([[1, 2, 3], [3, 1, 2]])

        assert ordered == [1, 3, 2]
        assert scores[1] == pytest.approx((1 / (RRF_K + 1) + 1 / (RRF_K + 2)) / (2 / (RRF_K + 1)))
        # 3: 第 3 + 第 1; 2: 第 2 + 第 3 —— 融合只看名次, 所以 3 排在 2 前面
        assert scores[3] == pytest.approx((1 / (RRF_K + 3) + 1 / (RRF_K + 1)) / (2 / (RRF_K + 1)))
        assert scores[2] == pytest.approx((1 / (RRF_K + 2) + 1 / (RRF_K + 3)) / (2 / (RRF_K + 1)))
        ordered, scores = rrf_fuse([[5], [5]])
        assert (ordered, scores) == ([5], {5: pytest.approx(1.0)})

    def test_ties_go_to_the_lower_chunk_id(self):
        assert rrf_fuse([[10], [11]])[0] == [10, 11]
        assert rrf_fuse([[11], [10]])[0] == [10, 11]

    def test_empty_lists_count_as_absent(self):
        ordered, scores = rrf_fuse([[4, 8], []])

        assert ordered == [4, 8]
        assert scores[4] == pytest.approx(1.0), "只有一路时它的第一名就是 1.0"
        assert rrf_fuse([[], []]) == ([], {})


# ============================================================
#  (c) 服务层的访问控制
# ============================================================
class TestAccessControl:
    async def test_owner_can_search_their_private_kb(self, test_kb, ingest, search, chunk_of):
        doc = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        chunk = await chunk_of(doc)

        assert [hit.chunk_id for hit in await search("退款 流程")] == [chunk.id]

    async def test_another_editor_gets_nothing_from_a_private_kb(self, test_kb, other_editor, ingest, search):
        await ingest(test_kb, REFUND_TEXT, "refund.txt")

        assert await search("退款 流程", user_id=other_editor.id) == []

    async def test_private_kb_without_owner_is_read_by_nobody_until_public(
        self, test_kb, test_user, other_editor, ingest, search, chunk_of, db_session
    ):
        """私有库没有归属人时谁都读不了 (原来的归属人也不行); 设成公开之后任何人 (包括匿名) 都能读"""
        doc = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        chunk = await chunk_of(doc)
        test_kb.user_id = None
        await db_session.commit()

        for user_id in (None, other_editor.id, test_user.id):
            assert await search("退款 流程", user_id=user_id) == []

        test_kb.is_public = True
        await db_session.commit()

        for user_id in (None, other_editor.id, test_user.id):
            assert [hit.chunk_id for hit in await search("退款 流程", user_id=user_id)] == [chunk.id]

    async def test_access_checked_skips_the_user_check_internal_use_only(self, test_kb, ingest, search, chunk_of):
        """access_checked=True 只给「已经用别的方式证明过有权访问」的内部调用方用 (例如带着有效 webhook 令牌的请求)。

        它跳过归属 / 公开判断: 这里以匿名身份读一个私有库也读得到。普通请求不要传 True。
        """
        doc = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        chunk = await chunk_of(doc)

        assert await search("退款 流程", user_id=None) == []
        assert [hit.chunk_id for hit in await search("退款 流程", user_id=None, access_checked=True)] == [chunk.id]

    async def test_unknown_kb_yields_nothing(self, search):
        assert await search("退款 流程", kb_id=999_999_999, user_id=None) == []


# ============================================================
#  (d) 删除文档后立刻从检索结果里消失
# ============================================================
class TestDeleteDocument:
    async def test_delete_removes_chunk_rows_and_hits_immediately(
        self, test_kb, test_user, ingest, search, chunk_of, db_session
    ):
        refund = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        invoice = await ingest(test_kb, INVOICE_TEXT, "invoice.txt")
        refund_chunk = await chunk_of(refund)
        invoice_chunk = await chunk_of(invoice)
        await db_session.refresh(test_kb)
        assert (test_kb.total_documents, test_kb.total_chunks) == (2, 2)

        # 先检索一次: 进程内的向量矩阵和 BM25 索引这时都已经建好 (D1 的问题就出在这之后)
        assert [hit.chunk_id for hit in await search("退款 流程")] == [refund_chunk.id]

        assert await DocumentService(db_session).delete_document(refund.id, user_id=test_user.id) is True

        remaining = (
            await db_session.execute(select(func.count()).select_from(Chunk).where(Chunk.document_id == refund.id))
        ).scalar()
        assert remaining == 0, "删除文档要把它的 chunk 行 (连同向量) 一起删掉"
        assert await db_session.get(Document, refund.id) is None
        await db_session.refresh(test_kb)
        assert (test_kb.total_documents, test_kb.total_chunks) == (1, 1)

        # 立刻再检索: 剩下的文档回答不了「退款」这个问题 → 没有结果; 问它自己的问题 → 照旧找得到
        assert await search("退款 流程") == []
        assert [hit.chunk_id for hit in await search("发票 开具")] == [invoice_chunk.id]

    async def test_deleted_document_stays_gone_with_cold_caches(self, test_kb, test_user, ingest, search, db_session):
        """换一个「新进程」看 (进程内的向量 / 关键词缓存全清): 结果和数据库一致, 已删的不会从旧索引里冒出来"""
        from app.services.retrieval_service import clear_keyword_cache

        refund = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        invoice = await ingest(test_kb, INVOICE_TEXT, "invoice.txt")
        assert [hit.document_id for hit in await search("退款 流程")] == [refund.id]

        assert await DocumentService(db_session).delete_document(refund.id, user_id=test_user.id) is True

        clear_cache()
        clear_keyword_cache()

        assert await search("退款 流程") == []
        assert [hit.document_id for hit in await search("发票 开具")] == [invoice.id]


# ============================================================
#  (e) 老数据: embedding 为空的 chunk 在第一次检索时补算
# ============================================================
class TestLegacyRows:
    async def test_chunks_without_embedding_are_backfilled_on_first_search(
        self, test_kb, ingest, search, chunk_of, embedding, db_session
    ):
        """老版本只写 chunk 不写向量 (embedding = NULL)。第一次检索应当补算并把它们找回来"""
        doc = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        chunk = await chunk_of(doc)
        chunk_id = chunk.id
        chunk.embedding = None  # 模拟老版本写出来的行
        await db_session.commit()

        assert (await VectorIndex(db_session, embedding).status(test_kb.id))["missing_chunks"] == 1

        hits = await search("退款 流程")

        assert [hit.chunk_id for hit in hits] == [chunk_id]
        assert (await VectorIndex(db_session, embedding).status(test_kb.id))["missing_chunks"] == 0

        # 补算的向量落库了, 而且就是当前模型对这段正文的输出 (从数据库重新读, 不看会话里的旧对象)
        db_session.expire_all()
        stored = (await db_session.execute(select(Chunk.embedding).where(Chunk.id == chunk_id))).scalar()
        assert len(stored) == embedding.dim
        assert stored == pytest.approx(embedding.encode_single(REFUND_TEXT), abs=1e-6)


# ============================================================
#  (f) 接口层
# ============================================================
class TestRetrievalApi:
    SEARCH = "/api/v1/retrieval/search/{kb_id}"

    async def test_owner_searches_their_own_kb_through_the_api(self, api_client, test_kb, test_user, ingest, chunk_of):
        doc = await ingest(test_kb, REFUND_TEXT, "refund.txt")
        chunk = await chunk_of(doc)

        resp = await api_client.post(
            self.SEARCH.format(kb_id=test_kb.id), json={"query_text": "退款 流程"}, headers=test_user.auth_headers
        )

        assert resp.status_code == 200, resp.text[:300]
        data = resp.json()["data"]
        assert data["hits"] == 1
        assert data["query_text"] == "退款 流程"
        assert data["items"][0]["chunk_id"] == chunk.id
        assert data["items"][0]["document_id"] == doc.id
        assert data["items"][0]["document_filename"] == "refund.txt"
        assert data["items"][0]["content_preview"] == REFUND_TEXT[:120]
        assert data["items"][0]["keyword_score"] == 1.0
        assert data["items"][0]["rank"] == 1
        assert data["items"][0]["search_type"] == "hybrid"
        assert data["min_score_applied"] == 0.0, "接口默认不过滤 (min_score=0)"
        # PostgreSQL 上是 pgvector, SQLite 上是从 chunks.embedding 读进内存算
        assert data["backend"] == ("in-memory (from chunks.embedding)" if settings.is_sqlite else "pgvector")

    async def test_upload_then_search_through_the_api(self, api_client, test_kb, test_user):
        """走公共接口把文件传上去、当场处理、再检索 —— 接口层和检索层看到的是同一批 chunk"""
        upload = await api_client.post(
            f"/api/v1/knowledge-bases/{test_kb.id}/documents",
            files={"file": ("refund.txt", REFUND_TEXT.encode("utf-8"), "text/plain")},
            headers=test_user.auth_headers,
        )

        assert upload.status_code == 200, upload.text[:300]
        uploaded = upload.json()["data"]
        assert uploaded["mode"] == "processed"
        assert uploaded["document"]["status"] == "processed"
        assert uploaded["document"]["total_chunks"] == 1

        found = await api_client.post(
            self.SEARCH.format(kb_id=test_kb.id), json={"query_text": "退款 流程"}, headers=test_user.auth_headers
        )

        assert found.status_code == 200
        assert [item["document_id"] for item in found.json()["data"]["items"]] == [uploaded["document"]["id"]]

    async def test_other_users_private_kb_is_403(self, api_client, test_kb, other_editor, ingest):
        await ingest(test_kb, REFUND_TEXT, "refund.txt")

        resp = await api_client.post(
            self.SEARCH.format(kb_id=test_kb.id), json={"query_text": "退款 流程"}, headers=other_editor.auth_headers
        )

        assert (resp.status_code, resp.json()) == (403, {"detail": "无权访问该知识库"})

    async def test_anonymous_on_private_kb_is_403(self, api_client, test_kb, ingest):
        await ingest(test_kb, REFUND_TEXT, "refund.txt")

        resp = await api_client.post(self.SEARCH.format(kb_id=test_kb.id), json={"query_text": "退款 流程"})

        assert (resp.status_code, resp.json()) == (403, {"detail": "无权访问该知识库"})

    async def test_unknown_kb_is_404(self, api_client, test_user):
        resp = await api_client.post(
            self.SEARCH.format(kb_id=999_999_999), json={"query_text": "退款 流程"}, headers=test_user.auth_headers
        )

        assert (resp.status_code, resp.json()) == (404, {"detail": "知识库不存在"})

    async def test_user_without_roles_is_403(self, api_client, test_kb, roleless_user, ingest):
        """没有任何角色的用户默认拒绝 (D5): 连检索接口都进不去, 谈不上读谁的知识库"""
        await ingest(test_kb, REFUND_TEXT, "refund.txt")

        resp = await api_client.post(
            self.SEARCH.format(kb_id=test_kb.id), json={"query_text": "退款 流程"}, headers=roleless_user.auth_headers
        )

        assert (resp.status_code, resp.json()) == (403, {"detail": "缺少 retrieval:use 权限，请联系管理员"})
