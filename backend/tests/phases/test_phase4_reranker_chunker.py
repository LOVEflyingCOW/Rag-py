"""Phase 4 补全: Reranker + ChunkerFactory 单元测试

测试覆盖:
  A. KeywordReranker — 关键词重排 (降级方案, 无需外部依赖)
     - 基本重排、关键词提取、覆盖率计算、位置加权、top_k 截断
     - 空输入、无关键词、中文/英文混合
  B. CrossEncoderReranker — Cross-Encoder 精排
     - 懒加载: import 模块 / 探测依赖 / 建实例都不会拉起 torch
     - 降级: 依赖没装、模型加载失败 → 关键词重排 (打上 reranker="keyword"), 且不反复重试
     - 模型打分: sigmoid 归一化、线程池里执行、不改动入参
  C. RerankerFactory — 工厂模式
     - 按「sentence-transformers 装没装」选实现、全局单例
  D. RecursiveCharacterChunker — 递归字符分块
     - 基本分块、chunk 大小控制、overlap、空输入、分块不丢内容
     - 中文/英文/混合文本、小 chunk 合并
  E. MarkdownStructureChunker — Markdown 结构分块
     - 按标题分块、保留代码块、非 MD 降级、大 section 切分
  F. SemanticChunkerAdapter — 语义分块适配器
     - 基本分块、空输入、metadata 正确性
  G. ChunkerFactory — 工厂 + 策略检测
     - 三种策略创建、未知策略报错、自动检测
  H. 集成场景 — Reranker + Chunker 协作
     - 分块后重排、真实文档场景

全程离线: 不下载模型、不 import sentence-transformers (装了也不加载)。
"""

from __future__ import annotations

import subprocess
import sys

from pathlib import Path

import pytest


# backend/ 目录: 子进程里 `import app` 要能找到包
_BACKEND_ROOT = Path(__file__).resolve().parents[2]


# ============================================================
#  测试数据
# ============================================================

SAMPLE_DOCUMENTS = [
    {
        "content": "RAG（检索增强生成）是一种结合检索和生成的技术，通过从知识库中检索相关文档来增强 LLM 的回答质量。",
        "document_id": 1,
        "chunk_id": 101,
    },
    {
        "content": "FAISS 是 Facebook 开发的高效向量检索库，支持百万级向量的近似最近邻搜索。",
        "document_id": 2,
        "chunk_id": 102,
    },
    {
        "content": "PostgreSQL 的 pgvector 扩展提供了原生的向量存储和相似度搜索能力，配合 GIN 索引可以实现全文检索。",
        "document_id": 3,
        "chunk_id": 103,
    },
    {
        "content": "BM25 是一种基于词频和逆文档频率的文本相关性排序算法，广泛用于搜索引擎。",
        "document_id": 4,
        "chunk_id": 104,
    },
    {
        "content": "Cross-Encoder 模型同时编码 query 和 document，输出相关性分数，精度比双塔模型更高。",
        "document_id": 5,
        "chunk_id": 105,
    },
]

MARKDOWN_TEXT = """# RAG 系统架构

## 概述
RAG 系统由三个核心模块组成：检索、重排和生成。

## 检索模块
检索模块负责从知识库中找到与用户查询相关的文档。

### 向量检索
使用 Embedding 模型将文本编码为向量，通过余弦相似度搜索。

### 全文检索
使用 PostgreSQL 的 tsvector 和 GIN 索引实现全文检索。

## 生成模块
将检索到的上下文和用户查询一起发送给 LLM 生成最终回答。

```python
def rag_pipeline(query):
    docs = retrieve(query)
    reranked = rerank(query, docs)
    answer = llm.generate(query, reranked)
    return answer
```
"""

PLAIN_TEXT = (
    "RAG 是一种结合检索和生成的技术。"
    "它通过从知识库中检索相关文档来增强 LLM 的回答质量。"
    "RAG 系统通常包含三个模块: 检索、重排和生成。"
    "检索模块使用向量搜索和全文检索的混合方式。"
    "重排模块使用 Cross-Encoder 对初步检索结果做精排。"
    "生成模块将检索到的上下文和用户查询一起发送给 LLM。"
)


# ============================================================
#  A. KeywordReranker 测试
# ============================================================


class TestKeywordReranker:
    """关键词重排器测试 (降级方案, 无需 sentence-transformers)"""

    @pytest.fixture
    def reranker(self):
        from app.processors.retrieval.reranker import KeywordReranker

        return KeywordReranker()

    @pytest.mark.asyncio
    async def test_basic_rerank(self, reranker):
        """基本重排: 包含更多查询关键词的文档应排前面"""
        query = "RAG 检索生成"
        results = await reranker.rerank(query, SAMPLE_DOCUMENTS, top_k=3)

        assert len(results) == 3
        # 每个结果应有 rerank_score 和 rerank_rank
        for r in results:
            assert "rerank_score" in r
            assert "rerank_rank" in r
            assert 0.0 <= r["rerank_score"] <= 1.0

    @pytest.mark.asyncio
    async def test_top_doc_has_highest_score(self, reranker):
        """最高分文档应排在第一位"""
        query = "Cross-Encoder query document"
        results = await reranker.rerank(query, SAMPLE_DOCUMENTS, top_k=5)

        # 文档 5 包含 "Cross-Encoder", "query", "document" 全部关键词
        assert results[0]["chunk_id"] == 105
        # 分数应递减
        for i in range(len(results) - 1):
            assert results[i]["rerank_score"] >= results[i + 1]["rerank_score"]

    @pytest.mark.asyncio
    async def test_rerank_rank_sequential(self, reranker):
        """rerank_rank 应从 1 递增"""
        results = await reranker.rerank("向量检索", SAMPLE_DOCUMENTS, top_k=4)
        for i, r in enumerate(results, 1):
            assert r["rerank_rank"] == i

    @pytest.mark.asyncio
    async def test_empty_documents(self, reranker):
        """空文档列表返回空"""
        results = await reranker.rerank("test", [], top_k=5)
        assert results == []

    @pytest.mark.asyncio
    async def test_no_keywords_in_query(self, reranker):
        """查询无关键词时返回原始顺序的 top_k"""
        query = "?"  # 无法提取关键词
        results = await reranker.rerank(query, SAMPLE_DOCUMENTS, top_k=2)
        assert len(results) == 2
        # 无关键词时直接返回前 top_k 个
        assert results[0]["chunk_id"] == 101

    @pytest.mark.asyncio
    async def test_top_k_exceeds_docs(self, reranker):
        """top_k 超过文档数时返回全部"""
        results = await reranker.rerank("RAG", SAMPLE_DOCUMENTS, top_k=100)
        assert len(results) == len(SAMPLE_DOCUMENTS)

    def test_extract_keywords_chinese(self, reranker):
        """中文关键词提取 (双字组合)"""
        kws = reranker._extract_keywords("检索增强生成")
        assert "检索" in kws
        assert "增强" in kws
        assert "强生" in kws
        assert "生成" in kws

    def test_extract_keywords_english(self, reranker):
        """英文关键词提取"""
        kws = reranker._extract_keywords("RAG system retrieval augmented")
        assert "rag" in kws  # 不匹配: rag 只有 3 字符, 但 [A-Za-z][A-Za-z0-9-]{2,} 需要 3+ 字符
        assert "system" in kws
        assert "retrieval" in kws
        assert "augmented" in kws

    def test_extract_keywords_mixed(self, reranker):
        """中英文混合关键词提取"""
        kws = reranker._extract_keywords("RAG系统使用FAISS检索")
        assert "rag" in kws
        assert "faiss" in kws
        assert "系统" in kws
        assert "使用" in kws
        assert "检索" in kws

    def test_extract_keywords_dedup(self, reranker):
        """关键词去重"""
        kws = reranker._extract_keywords("检索检索检索")
        # 去重后只有 "检索"
        assert kws.count("检索") == 1

    @pytest.mark.asyncio
    async def test_position_bonus(self, reranker):
        """出现位置靠前的文档得分更高"""
        query = "apple"
        docs = [
            {"content": "apple at the beginning of the text", "id": 1},
            {"content": "some text before apple appears here later", "id": 2},
        ]
        results = await reranker.rerank(query, docs, top_k=2)
        # 文档 1 的 "apple" 出现更早, 应排前面
        assert results[0]["id"] == 1
        assert results[0]["rerank_score"] > results[1]["rerank_score"]

    @pytest.mark.asyncio
    async def test_preserves_original_fields(self, reranker):
        """重排后应保留原始文档字段"""
        results = await reranker.rerank("RAG", SAMPLE_DOCUMENTS, top_k=1)
        assert "content" in results[0]
        assert "document_id" in results[0]
        assert "chunk_id" in results[0]


# ============================================================
#  B. CrossEncoderReranker 测试
# ============================================================


class TestCrossEncoderReranker:
    """Cross-Encoder 重排器测试 (不加载真模型: 模型入口全部替换掉, 全程离线)"""

    def test_module_import(self):
        """模块可正常导入"""
        from app.processors.retrieval.reranker import (
            BaseReranker,
            CrossEncoderReranker,
        )

        assert issubclass(CrossEncoderReranker, BaseReranker)

    def test_init_defaults(self):
        """默认参数初始化"""
        from app.processors.retrieval.reranker import CrossEncoderReranker

        reranker = CrossEncoderReranker()
        assert reranker.model_name == "BAAI/bge-reranker-base"
        assert reranker.max_length == 512
        assert reranker.device == "cpu"
        assert reranker._model is None  # 懒加载
        assert reranker.using_fallback is False

    def test_init_custom(self):
        """自定义参数初始化"""
        from app.processors.retrieval.reranker import CrossEncoderReranker

        reranker = CrossEncoderReranker(
            model_name="BAAI/bge-reranker-large",
            max_length=256,
            device="cuda",
        )
        assert reranker.model_name == "BAAI/bge-reranker-large"
        assert reranker.max_length == 256
        assert reranker.device == "cuda"

    def test_no_heavy_import_until_model_is_needed(self):
        """import 模块 / 探测依赖 / 建实例, 都不会 import sentence-transformers 和 torch。

        import sentence_transformers 会把 torch、transformers 一起拉起来 (十几秒), 所以只有真的要
        加载模型时才做。放在子进程里验证: 本进程里别的用例可能早就把它们 import 进来了,
        在这里看 sys.modules 什么都证明不了。
        """
        import json
        import os

        probe = "\n".join(
            [
                "import json, sys",
                "import app.processors.retrieval.reranker as module",
                "installed = module.sentence_transformers_installed()",
                "made = module.RerankerFactory.create()",
                "module.CrossEncoderReranker()",
                "heavy = sorted(m for m in sys.modules if m.split('.')[0] in ('torch', 'sentence_transformers', 'transformers'))",
                "print(json.dumps({'installed': installed, 'created': type(made).__name__, 'heavy': heavy}))",
            ]
        )
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
        completed = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=_BACKEND_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )

        assert completed.returncode == 0, completed.stderr[-2000:]
        report = json.loads(completed.stdout.strip().splitlines()[-1])
        assert report["heavy"] == []
        # 工厂按「装没装」选实现, 这一步同样不需要 import 它
        expected = "CrossEncoderReranker" if report["installed"] else "KeywordReranker"
        assert report["created"] == expected

    @pytest.mark.asyncio
    async def test_empty_documents(self):
        """空文档列表返回空 (不去碰模型)"""
        from app.processors.retrieval.reranker import CrossEncoderReranker

        reranker = CrossEncoderReranker()
        results = await reranker.rerank("test", [], top_k=5)
        assert results == []
        assert reranker._model is None
        assert reranker.using_fallback is False

    @pytest.mark.asyncio
    async def test_fallback_to_keyword_when_lib_missing(self, monkeypatch):
        """没装 sentence-transformers: 不加载模型, 降级成关键词重排, 结果与 KeywordReranker 一致"""
        from app.processors.retrieval import reranker as reranker_module
        from app.processors.retrieval.reranker import CrossEncoderReranker, KeywordReranker, RerankerUnavailable

        load_attempts = []

        def _lib_missing():
            load_attempts.append(1)
            raise ImportError("No module named 'sentence_transformers'")

        monkeypatch.setattr(reranker_module, "_cross_encoder_class", _lib_missing)
        reranker = CrossEncoderReranker()

        results = await reranker.rerank("RAG检索", SAMPLE_DOCUMENTS, top_k=3)

        assert len(results) == 3
        assert results[0]["chunk_id"] == 101  # 文档 1 同时包含 RAG 和检索
        assert all(r["reranker"] == "keyword" for r in results), "降级结果要标 reranker=keyword, 方便排查"
        assert reranker.using_fallback is True
        assert reranker._model is None

        expected = await KeywordReranker().rerank("RAG检索", SAMPLE_DOCUMENTS, top_k=3)
        assert [(r["chunk_id"], r["rerank_score"]) for r in results] == [
            (r["chunk_id"], r["rerank_score"]) for r in expected
        ]

        # 已经知道不可用了: 之后的请求直接走降级, 不再重复尝试 (否则网络不通时每次都要等一轮超时)
        await reranker.rerank("RAG检索", SAMPLE_DOCUMENTS, top_k=3)
        assert len(load_attempts) == 1

        # 同步入口把原因抛给调用方 (异常类型是约定好的, 不是 ImportError)
        with pytest.raises(RerankerUnavailable, match="sentence-transformers not installed"):
            reranker._rerank_sync("query", SAMPLE_DOCUMENTS, top_k=3)

    @pytest.mark.asyncio
    async def test_fallback_when_model_fails_to_load(self, monkeypatch):
        """装了库但模型加载不了 (离线 / 模型名不存在 / 权重损坏): 同样降级, 原始原因保留在异常链上"""
        from app.processors.retrieval import reranker as reranker_module
        from app.processors.retrieval.reranker import CrossEncoderReranker, RerankerUnavailable

        load_attempts = []

        class _ModelThatCannotLoad:
            def __init__(self, model_name, max_length, device):
                load_attempts.append(model_name)
                raise OSError("local entry missing and network is unreachable")

        monkeypatch.setattr(reranker_module, "_cross_encoder_class", lambda: _ModelThatCannotLoad)
        reranker = CrossEncoderReranker(model_name="BAAI/bge-reranker-large", device="cpu")

        with pytest.raises(
            RerankerUnavailable, match="failed to load CrossEncoder model BAAI/bge-reranker-large"
        ) as exc_info:
            reranker._rerank_sync("query", SAMPLE_DOCUMENTS, top_k=3)
        assert isinstance(exc_info.value.__cause__, OSError)
        assert reranker.using_fallback is True

        results = await reranker.rerank("RAG检索", SAMPLE_DOCUMENTS, top_k=2)

        assert [r["reranker"] for r in results] == ["keyword", "keyword"]
        assert load_attempts == ["BAAI/bge-reranker-large"], "加载失败后不应该每个请求都再去试一次"

    def test_rerank_with_mock_model(self):
        """使用 mock 模型测试 CrossEncoder 精排逻辑"""
        from app.processors.retrieval.reranker import CrossEncoderReranker

        reranker = CrossEncoderReranker()

        # Mock 模型: 返回与文档顺序相反的分数 (最后一个文档最高分)
        class MockModel:
            def predict(self, pairs, show_progress_bar=False):
                # 返回 logit, 最后一个最高
                return [0.1 * i for i in range(len(pairs))]

        reranker._model = MockModel()

        results = reranker._rerank_sync("query", SAMPLE_DOCUMENTS, top_k=3)
        assert len(results) == 3
        # 最后一个文档 (index 4) 的 logit=0.4 最高
        assert results[0]["chunk_id"] == 105
        # rerank_score 是 sigmoid(0.4), 应在 0~1 之间
        assert 0 < results[0]["rerank_score"] < 1
        # rank 从 1 开始
        assert results[0]["rerank_rank"] == 1
        assert [r["rerank_rank"] for r in results] == [1, 2, 3]
        assert all(r["reranker"] == "cross-encoder" for r in results)
        assert reranker.using_fallback is False

    def test_rerank_sync_score_normalization(self):
        """sigmoid 归一化: logit → 0~1"""
        from app.processors.retrieval.reranker import CrossEncoderReranker

        reranker = CrossEncoderReranker()

        class MockModel:
            def predict(self, pairs, show_progress_bar=False):
                # 正 logit → score > 0.5, 负 logit → score < 0.5
                return [5.0, -5.0]

        reranker._model = MockModel()
        docs = [{"content": "doc1", "id": 1}, {"content": "doc2", "id": 2}]
        results = reranker._rerank_sync("q", docs, top_k=2)

        # logit=5.0 → sigmoid ≈ 0.993, logit=-5.0 → sigmoid ≈ 0.007
        assert [r["id"] for r in results] == [1, 2]
        assert results[0]["rerank_score"] > 0.9  # 高分在前
        assert results[1]["rerank_score"] < 0.1

    @pytest.mark.asyncio
    async def test_await_rerank_runs_model_off_the_event_loop(self):
        """await rerank(): 模型推理放到线程池里 (CPU 密集, 不能卡住事件循环), 结果与同步入口一致"""
        import threading

        from app.processors.retrieval.reranker import CrossEncoderReranker

        predict_threads = []

        class MockModel:
            def predict(self, pairs, show_progress_bar=False):
                predict_threads.append(threading.get_ident())
                return [0.1 * i for i in range(len(pairs))]

        reranker = CrossEncoderReranker()
        reranker._model = MockModel()
        original_documents = [dict(doc) for doc in SAMPLE_DOCUMENTS]

        results = await reranker.rerank("query", SAMPLE_DOCUMENTS, top_k=3)

        assert predict_threads, "模型根本没有被调用"
        assert all(thread != threading.get_ident() for thread in predict_threads), "推理跑在了事件循环所在的线程上"
        assert results == reranker._rerank_sync("query", SAMPLE_DOCUMENTS, top_k=3)
        assert original_documents == SAMPLE_DOCUMENTS, "重排不应该改动传入的文档 (分数写在返回的副本上)"


# ============================================================
#  C. RerankerFactory 测试
# ============================================================


class TestRerankerFactory:
    """Reranker 工厂测试"""

    def test_create_returns_reranker(self):
        """工厂方法返回 Reranker 实例"""
        from app.processors.retrieval.reranker import (
            BaseReranker,
            RerankerFactory,
        )

        reranker = RerankerFactory.create()
        assert isinstance(reranker, BaseReranker)

    @pytest.mark.parametrize("installed", [True, False])
    def test_create_picks_implementation_by_availability(self, monkeypatch, installed):
        """探测到 sentence-transformers → CrossEncoderReranker (参数原样传下去); 没装 → KeywordReranker"""
        from app.processors.retrieval import reranker as reranker_module
        from app.processors.retrieval.reranker import CrossEncoderReranker, KeywordReranker

        # 两个分支都要能跑到: 不能取决于「这台机器上装没装」
        monkeypatch.setattr(reranker_module, "sentence_transformers_installed", lambda: installed)

        reranker = reranker_module.RerankerFactory.create(model_name="BAAI/bge-reranker-large", device="cuda")

        if installed:
            assert type(reranker) is CrossEncoderReranker
            assert (reranker.model_name, reranker.device, reranker.max_length) == (
                "BAAI/bge-reranker-large",
                "cuda",
                512,
            )
            assert reranker._model is None  # 建实例不等于加载模型
        else:
            assert type(reranker) is KeywordReranker

    def test_get_reranker_singleton(self, monkeypatch):
        """get_reranker 返回全局单例 (之后再传别的参数也还是同一个实例); 单例不留给后面的用例"""
        from app.processors.retrieval import reranker as reranker_module

        monkeypatch.setattr(reranker_module, "_reranker", None)

        first = reranker_module.get_reranker()
        assert reranker_module.get_reranker(model_name="another-model", device="cuda") is first
        assert reranker_module.get_reranker() is first


# ============================================================
#  D. RecursiveCharacterChunker 测试
# ============================================================


def _squash(text: str) -> str:
    """去掉全部空白字符"""
    return "".join(text.split())


class TestRecursiveCharacterChunker:
    """递归字符分块器测试"""

    @pytest.fixture
    def chunker(self):
        from app.processors.document.chunker_factory import RecursiveCharacterChunker

        return RecursiveCharacterChunker(chunk_size=200, chunk_overlap=20)

    def test_basic_split(self, chunker):
        """基本分块: 文本被切分为多个 chunk"""
        long_text = "RAG系统。检索增强生成。" * 20  # 约 360 字符
        results = chunker.split(long_text)
        assert len(results) >= 2
        for r in results:
            assert r.content
            assert r.index >= 0
            assert r.metadata["strategy"] == "recursive"
        assert [r.index for r in results] == list(range(len(results)))

    def test_short_text_single_chunk(self, chunker):
        """短文本返回单个 chunk"""
        short_text = "这是一段短文本。"
        results = chunker.split(short_text)
        assert len(results) == 1
        assert results[0].content == short_text

    def test_empty_input(self, chunker):
        """空输入返回空列表"""
        assert chunker.split("") == []
        assert chunker.split("   ") == []
        assert chunker.split(None) == []

    def test_hard_split_respects_chunk_size(self):
        """没有任何分隔符的文本按长度硬切: 每块正好 chunk_size, 拼回去就是原文"""
        from app.processors.document.chunker_factory import RecursiveCharacterChunker

        chunker = RecursiveCharacterChunker(chunk_size=100, chunk_overlap=0)
        long_text = "a" * 500
        results = chunker.split(long_text)

        assert [len(r.content) for r in results] == [100, 100, 100, 100, 100]
        assert "".join(r.content for r in results) == long_text

    def test_overlap_between_chunks(self):
        """相邻 chunk 有 overlap: 后一块以前一块的最后 chunk_overlap 个字符开头; overlap=0 时没有"""
        from app.processors.document.chunker_factory import RecursiveCharacterChunker

        # 每句 7 个字符、没有空白; 长到能切出 2 块, 两块都不是会被并进上一块的小尾巴
        text = "段落一内容。段落二内容。段落三内容。段落四内容。" * 10
        with_overlap = RecursiveCharacterChunker(chunk_size=100, chunk_overlap=20).split(text)
        without_overlap = RecursiveCharacterChunker(chunk_size=100, chunk_overlap=0).split(text)

        assert len(with_overlap) == 2
        assert len(without_overlap) == 2
        first, second = with_overlap
        assert first.content == without_overlap[0].content
        assert second.content.startswith(first.content[-20:])
        assert len(second.content) == len(without_overlap[1].content) + 20
        assert not without_overlap[1].content.startswith(without_overlap[0].content[-20:])

    def test_separator_at_chunk_boundary_is_kept(self):
        """回归: 在分隔符处切开的两个 chunk, 中间那个分隔符不能丢。

        把各 chunk 拼回去应该得到原文 (不计重叠)。现在 _recursive_split 把 current 写进结果时没有带上
        它后面的 sep, 于是每个切分点少一个「。」(段落之间则是少一个空行), 之后 _merge_small_chunks
        再用空格把片段接起来 —— 入库的文本和原文对不上。
        """
        from app.processors.document.chunker_factory import RecursiveCharacterChunker

        text = "第一句内容。第二句内容。第三句内容。" * 5
        results = RecursiveCharacterChunker(chunk_size=50, chunk_overlap=0).split(text)

        assert len(results) >= 1
        joined = "".join(r.content for r in results)
        assert joined.count("。") == text.count("。")
        assert _squash(joined) == _squash(text)

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("这是第一个句子。这是第二个句子。这是第三个句子。" * 20, id="chinese"),
            pytest.param(
                "This is the first sentence. This is the second sentence. This is the third sentence. " * 10,
                id="english",
            ),
            pytest.param("RAG系统是 retrieval augmented generation 的缩写。它结合了检索和生成。", id="mixed"),
        ],
    )
    def test_chinese_english_and_mixed_text(self, chunker, text):
        """中文 / 英文 / 混合文本都能分块: 首尾和原文对得上, 相邻两块之间有 overlap"""
        results = chunker.split(text)

        assert results
        assert all(r.content for r in results)
        assert [r.index for r in results] == list(range(len(results)))
        assert results[0].content.startswith(text[:15])
        assert results[-1].content.endswith(text.rstrip()[-15:])
        for previous, current in zip(results, results[1:]):
            # 重叠的那一段不超过 chunk_overlap 个字符 (strip 之后可能略短)
            has_overlap = any(
                current.content.startswith(previous.content[-n:]) for n in range(1, chunker.chunk_overlap + 1)
            )
            assert has_overlap, "后一块应以前一块结尾的一段开头"

    def test_separators_priority(self):
        """分隔符优先级: \\n\\n 优先于更小的分隔符, 每个段落各成一块"""
        from app.processors.document.chunker_factory import RecursiveCharacterChunker

        chunker = RecursiveCharacterChunker(chunk_size=50, chunk_overlap=0)
        # 每段超过 50 字符 (总长超过 chunk_size 才会切分)
        p1 = "这是段落一的内容" + "测试数据" * 12  # >50 chars
        p2 = "这是段落二的内容" + "验证数据" * 12  # >50 chars
        results = chunker.split(p1 + "\n\n" + p2)

        # 应按 \n\n 切分为 2 个 chunk, 一段一块 (段内被硬切再用空格接回, 所以只比较非空白字符)
        assert len(results) == 2
        assert [_squash(r.content) for r in results] == [p1, p2]

    def test_min_chunk_size_merge(self):
        """过小的 chunk 会被合并"""
        from app.processors.document.chunker_factory import RecursiveCharacterChunker

        chunker = RecursiveCharacterChunker(chunk_size=300, chunk_overlap=0)
        # 多个小段落应合并为一个 chunk
        text = "短。短。短。短。短。"
        results = chunker.split(text)
        # 全部合并为 1 个 chunk (因为总长 < 300)
        assert len(results) == 1
        assert results[0].content == text

    def test_chunk_result_to_dict(self, chunker):
        """ChunkResult.to_dict() 返回正确结构"""
        results = chunker.split("测试文本内容。" * 5)
        d = results[0].to_dict()
        assert d == {
            "content": "测试文本内容。" * 5,
            "index": 0,
            "char_count": len("测试文本内容。" * 5),
            "metadata": {"strategy": "recursive"},
        }


# ============================================================
#  E. MarkdownStructureChunker 测试
# ============================================================


class TestMarkdownStructureChunker:
    """Markdown 结构分块器测试"""

    @pytest.fixture
    def chunker(self):
        from app.processors.document.chunker_factory import MarkdownStructureChunker

        return MarkdownStructureChunker(chunk_size=500, max_heading_level=3)

    def test_basic_markdown_split(self, chunker):
        """基本 Markdown 分块: 按标题分组"""
        results = chunker.split(MARKDOWN_TEXT)
        assert len(results) >= 3  # 至少 3 个 section

    def test_heading_in_metadata(self, chunker):
        """每个 chunk 的 metadata 包含标题信息"""
        results = chunker.split(MARKDOWN_TEXT)
        assert results
        for r in results:
            assert r.metadata["strategy"] == "markdown"
            assert r.metadata["heading"], "Markdown 分块的每个 chunk 都应记下它所属的标题"
            assert r.metadata["heading_level"] in (1, 2, 3)
        # 标题本身就是 chunk 正文的第一行
        for r in results:
            assert r.content.startswith(r.metadata["heading"])

    def test_code_block_preserved(self, chunker):
        """代码块应保留在分块中"""
        results = chunker.split(MARKDOWN_TEXT)
        all_content = " ".join(r.content for r in results)
        assert "def rag_pipeline" in all_content
        assert "return answer" in all_content
        # 整段代码落在同一个 chunk 里, 不会被从中间切开
        assert sum(1 for r in results if "def rag_pipeline" in r.content and "return answer" in r.content) == 1

    def test_non_markdown_fallback(self, chunker):
        """非 Markdown 文本降级到 semantic 分块"""
        plain = "这是一段纯文本内容, 没有任何 Markdown 格式标记。"
        results = chunker.split(plain)
        assert len(results) >= 1
        # 降级后 strategy 应为 semantic_fallback
        assert results[0].metadata["strategy"] == "semantic_fallback"

    def test_empty_input(self, chunker):
        """空输入"""
        assert chunker.split("") == []
        assert chunker.split("   ") == []

    def test_heading_level_filter(self):
        """max_heading_level 控制标题分组层级: 层级更深的标题不另起一段"""
        from app.processors.document.chunker_factory import MarkdownStructureChunker

        def headings(max_level):
            chunks = MarkdownStructureChunker(chunk_size=500, max_heading_level=max_level).split(MARKDOWN_TEXT)
            return [c.metadata["heading"] for c in chunks]

        # H3 标题 (向量检索 / 全文检索) 只有在允许到 3 级时才各成一段
        assert headings(2) == ["RAG 系统架构", "概述", "检索模块", "生成模块"]
        assert headings(3) == ["RAG 系统架构", "概述", "检索模块", "向量检索", "全文检索", "生成模块"]

        level2 = MarkdownStructureChunker(chunk_size=500, max_heading_level=2).split(MARKDOWN_TEXT)
        retrieval = next(c for c in level2 if c.metadata["heading"] == "检索模块")
        # 只到 2 级时, 两个 H3 小节 (Markdown 解析后标题不带 ### 前缀) 并进了「检索模块」这一段
        assert "向量检索" in retrieval.content
        assert "全文检索" in retrieval.content
        assert retrieval.metadata["heading_level"] == 2

        level3 = MarkdownStructureChunker(chunk_size=500, max_heading_level=3).split(MARKDOWN_TEXT)
        assert [c.metadata["heading_level"] for c in level3 if c.metadata["heading"] in ("向量检索", "全文检索")] == [
            3,
            3,
        ]

    def test_is_markdown_detection(self, chunker):
        """_is_markdown 正确检测"""
        assert chunker._is_markdown(MARKDOWN_TEXT) is True
        assert chunker._is_markdown("普通文本, 没有格式。") is False
        assert chunker._is_markdown("# 标题\n\n内容") is True

    def test_large_section_sub_split(self):
        """过大的 section 会被进一步切分: 每一小块都记着所属标题, sub_index 连续, 内容不丢"""
        from app.processors.document.chunker_factory import MarkdownStructureChunker

        heading = "# 标题"
        body = "这是一个很长的段落内容。" * 100
        chunker = MarkdownStructureChunker(chunk_size=200, max_heading_level=3)
        results = chunker.split(heading + "\n\n" + body)

        assert len(results) >= 2
        assert [r.metadata["sub_index"] for r in results] == list(range(len(results)))
        assert {r.metadata["heading"] for r in results} == {"标题"}
        assert {r.metadata["strategy"] for r in results} == {"markdown"}
        assert sum(len(r.content) for r in results) >= len(body)


# ============================================================
#  F. SemanticChunkerAdapter 测试
# ============================================================


class TestSemanticChunkerAdapter:
    """语义分块适配器测试"""

    @pytest.fixture
    def chunker(self):
        from app.processors.document.chunker_factory import SemanticChunkerAdapter

        return SemanticChunkerAdapter(chunk_size=300, chunk_overlap=30)

    def test_basic_split(self, chunker):
        """基本语义分块"""
        results = chunker.split(MARKDOWN_TEXT)
        assert len(results) >= 1
        for r in results:
            assert r.metadata["strategy"] == "semantic"

    def test_empty_input(self, chunker):
        """空输入"""
        assert chunker.split("") == []
        assert chunker.split(None) == []

    def test_plain_text(self, chunker):
        """纯文本分块"""
        results = chunker.split(PLAIN_TEXT)
        assert len(results) >= 1
        assert all(r.content for r in results)

    def test_chunk_index_sequential(self, chunker):
        """chunk index 从 0 递增"""
        results = chunker.split(MARKDOWN_TEXT)
        for i, r in enumerate(results):
            assert r.index == i


# ============================================================
#  G. ChunkerFactory 测试
# ============================================================


class TestChunkerFactory:
    """分块器工厂 + 策略检测测试"""

    def test_create_recursive(self):
        """创建递归分块器"""
        from app.processors.document.chunker_factory import (
            ChunkerFactory,
            RecursiveCharacterChunker,
        )

        chunker = ChunkerFactory.create("recursive", chunk_size=200)
        assert isinstance(chunker, RecursiveCharacterChunker)

    def test_create_semantic(self):
        """创建语义分块器"""
        from app.processors.document.chunker_factory import (
            ChunkerFactory,
            SemanticChunkerAdapter,
        )

        chunker = ChunkerFactory.create("semantic")
        assert isinstance(chunker, SemanticChunkerAdapter)

    def test_create_markdown(self):
        """创建 Markdown 分块器"""
        from app.processors.document.chunker_factory import (
            ChunkerFactory,
            MarkdownStructureChunker,
        )

        chunker = ChunkerFactory.create("markdown")
        assert isinstance(chunker, MarkdownStructureChunker)

    def test_create_unknown_strategy(self):
        """未知策略应报错"""
        from app.processors.document.chunker_factory import ChunkerFactory

        with pytest.raises(ValueError, match="未知分块策略"):
            ChunkerFactory.create("nonexistent")

    def test_create_with_custom_params(self):
        """自定义参数传递"""
        from app.processors.document.chunker_factory import (
            ChunkerFactory,
            RecursiveCharacterChunker,
        )

        chunker = ChunkerFactory.create(
            "recursive",
            chunk_size=100,
            chunk_overlap=10,
        )
        assert isinstance(chunker, RecursiveCharacterChunker)
        assert chunker.chunk_size == 100
        assert chunker.chunk_overlap == 10

    # --- 策略检测 ---

    def test_detect_markdown(self):
        """检测 Markdown 文本"""
        from app.processors.document.chunker_factory import ChunkerFactory

        assert ChunkerFactory.detect_strategy(MARKDOWN_TEXT) == "markdown"

    def test_detect_semantic(self):
        """检测结构化文本 (多段落)"""
        from app.processors.document.chunker_factory import ChunkerFactory

        text = "段落一\n\n段落二\n\n段落三\n\n段落四"
        assert ChunkerFactory.detect_strategy(text) == "semantic"

    def test_detect_recursive(self):
        """检测纯文本"""
        from app.processors.document.chunker_factory import ChunkerFactory

        text = "这是一段没有格式的纯文本内容"
        assert ChunkerFactory.detect_strategy(text) == "recursive"

    def test_detect_empty(self):
        """空文本默认 recursive"""
        from app.processors.document.chunker_factory import ChunkerFactory

        assert ChunkerFactory.detect_strategy("") == "recursive"
        assert ChunkerFactory.detect_strategy(None) == "recursive"

    def test_detect_markdown_with_code(self):
        """检测含代码块的 Markdown"""
        from app.processors.document.chunker_factory import ChunkerFactory

        text = "# 标题\n\n```python\ncode\n```\n\n正文"
        assert ChunkerFactory.detect_strategy(text) == "markdown"


# ============================================================
#  H. 集成场景: Reranker + Chunker 协作
# ============================================================


class TestRerankerChunkerIntegration:
    """Reranker + Chunker 协作测试"""

    @pytest.mark.asyncio
    async def test_chunk_then_rerank(self):
        """先分块再重排的完整流程: 分出来的块按查询关键词重排, 名次从 1 连续编号"""
        from app.processors.document.chunker_factory import ChunkerFactory
        from app.processors.retrieval.reranker import KeywordReranker

        # 1. 分块
        chunker = ChunkerFactory.create("recursive", chunk_size=100, chunk_overlap=10)
        chunks = chunker.split(PLAIN_TEXT)
        assert len(chunks) == 2
        assert chunks[1].content.startswith(chunks[0].content[-10:]), "第二块应带着 10 个字符的重叠"

        # 2. 转为文档列表
        docs = [{"content": c.content, "chunk_index": c.index} for c in chunks]

        # 3. 重排
        reranker = KeywordReranker()
        results = await reranker.rerank("RAG检索生成", docs, top_k=3)

        # 第一块同时提到 RAG、检索、生成, 排在前面
        assert [(r["chunk_index"], r["rerank_rank"]) for r in results] == [(0, 1), (1, 2)]
        scores = [r["rerank_score"] for r in results]
        assert scores == sorted(scores, reverse=True)
        assert all(0.0 <= s <= 1.0 for s in scores)
        assert "RAG" in results[0]["content"] and "生成" in results[0]["content"]

    @pytest.mark.asyncio
    async def test_markdown_chunk_then_rerank(self):
        """Markdown 分块后重排: 查询里的词同时出现在标题和正文里的那一块排第一, 重排只换顺序不丢块"""
        from app.processors.document.chunker_factory import ChunkerFactory
        from app.processors.retrieval.reranker import KeywordReranker

        chunker = ChunkerFactory.create("markdown")
        chunks = chunker.split(MARKDOWN_TEXT)
        docs = [{"content": c.content, "heading": c.metadata.get("heading", "")} for c in chunks]
        assert len(docs) == 6

        reranker = KeywordReranker()
        results = await reranker.rerank("检索模块向量搜索", docs, top_k=5)

        assert results[0]["heading"] == "检索模块"
        assert [r["rerank_rank"] for r in results] == [1, 2, 3, 4, 5]
        scores = [r["rerank_score"] for r in results]
        assert scores == sorted(scores, reverse=True)
        # top_k=5 截掉的是只有一个标题、「RAG 系统架构」那一块 (和查询没有任何重叠)
        assert {r["heading"] for r in results} == {"检索模块", "向量检索", "生成模块", "概述", "全文检索"}

        everything = await reranker.rerank("检索模块向量搜索", docs, top_k=len(docs))
        assert [r["heading"] for r in everything][-1] == "RAG 系统架构"
        assert everything[-1]["rerank_score"] == 0.0

    @pytest.mark.asyncio
    async def test_auto_detect_chunk_then_rerank(self):
        """自动检测策略 → 分块 → 重排"""
        from app.processors.document.chunker_factory import ChunkerFactory, MarkdownStructureChunker
        from app.processors.retrieval.reranker import KeywordReranker

        # 自动检测策略
        strategy = ChunkerFactory.detect_strategy(MARKDOWN_TEXT)
        assert strategy == "markdown"

        # 用检测到的策略分块
        chunker = ChunkerFactory.create(strategy, chunk_size=300)
        assert isinstance(chunker, MarkdownStructureChunker)
        chunks = chunker.split(MARKDOWN_TEXT)
        assert all(c.metadata["strategy"] == "markdown" for c in chunks)
        docs = [{"content": c.content} for c in chunks]

        # 重排
        reranker = KeywordReranker()
        results = await reranker.rerank("RAG系统架构模块", docs, top_k=3)

        assert [r["rerank_rank"] for r in results] == [1, 2, 3]
        # 查询里的 RAG / 系统 / 架构 都在第一个标题里
        assert results[0]["content"].startswith("RAG 系统架构")

    @pytest.mark.asyncio
    async def test_rerank_preserves_chunk_metadata(self):
        """重排后 chunk 的 metadata 字段保留"""
        from app.processors.document.chunker_factory import ChunkerFactory
        from app.processors.retrieval.reranker import KeywordReranker

        chunker = ChunkerFactory.create("markdown")
        chunks = chunker.split(MARKDOWN_TEXT)
        docs = [{"content": c.content, "index": c.index, "heading": c.metadata.get("heading", "")} for c in chunks]

        reranker = KeywordReranker()
        results = await reranker.rerank("检索", docs, top_k=3)

        for r in results:
            assert "content" in r
            assert "index" in r
            assert "heading" in r
            assert "rerank_score" in r
            assert "rerank_rank" in r
