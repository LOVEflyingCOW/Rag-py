"""Golden Set · RAG 链路 Snapshot 回归（M4 重写: snapshot 来自数据库里的 chunks，没有 VectorStoreManager）

## 测什么
    query → RetrievalService.search（向量 + BM25，RRF 融合）→ RAGPipeline.answer（上下文组装 + Mock LLM）
    整条链路的输出固定成 tests/snapshots/golden_rag_snapshot.json:
    分块 / embedding / 融合 / 排序 / 上下文模板 / 引用格式任何一环变了，snapshot 不匹配 → FAIL。
    语料和期望在 golden_dataset.yaml（6 篇文档 + 8 条查询），入库走真实链路，向量写进 chunks.embedding。

## 每次运行都要成立的断言（回归守卫）
    - 入库: 6 篇文档全部 processed，每篇恰好 1 个 chunk，chunk 正文和语料逐字相同，
      chunks.embedding 就是当前 embedding 对这段正文的输出，知识库上的文档 / 分块计数和行数一致
    - 有期望的查询（参数化）: 至少 1 条结果；期望文档都在 top-k 里（数据集给了顺序就按顺序）
    - 所有查询（参数化）: 结果和回答自洽 —— 有结果就是 Mock LLM 作答，没结果就是幻觉抑制拒答，
      而且 RAGPipeline 拿到的和直接调 RetrievalService 的一致
    - 确定性: 同一个库连跑两遍、重新建一个库再跑一遍，结果全精度一致
    - snapshot 和已提交的基线一致

## 怎么跑
    cd backend
    python -m pytest tests/golden                              # 日常回归，和已提交的基线比对
    python -m pytest tests/golden --update-golden-snapshots    # 改动是预期的 → 重新生成基线（跳过比对）

## 确定性从哪来
    - 向量: 应用自己的 hash provider（字符 3-gram 哈希，不联网）；入库和检索用同一个 get_embedding_service()
    - LLM: MockLLMProvider（规则生成，不联网）
    - 分块参数（策略 / chunk_size / chunk_overlap）、上下文长度、重排开关来自 golden_dataset.yaml 的 config，
      显式传进去或用 monkeypatch 钉死，不读 .env —— 换台机器、换套环境变量结果一样
    - snapshot 里只有文件名、查询文本和 round 过的分数: 没有时间戳，没有自增 id

## fixture 作用域与隔离: 每个用例自己建库（function 级），不用 module 级
    test-platform 的 _isolate_rows（autouse，function 级）在每个用例结束后清空全部业务表，
    所以 module 级的「只建一次库」fixture 活不到第二个用例。两条路:
      a) 每个 function 级 fixture 各自建库 —— 语料只有 6 篇短文，建一次库约 200ms；
      b) 在 golden 目录自己的 conftest.py 里把 _isolate_rows 覆盖成空操作，再自己负责清理。
    选 a): 不动平台的隔离机制，用例之间天然独立（pytest-randomly 任意顺序都能跑），
    也没有 async fixture 跨事件循环的问题；代价是重复建库，
    整个目录跑完 11~13 秒，换来最简单、最不容易出错的结构。

## 相关性规则: 用应用的真实默认值，不钉死
    检索时传 min_score=None，走 settings.RAG_MIN_SCORE；关键词覆盖率下限走 settings.RAG_KEYWORD_MIN_COVERAGE。
    这两个值故意不固定也不 monkeypatch —— snapshot 守的是用户实际拿到的结果，阈值或相关性规则一变，
    snapshot 就不匹配。实际生效的值记在 snapshot 的 meta.retrieval 里，换了环境变量 / .env 一眼能看出来。
    （重写时 backend/.env 的 RAG_MIN_SCORE=0.35 和代码默认值一样；RAG_KEYWORD_MIN_COVERAGE 默认 0.5。）

    在这个规则下的实测（M4 重写时）: hash 向量的余弦最高只有 0.196，达不到 0.35，
    片段全靠词面覆盖率（lexical_coverage >= 0.5）留下来。6 条查询的期望文档覆盖率在 0.50~0.90，满足;
    其中「什么是RAG系统」正好是 0.50，卡在下限上 —— 覆盖率下限或 lexical_coverage 稍微收紧它就会掉出去
    （到时 test_g3 和 snapshot 都会报出来）。
    「如何优化FastAPI的响应速度」是语义改写（文档说的是性能优化，没有「响应速度」），覆盖率 0.30，
    期望文档被过滤掉 —— 数据集里标了 requires_real_embedding，报告成 xfail(strict=True)。
    没有期望的模糊查询（知识库里本来就没有相关内容）检索不到、被拒答是正确行为，只要求结果自洽。
"""

from __future__ import annotations

import copy

from pathlib import Path
from typing import Any, Dict, List

import pytest

from sqlalchemy import func, select

from app.core.config import settings
from app.models.entities.document import Document
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors.embedding.embedding_service import get_embedding_service
from app.services import ingestion
from app.services.chat_service import REJECT_TEXT
from app.services.retrieval_service import RetrievedHit
from app.services.vector_index import VectorIndex
from tests.golden import snapshot_utils
from tests.golden.golden_dataset import (
    GOLDEN_CONFIG,
    GOLDEN_DOCUMENT_BY_FILENAME,
    GOLDEN_DOCUMENTS,
    GOLDEN_QUERIES,
    expected_filenames,
    load_golden_dataset,
)
from tests.golden.golden_runner import (
    CaseMeasurement,
    GoldenKb,
    build_golden_kb,
    fetch_chunks,
    hit_record,
    measure_all,
    measure_case,
    snapshot_queries,
)


pytestmark = pytest.mark.golden

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_SNAPSHOT_FILE = _BACKEND_ROOT / "tests" / "snapshots" / GOLDEN_CONFIG["snapshot_file_name"]
_SNAPSHOT_VERSION = "2.1"
_XFAIL_REASON = (
    "golden_dataset.yaml 把这条查询标成 requires_real_embedding: 它是语义改写（查询里的词在期望文档里"
    "没有原样出现），开发用的 hash 哈希向量又没有语义 —— 在应用默认的相关性规则下"
    "（余弦 >= RAG_MIN_SCORE 或 词面覆盖率 >= RAG_KEYWORD_MIN_COVERAGE）期望文档被过滤掉。"
    "需要真实的 embedding 模型才能满足；满足后这条会 XPASS(strict) 报失败，提醒把标记从 YAML 里去掉"
)


def _relevance_settings() -> Dict[str, float]:
    """本次运行实际生效的相关性参数（来自 settings，测试不钉死）

    和 RetrievalService._threshold(None) 取的是同一个值; 写进 snapshot 的 meta.retrieval，
    也用在断言信息里 —— 换了环境变量 / .env，diff 里先看到的是这两个数。
    """
    return {
        "min_score": settings.min_score_for(GOLDEN_CONFIG["embedding_provider"]),
        "min_keyword_coverage": float(settings.RAG_KEYWORD_MIN_COVERAGE),
    }


# ============================================================
#  参数化: 每条查询一个用例
# ============================================================
def _case_id(index: int, case: Dict[str, Any]) -> str:
    """用例 id 用 ASCII: pytest 默认把非 ASCII 的 id 显示成 \\uXXXX，失败汇总里认不出是哪条查询"""
    return "q%d-%s" % (index, "+".join(expected_filenames(case)) or "no-expectation")


def _case_param(index: int, case: Dict[str, Any], *, expectation_is_xfail: bool):
    """一条查询 → 一个参数化条目

    expectation_is_xfail=True: 数据集里标了 requires_real_embedding 的查询带 xfail(strict=True)。
    只给「期望文档在 top-k」这条断言用 —— 标记的意思是「期望满足不了」, 和「结果自洽」无关:
    自洽断言 (test_g6) 对标了的查询同样必须通过, 所以那边用不带标记的条目。
    (曾经两边共用同一份带标记的条目, 自洽断言因为本来就能通过而报 XPASS(strict) —— strict 当场把这个
    接线错误暴露了出来。)

    strict: 换上真实 embedding 后这条查询若能满足，XPASS 也会报失败，提醒把标记从 YAML 里去掉；
    没标的查询必须通过，不能靠标记掩盖回归。
    """
    marks = []
    if expectation_is_xfail and case.get("requires_real_embedding"):
        marks.append(pytest.mark.xfail(strict=True, reason=_XFAIL_REASON))
    return pytest.param(case, id=_case_id(index, case), marks=marks)


_INDEXED_CASES = list(enumerate(GOLDEN_QUERIES, start=1))
# 全部查询, 不带任何标记 (结果自洽断言用)
ALL_CASES = [_case_param(index, case, expectation_is_xfail=False) for index, case in _INDEXED_CASES]
# 有期望的查询 (expected_top_filename 不为 null): 召回断言只对它们有意义; 标了的查询是 xfail
EXPECTED_CASES = [
    _case_param(index, case, expectation_is_xfail=True) for index, case in _INDEXED_CASES if expected_filenames(case)
]


# ============================================================
#  Fixture (全部 function 级: 每个用例自己建库，见模块 docstring)
# ============================================================
@pytest.fixture(autouse=True)
def golden_settings(monkeypatch) -> None:
    """钉死三个不经过参数暴露、但入库 / 组装上下文 / 重排内部会读的全局配置（否则跟着 .env 走）

    相关性规则（RAG_MIN_SCORE / RAG_KEYWORD_MIN_COVERAGE）故意不在这里钉死 —— 见模块 docstring。
    """
    # 分块策略 (ingestion.process_document 读)
    monkeypatch.setattr(settings, "CHUNKING_STRATEGY", GOLDEN_CONFIG["chunking_strategy"])
    # 上下文长度上限 (RAGPipeline.build_context 读)
    monkeypatch.setattr(settings, "RAG_MAX_CONTEXT_CHARS", GOLDEN_CONFIG["rag_max_context_chars"])
    # 重排需要下载模型; 这里关掉, 走的是「向量 + BM25 融合」这条默认路径
    monkeypatch.setattr(settings, "RAG_RERANK_ENABLED", False)


@pytest.fixture
def golden_embedding():
    """入库和检索共用的 embedding 服务; 必须就是 config 里写的那个 provider"""
    embedding = get_embedding_service()
    assert embedding.provider_name == GOLDEN_CONFIG["embedding_provider"], (
        "golden snapshot 只在 %r 下有效，但 get_embedding_service() 现在是 %r。"
        "检查 EMBEDDING_API_URL / EMBEDDING_* 是不是被环境变量或 .env 改过"
        % (GOLDEN_CONFIG["embedding_provider"], embedding.provider_name)
    )
    assert embedding.dim == GOLDEN_CONFIG["embedding_dim"], "golden snapshot 要求 %d 维向量，现在是 %d 维" % (
        GOLDEN_CONFIG["embedding_dim"],
        embedding.dim,
    )
    return embedding


@pytest.fixture
async def golden_kb(db_session, test_user, golden_embedding) -> GoldenKb:
    """建一个 golden 知识库 (test_user 所有)，语料走真实入库链路写进数据库"""
    return await build_golden_kb(db_session, test_user.id)


def _render_hits(record: Dict[str, Any]) -> str:
    """断言信息里列出检索结果 (keyword = 词面覆盖率, 默认规则下片段能不能留下来主要看它)"""
    if not record["hits"]:
        return "  (没有检索结果)"
    return "\n".join(
        "  %d. %s (final=%.4f, vector=%.4f, keyword=%.2f, bm25=%.4f)"
        % (
            hit["rank"],
            hit["filename"],
            hit["final_score"],
            hit["vector_score"],
            hit["keyword_score"],
            hit["bm25_score"],
        )
        for hit in record["hits"]
    )


# ============================================================
#  g2 · 入库: 文档 / chunk 数量和内容都对得上
# ============================================================
async def test_g2_golden_kb_built_with_expected_counts(db_session, golden_kb, golden_embedding):
    """语料入库后: 文档数 / chunk 数符合预期，chunk 正文和向量就是当前算法对语料的输出

    行数直接数 documents / chunks —— 检索读的就是这些行; 再核对知识库上的两个计数列
    （入库时按实际数据重算）和行数一致。
    """
    # 期望「每篇恰好 1 个 chunk」的前提: 正文短于 chunk_size 且没有空行 (按空行切段落)
    for spec in GOLDEN_DOCUMENTS:
        content = spec["content"]
        assert "\n\n" not in content and len(content) <= golden_kb.chunk_size, (
            "golden 文档 %s 有 %d 个字符或有空行，不再满足「短于 chunk_size 的单段文本 → 1 个 chunk」的前提，"
            "需要同步更新这里的分块期望" % (spec["filename"], len(content))
        )

    rows = await fetch_chunks(db_session, golden_kb.kb_id)
    assert len(rows) == len(GOLDEN_DOCUMENTS), "chunk 总数不对: 期望每篇文档 1 个 chunk 共 %d 个，实际 %d 个" % (
        len(GOLDEN_DOCUMENTS),
        len(rows),
    )
    assert sorted(doc.filename for doc, _chunk in rows) == sorted(GOLDEN_DOCUMENT_BY_FILENAME), (
        "入库的文档和语料对不上: %s" % sorted(doc.filename for doc, _chunk in rows)
    )

    for doc, chunk in rows:
        spec = GOLDEN_DOCUMENT_BY_FILENAME[doc.filename]
        context = "golden 文档 %s" % doc.filename
        assert doc.status == ingestion.STATUS_PROCESSED, "%s status=%s error=%s" % (
            context,
            doc.status,
            doc.error_message,
        )
        assert doc.error_message is None, "%s error_message=%r" % (context, doc.error_message)
        assert doc.total_chunks == 1, "%s total_chunks=%s" % (context, doc.total_chunks)
        assert chunk.chunk_index == 0, "%s chunk_index=%s" % (context, chunk.chunk_index)
        assert chunk.content == spec["content"], "%s 的 chunk 正文和语料不逐字相同"
        # PostgreSQL 的 pgvector 列是 float32: 存回去再读出来, 第 7 位有效数字之后会有舍入差异
        stored = [float(value) for value in chunk.embedding]
        expected = [float(value) for value in golden_embedding.encode_single(spec["content"])]
        assert len(stored) == len(expected) and all(
            abs(a - b) <= 1e-6 * max(1.0, abs(b)) for a, b in zip(stored, expected)
        ), "%s 的 chunks.embedding 不是当前 embedding (%s) 对这段正文的输出" % (context, golden_embedding.provider_name)

    # 6 个 chunk 都带向量: 检索前不需要补算 (ensure_indexed 没有东西可补)
    index_status = await VectorIndex(db_session, golden_embedding).status(golden_kb.kb_id)
    assert index_status["total_chunks"] == index_status["indexed_chunks"] == len(GOLDEN_DOCUMENTS), index_status
    assert index_status["missing_chunks"] == 0, index_status

    document_count = (
        await db_session.execute(select(func.count(Document.id)).where(Document.knowledge_base_id == golden_kb.kb_id))
    ).scalar()
    assert document_count == len(GOLDEN_DOCUMENTS), "知识库里的文档数不对: %s" % document_count

    # 知识库上的计数列和行数一致 (入库时逐篇重算; 重算前不 flush 的话分块数会永远慢一个文档)
    kb_row = await db_session.get(KnowledgeBase, golden_kb.kb_id)
    await db_session.refresh(kb_row)
    assert kb_row.total_documents == document_count, "kb.total_documents=%s，但知识库里有 %s 篇文档" % (
        kb_row.total_documents,
        document_count,
    )
    assert kb_row.total_chunks == len(rows), "kb.total_chunks=%s，但知识库里有 %s 个 chunk" % (
        kb_row.total_chunks,
        len(rows),
    )


# ============================================================
#  g3 · 有期望的查询: 期望文档都在 top-k (参数化; requires_real_embedding → xfail)
# ============================================================
@pytest.mark.parametrize("case", EXPECTED_CASES)
async def test_g3_expected_documents_in_topk(db_session, golden_kb, golden_embedding, mock_llm_provider, case):
    """有期望的查询: 至少 1 条结果，期望文档都在 top-k 里（数据集给了顺序就按顺序）

    断言「期望文档出现在 top-k」而不是「top-1 必须是它」: hash 向量没有语义，名次靠 BM25 和
    RRF 融合撑着，名次抖动不一定代表检索坏了；但期望文档掉出 top-k 一定是问题。
    严格的顺序和分数由 snapshot 比对（test_g5）守住。
    在应用默认的相关性规则下满足不了的查询，数据集里标 requires_real_embedding → xfail(strict=True)。
    """
    measurement = await measure_case(db_session, golden_kb, case, embedding=golden_embedding, llm=mock_llm_provider)
    label = "[%s] %s" % (case["description"], case["query"])

    # RAGPipeline.answer 不抛异常, 失败落在 success / error 上 —— 先确认链路真的跑通了
    assert measurement.success, "%s RAGPipeline 执行失败: %s" % (label, measurement.error)

    # 至少 1 条结果: 相关性规则把这条查询的候选全滤掉了 = 期望文档不可能出现在 top-k
    hits = measurement.hits
    assert hits, "%s 在应用默认相关性规则下（%s）检索结果为空" % (label, _relevance_settings())

    filenames = measurement.filenames
    expected = expected_filenames(case)
    missed = [name for name in expected if name not in filenames]
    assert not missed, "%s top-%d 里没有期望文档 %s（%s）\n检索结果:\n%s" % (
        label,
        GOLDEN_CONFIG["rag_top_k"],
        missed,
        _relevance_settings(),
        _render_hits(measurement.record),
    )

    # 数据集给了顺序: 期望文档按这个先后出现
    order = case.get("expected_order") or []
    positions = [filenames.index(name) for name in order]
    assert positions == sorted(positions), "%s 期望文档的顺序不对，期望 %s，实际 %s" % (label, order, filenames)


# ============================================================
#  g6 · 所有查询: 结果和回答自洽 (参数化覆盖全部用例)
# ============================================================
@pytest.mark.parametrize("case", ALL_CASES)
async def test_g6_query_outcome_is_coherent(db_session, golden_kb, golden_embedding, mock_llm_provider, case):
    """每条查询: 检索结果形状正确; RAGPipeline 拿到的和直接调 RetrievalService 一致;
    有结果 → Mock LLM 作答、没被幻觉抑制拒答; 没结果 → 幻觉抑制 (L1) 拒答，不调用 LLM。

    这里不断言「必须有结果」: 在应用默认的相关性规则下，知识库里确实没有相关内容的查询
    （比如没有期望的模糊查询）检索不到是正确行为。「有期望的查询必须有结果」由 test_g3 负责。
    """
    measurement = await measure_case(db_session, golden_kb, case, embedding=golden_embedding, llm=mock_llm_provider)
    label = "[%s] %s" % (case["description"], case["query"])

    assert measurement.success, "%s RAGPipeline 执行失败: %s" % (label, measurement.error)

    hits = measurement.hits
    assert [hit.rank for hit in hits] == list(range(1, len(hits) + 1)), "%s 名次不是 1..n: %s" % (
        label,
        [hit.rank for hit in hits],
    )
    assert all(hit.search_type == "hybrid" for hit in hits), "%s 走的不是混合检索: %s" % (
        label,
        [hit.search_type for hit in hits],
    )
    filenames = measurement.filenames
    assert len(filenames) <= GOLDEN_CONFIG["rag_top_k"], "%s 返回 %d 条，超过 top_k=%d" % (
        label,
        len(filenames),
        GOLDEN_CONFIG["rag_top_k"],
    )
    # 每篇文档只有 1 个 chunk, 同一篇文档不该出现两次
    assert len(set(filenames)) == len(filenames), "%s 同一篇文档出现了多次: %s" % (label, filenames)

    # 两条调用路径一致: RAGPipeline 内部自己检索，拿到的必须和直接调 RetrievalService 相同
    assert measurement.record["answer"]["filenames"] == filenames, (
        "%s RAGPipeline 检索到的 (%s) 和 RetrievalService.search (%s) 不一致"
        % (label, measurement.record["answer"]["filenames"], filenames)
    )

    if hits:
        # 有检索结果: 不能被幻觉抑制 (L1) 拒答, 回答必须来自 Mock LLM 且不为空
        assert not measurement.refused, "%s 有检索结果却被幻觉抑制拒答了" % label
        assert measurement.model == "mock-llm", "%s 回答不是 MockLLMProvider 生成的: model=%r" % (
            label,
            measurement.model,
        )
        assert measurement.answer_text, "%s 回答是空的" % label
    else:
        # 没有检索结果: 必须走 L1 拒答 (不调用 LLM), 固定话术 + 固定 model 名
        assert measurement.refused, "%s 没有检索结果，却没有走幻觉抑制拒答 (model=%r)" % (
            label,
            measurement.model,
        )
        assert measurement.model == "hallucination-filter", "%s 拒答时的 model 应该是 hallucination-filter，实际 %r" % (
            label,
            measurement.model,
        )
        assert measurement.answer_text == REJECT_TEXT, "%s 拒答话术不对: %r" % (label, measurement.answer_text)


# ============================================================
#  g4 · 确定性: 同一个库连跑两遍 + 重新建库再跑一遍
# ============================================================
async def test_g4_deterministic_repeat(db_session, test_user, golden_kb, golden_embedding, mock_llm_provider):
    """三次测量结果必须全精度一致 —— snapshot 比对才有意义。

    1) 同一个库连跑两遍（第二次命中进程内的向量 / BM25 缓存）
    2) 重新建一个库再跑一遍: chunk id 完全不同，结果不能因此变化（snapshot 里不放 id 的前提）
    """

    async def run(kb: GoldenKb) -> Dict[str, tuple]:
        measurements = await measure_all(db_session, kb, embedding=golden_embedding, llm=mock_llm_provider)
        return {measurement.case["query"]: measurement.raw_signature() for measurement in measurements}

    def differing(left: Dict[str, tuple], right: Dict[str, tuple]) -> List[str]:
        return [query for query in sorted(set(left) | set(right)) if left.get(query) != right.get(query)]

    first = await run(golden_kb)
    second = await run(golden_kb)
    assert not differing(first, second), "同一个知识库连跑两遍，这些查询的结果不一致: %s" % differing(first, second)

    rebuilt = await build_golden_kb(db_session, test_user.id, name="golden-set-rebuilt")
    assert rebuilt.kb_id != golden_kb.kb_id
    third = await run(rebuilt)
    assert not differing(first, third), "重新建库后（chunk id 不同）这些查询的结果变了，结果不该依赖自增 id: %s" % (
        differing(first, third)
    )


# ============================================================
#  g5 · snapshot 和基线比对（核心回归断言）
# ============================================================
def _snapshot_payload(kb: GoldenKb, measurements: List[CaseMeasurement]) -> Dict[str, Any]:
    """snapshot 文件的内容: meta 记录生成条件，queries 是测量结果（key 是查询文本）"""
    relevance = _relevance_settings()
    return {
        "meta": {
            "version": _SNAPSHOT_VERSION,
            "note": "Golden Set RAG snapshot（chunks.embedding + RetrievalService + RAGPipeline / Mock LLM）。"
            "改动是预期的就用 pytest tests/golden --update-golden-snapshots 重新生成。",
            "embedding_provider": GOLDEN_CONFIG["embedding_provider"],
            "embedding_dim": GOLDEN_CONFIG["embedding_dim"],
            "llm_provider": "mock",
            "retrieval": {
                "mode": "hybrid (vector + BM25, RRF fusion)",
                "top_k": GOLDEN_CONFIG["rag_top_k"],
                # 相关性规则: 余弦 >= min_score 或 词面覆盖率 >= min_keyword_coverage。
                # 两个值来自应用配置 (settings), 测试不钉死 —— 换了环境变量 / .env, diff 里先变的是它们
                "min_score": relevance["min_score"],
                "min_keyword_coverage": relevance["min_keyword_coverage"],
            },
            "ingestion": {
                "chunking_strategy": GOLDEN_CONFIG["chunking_strategy"],
                "chunk_size": kb.chunk_size,
                "chunk_overlap": kb.chunk_overlap,
            },
            "max_context_chars": GOLDEN_CONFIG["rag_max_context_chars"],
            "document_count": len(kb.documents),
            "chunk_count": sum(doc.total_chunks for doc in kb.documents.values()),
            "query_count": len(measurements),
        },
        "queries": snapshot_queries(measurements),
    }


async def test_g5_snapshot_matches_baseline(request, db_session, golden_kb, golden_embedding, mock_llm_provider):
    """当前链路输出和 tests/snapshots/golden_rag_snapshot.json 比对。

    - 带 --update-golden-snapshots: 重新生成基线并 skip（不比对）
    - 不带: 和已提交的基线比对，不一致 → FAIL，并给出逐行 diff; 基线文件不存在也算失败
      （不在普通运行里悄悄生成基线）
    """
    measurements = await measure_all(db_session, golden_kb, embedding=golden_embedding, llm=mock_llm_provider)
    # answer() 不抛异常, 失败落在 success / error 上: 链路没跑通的测量结果不能写进基线
    failed = [(m.case["query"], m.error) for m in measurements if not m.success]
    assert not failed, "RAGPipeline 执行失败，测量结果不可信: %r" % (failed,)
    payload = _snapshot_payload(golden_kb, measurements)

    if request.config.getoption("--update-golden-snapshots"):
        snapshot_utils.save_snapshot(_SNAPSHOT_FILE, payload)
        pytest.skip(
            "[Golden Snapshot] 基线已重新生成: %s\n  hash: %s\n  不带 --update-golden-snapshots 重跑即可比对基线"
            % (_SNAPSHOT_FILE, snapshot_utils.compute_hash(payload["queries"]))
        )

    assert _SNAPSHOT_FILE.is_file(), (
        "找不到 snapshot 基线 %s\n先生成并提交: pytest tests/golden --update-golden-snapshots" % _SNAPSHOT_FILE
    )
    baseline = snapshot_utils.load_snapshot(_SNAPSHOT_FILE)
    if baseline != payload:
        pytest.fail(
            "Golden Set snapshot 和基线不一致!\n"
            "  snapshot hash: %s\n"
            "  actual   hash: %s\n"
            "  file: %s\n\n%s\n\n"
            "如果改动是预期的，重新生成并提交基线:\n"
            "  pytest tests/golden --update-golden-snapshots"
            % (
                _queries_hash(baseline),
                _queries_hash(payload),
                _SNAPSHOT_FILE,
                snapshot_utils.diff_snapshots(baseline, payload),
            )
        )


def _queries_hash(payload: Dict[str, Any]) -> str:
    """基线文件结构不对（没有 queries 段）时给 n/a，而不是给一个「null 的 hash」"""
    if not isinstance(payload.get("queries"), dict):
        return "n/a (基线文件里没有 queries 段)"
    return snapshot_utils.compute_hash(payload["queries"])


# ============================================================
#  辅助逻辑的自检 (不连数据库): 这些是 snapshot「稳定」和「可读」的前提
# ============================================================
def test_helper_hit_record_rounds_scores_and_drops_ids():
    """进 snapshot 的命中记录: 分数按固定精度 round，且不含任何自增 id"""
    hit = RetrievedHit(
        chunk_id=4711,
        document_id=99,
        knowledge_base_id=7,
        content="正文",
        document_filename="rag_intro.txt",
        vector_score=0.19627000001,  # float32 矩阵乘的结果，末位会抖 → 4 位
        bm25_score=0.987654321,
        keyword_score=1 / 3,
        final_score=123 / 124,
        rank=2,
    )
    assert hit_record(hit) == {
        "rank": 2,
        "filename": "rag_intro.txt",
        "vector_score": 0.1963,
        "bm25_score": 0.987654,
        "keyword_score": 0.333333,
        "final_score": 0.991935,
    }


def test_helper_snapshot_file_is_stable_and_diff_is_readable(tmp_path):
    """snapshot 文件写出可复现; 不一致时的 diff 指得出是哪条查询、哪个字段"""
    baseline = {
        "meta": {"retrieval": {"top_k": 3, "min_score": 0.0}},
        "queries": {
            "什么是RAG系统": {
                "hits": [{"rank": 1, "filename": "rag_intro.txt", "final_score": 1.0}],
                "answer": {"text": "第一行\n第二行"},
            },
            "向量检索和相似度计算": {"hits": []},
        },
    }
    # key 顺序不同 → 同样的 hash、同样的文件
    reordered = {"queries": baseline["queries"], "meta": baseline["meta"]}
    assert snapshot_utils.compute_hash(reordered) == snapshot_utils.compute_hash(baseline)
    assert snapshot_utils.stable_json(reordered) == snapshot_utils.stable_json(baseline)

    path = tmp_path / "snap.json"
    snapshot_utils.save_snapshot(path, baseline)
    raw = path.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n"), "snapshot 必须是 LF 换行、末尾带换行"
    assert snapshot_utils.load_snapshot(path) == baseline

    actual = copy.deepcopy(baseline)
    actual["meta"]["retrieval"]["top_k"] = 5
    actual["queries"]["什么是RAG系统"]["hits"][0]["filename"] = "vector_db.txt"
    actual["queries"]["什么是RAG系统"]["answer"]["text"] = "第一行\n变了"
    del actual["queries"]["向量检索和相似度计算"]
    actual["queries"]["新增的查询"] = {"hits": []}

    assert snapshot_utils.diff_snapshots(baseline, baseline) == ""
    diff = snapshot_utils.diff_snapshots(baseline, actual)
    assert "[~] meta 不一致" in diff
    assert "meta.retrieval.top_k: snapshot=3 actual=5" in diff
    assert "[~] queries 结果变化: 什么是RAG系统" in diff
    assert "queries['什么是RAG系统'].hits[0].filename: snapshot=rag_intro.txt actual=vector_db.txt" in diff
    # 回答正文里的换行要转义: 一个字段一行，不会被正文里的换行打散
    assert "queries['什么是RAG系统'].answer.text: snapshot=第一行\\n第二行 actual=第一行\\n变了" in diff
    assert "[-] 缺少 queries: 向量检索和相似度计算" in diff
    assert "[+] 多出 queries: 新增的查询" in diff
    # unified diff 部分: - 是基线里的行, + 是本次运行的行 (去掉缩进比对，不耦合 JSON 的层级)
    removed = [
        line[0] + line[1:].strip() for line in diff.splitlines() if line.startswith("-") and '"filename"' in line
    ]
    added = [line[0] + line[1:].strip() for line in diff.splitlines() if line.startswith("+") and '"filename"' in line]
    assert removed == ['-"filename": "rag_intro.txt",'], removed
    assert added == ['+"filename": "vector_db.txt",'], added

    with pytest.raises(FileNotFoundError):
        snapshot_utils.load_snapshot(tmp_path / "missing.json")


def test_helper_unsatisfiable_case_is_strict_xfail():
    """requires_real_embedding 的查询只在「期望文档在 top-k」的参数化里带 xfail(strict=True)

    结果自洽的参数化 (ALL_CASES) 里任何查询都不带标记 —— 那边标了的查询也必须通过,
    否则本来能通过的自洽断言会报 XPASS(strict)。没标的查询在两边都不带标记。
    """
    flagged = {"query": "q", "description": "d", "expected_top_filename": "a.txt", "requires_real_embedding": True}
    plain = {"query": "q", "description": "d", "expected_top_filename": "rag_intro.txt"}
    marks = _case_param(1, flagged, expectation_is_xfail=True).marks
    assert [mark.name for mark in marks] == ["xfail"]
    assert marks[0].kwargs["strict"] is True and marks[0].kwargs["reason"]
    assert not _case_param(1, flagged, expectation_is_xfail=False).marks
    assert not _case_param(2, plain, expectation_is_xfail=True).marks
    assert _case_id(2, plain) == "q2-rag_intro.txt"
    assert _case_id(3, {"query": "q", "description": "d", "expected_top_filename": None}) == "q3-no-expectation"

    # 按真实数据集核对两份参数化清单的接线 (不只是上面两个手写的用例)
    assert not any(param.marks for param in ALL_CASES)
    assert len(ALL_CASES) == len(GOLDEN_QUERIES)
    expected_ids = [_case_id(index, case) for index, case in _INDEXED_CASES if expected_filenames(case)]
    assert [param.id for param in EXPECTED_CASES] == expected_ids
    flagged_ids = [_case_id(index, case) for index, case in _INDEXED_CASES if case.get("requires_real_embedding")]
    assert [param.id for param in EXPECTED_CASES if param.marks] == flagged_ids
    # 标记只能用在有期望的查询上 (没有期望的查询没有「期望满足不了」可言)
    assert set(flagged_ids) <= set(expected_ids)


def test_helper_dataset_errors_fail_at_load_time(tmp_path):
    """数据集写错（期望引用了不存在的文档）在加载时就报错，而不是等到某个 fixture 里莫名失败"""
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "documents: [{filename: a.txt, content: '甲'}]\n"
        "queries: [{query: '乙', description: 'd', expected_top_filename: nope.txt}]\n"
        "config: {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="不存在的文档"):
        load_golden_dataset(str(bad))

    with pytest.raises(FileNotFoundError):
        load_golden_dataset(str(tmp_path / "missing.yaml"))
