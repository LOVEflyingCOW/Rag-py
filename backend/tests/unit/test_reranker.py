"""B1 · 单元测试 — 重排器: BaseReranker / KeywordReranker / CrossEncoder 回退

对应模块: app.processors.retrieval.reranker
纯逻辑无外部依赖。CrossEncoderReranker 在 sentence-transformers 未装或模型未加载时的降级行为也在这里测。
"""

from __future__ import annotations

import sys

from pathlib import Path

import pytest


BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.processors.retrieval.reranker import (  # noqa: E402
    BaseReranker,
    CrossEncoderReranker,
    KeywordReranker,
    RerankerUnavailable,
    sentence_transformers_installed,
)


SAMPLE = [
    {"chunk_id": 1, "content": "PostgreSQL 的 pgvector 支持向量检索和 HNSW 索引."},
    {"chunk_id": 2, "content": "MySQL 是关系型数据库, 不擅长向量检索."},
    {"chunk_id": 3, "content": "Redis 常用于缓存和限流, 不是向量数据库."},
    {"chunk_id": 4, "content": "pgvector 的 ivfflat 索引在向量数较大时比 HNSW 省内存."},
    {"chunk_id": 5, "content": "FastAPI 是现代 Python 异步 web 框架."},
]

# CI 只装开发依赖 (requirements-dev), 没有 sentence-transformers: 那里走的是「库没装」的降级分支,
# 和「库装了、模型加载不了」是两条不同的路, 所以按库在不在分开测。
_SENTENCE_TRANSFORMERS_INSTALLED = sentence_transformers_installed()
needs_sentence_transformers = pytest.mark.skipif(
    not _SENTENCE_TRANSFORMERS_INSTALLED,
    reason="需要 sentence-transformers: 这条用例走的是「库装了、模型加载不了」的降级分支 (CI 没装 ML 依赖)",
)


class TestBaseReranker:
    @pytest.mark.asyncio
    async def test_subclass_requires_rerank_method(self):
        # BaseReranker 没加 ABCMeta, 因此直接实例化不抛 TypeError — 这是项目的既定 API 契约.
        # 基类的 rerank() 是协程, 调用 (await) 时才抛 NotImplementedError.
        b = BaseReranker()
        with pytest.raises(NotImplementedError):
            await b.rerank("q", [])


class TestKeywordReranker:
    @pytest.fixture
    def rr(self):
        return KeywordReranker()

    @pytest.mark.asyncio
    async def test_empty_documents(self, rr):
        assert await rr.rerank("x", [], top_k=5) == []

    @pytest.mark.asyncio
    async def test_pgvector_keywords(self, rr):
        results = await rr.rerank("PostgreSQL pgvector HNSW 向量检索", SAMPLE, top_k=3)
        assert len(results) == 3
        # 含 "pgvector" 且有 "向量检索" 的 1/4 应该靠前
        top_ids = [r["chunk_id"] for r in results]
        assert top_ids[0] in (1, 4)

    @pytest.mark.asyncio
    async def test_sequential_rank(self, rr):
        results = await rr.rerank("Redis 缓存 限流", SAMPLE, top_k=5)
        for i, r in enumerate(results, 1):
            assert r["rerank_rank"] == i
            assert r.get("rerank_score") is not None

    @pytest.mark.asyncio
    async def test_top_k_exceeds_size(self, rr):
        r = await rr.rerank("anything", SAMPLE, top_k=999)
        assert len(r) == len(SAMPLE)


class TestCrossEncoderReranker:
    def test_create_without_model_should_not_import_error(self):
        # CrossEncoderReranker 懒加载模型, 只需要 3 个合法参数: model_name / max_length / device
        ce = CrossEncoderReranker(
            model_name="unit-test-fake-name",
            max_length=128,
            device="cpu",
        )
        assert ce is not None
        assert ce.model_name == "unit-test-fake-name"

    @needs_sentence_transformers
    @pytest.mark.asyncio
    async def test_fallback_when_model_not_loaded(self):
        """模型加载失败 (模型名不存在 / 离线) 时降级为关键词重排, 不把底层异常抛给调用方。

        conftest 已经设置 HF_HUB_OFFLINE=1, 所以这里的加载会立刻失败，不会去连网络。
        sentence-transformers 没装时走的是另一条降级分支, 见 test_fallback_when_library_is_not_installed。
        """
        ce = CrossEncoderReranker(
            model_name="no-such-unit-model",
            max_length=128,
            device="cpu",
        )
        results = await ce.rerank("PostgreSQL pgvector", SAMPLE, top_k=2)

        # 降级后仍然返回 2 条, 并且带 rerank_score / rerank_rank, 调用方无需关心降级
        assert len(results) == 2
        assert all(r.get("rerank_score") is not None for r in results)
        assert [r["rerank_rank"] for r in results] == [1, 2]
        assert ce.using_fallback is True
        assert ce._model is None
        assert "no-such-unit-model" in ce._unavailable_reason

    @needs_sentence_transformers
    @pytest.mark.asyncio
    async def test_no_reload_attempt_after_failure(self):
        """第一次加载失败后不再重复尝试 (否则网络不通时每次调用都要等一轮超时)。"""
        ce = CrossEncoderReranker(model_name="no-such-unit-model", max_length=128, device="cpu")
        with pytest.raises(RerankerUnavailable, match="no-such-unit-model"):
            ce._ensure_model()
        reason = ce._unavailable_reason

        # 第二次直接抛同一个原因, 不再进入加载逻辑
        with pytest.raises(RerankerUnavailable):
            ce._ensure_model()
        assert ce._unavailable_reason == reason

        # rerank 本身仍然可用 (走关键词重排)
        results = await ce.rerank("PostgreSQL pgvector", SAMPLE, top_k=1)
        assert len(results) == 1

    @pytest.mark.skipif(_SENTENCE_TRANSFORMERS_INSTALLED, reason="sentence-transformers 已安装: 走不到「库没装」的分支")
    @pytest.mark.asyncio
    async def test_fallback_when_library_is_not_installed(self):
        """没装 sentence-transformers (CI 就是这样): 不去解析模型, 原因里说的是库没装; rerank 照样走关键词重排。"""
        ce = CrossEncoderReranker(model_name="no-such-unit-model", max_length=128, device="cpu")
        results = await ce.rerank("PostgreSQL pgvector", SAMPLE, top_k=2)

        assert len(results) == 2
        assert results[0]["chunk_id"] in (1, 4)  # 含 pgvector 的片段靠前 (关键词重排)
        assert [r["rerank_rank"] for r in results] == [1, 2]
        assert all(r.get("rerank_score") is not None for r in results)
        assert ce.using_fallback is True
        assert ce._model is None
        assert "sentence-transformers not installed" in ce._unavailable_reason
        assert "no-such-unit-model" not in ce._unavailable_reason

        # 原因记下之后不再重复尝试
        with pytest.raises(RerankerUnavailable, match="sentence-transformers not installed"):
            ce._ensure_model()

    @pytest.mark.asyncio
    async def test_empty_documents_skip_model(self):
        """空列表不应该触发模型加载。"""
        ce = CrossEncoderReranker(model_name="no-such-unit-model", max_length=128, device="cpu")
        assert await ce.rerank("q", [], top_k=3) == []
        assert ce.using_fallback is False
