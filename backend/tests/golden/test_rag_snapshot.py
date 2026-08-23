"""P1-O-1.5 · Golden Set RAG 链路 Snapshot 回归测试

## 作用
  把「query → 检索 → LLM 生成」整条 RAG 链路的输出固定成 snapshot，
  后续任何代码改动（embedding 算法 / 检索逻辑 / LLM prompt / 幻觉抑制规则）
  如果破坏了输出稳定性，snapshot 不匹配 → FAIL。

  核心: 用 MockEmbeddingProvider(dim=384, seed=42) + MockLLMProvider
       让整条链路 100% 确定性，不依赖任何外部模型/API/DB。

## 运行方式
  ```
  cd backend

  # 日常回归（默认跑，需要 snapshot 已生成）
  ..\venv\Scripts\python.exe -m pytest tests/golden/test_rag_snapshot.py -v

  # 首次运行 / 更新 snapshot 基线
  ..\venv\Scripts\python.exe -m pytest tests/golden/test_rag_snapshot.py -v --update-golden-snapshots
  ```

## 通用化说明（新项目接入）
  1. 复制 tests/golden/ 整个目录到新项目
  2. 改 golden_dataset.py 的 GOLDEN_DOCUMENTS / GOLDEN_QUERIES 为你项目的语料
  3. 改本文件的 `_build_pipeline` 函数：
     - 用你项目的 RAGPipeline / RetrievalService
     - 用你项目的 Mock Embedding / Mock LLM
  4. snapshot_utils.py 完全通用，不用改

## Marker
  - @pytest.mark.golden: 已注册，默认参与运行（非 slow/demo/load）
  - 想跳过时用 `pytest -m "not golden"`
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

# ============================================================
#  Allure 可选依赖（没装时降级 no-op）
# ============================================================
try:
    import allure  # type: ignore
    _HAS_ALLURE = True
except ImportError:  # pragma: no cover
    _HAS_ALLURE = False

# ============================================================
#  路径常量
# ============================================================
_BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent  # .../backend
_SNAPSHOTS_DIR = _BACKEND_ROOT / "tests" / "snapshots"
_SNAPSHOT_FILE = _SNAPSHOTS_DIR / "golden_rag_snapshot.json"

# 导入 Golden Set 数据 + Snapshot 工具
from tests.golden.golden_dataset import (  # noqa: E402
    GOLDEN_DOCUMENTS,
    GOLDEN_QUERIES,
    MOCK_EMBEDDING_DIM,
    MOCK_EMBEDDING_SEED,
    RAG_MIN_SCORE,
    RAG_TOP_K,
    SNAPSHOT_FILE_NAME,
)
from tests.golden.snapshot_utils import (  # noqa: E402
    compare,
    compute_hash,
    load_snapshot,
    normalize_result,
    save_snapshot,
)

# 注册 marker（pytest.ini 已注册 golden，这里只是兜底）
pytestmark = pytest.mark.golden


# ============================================================
#  Fixture 1: golden_kb (module scope)
#   建 VectorStoreManager + add 6 篇文档的向量
# ============================================================
@pytest.fixture(scope="module")
def golden_kb(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    """module scope: 建一个独立的 VectorStoreManager（tmp 目录），插入 6 篇文档的向量。

    返回:
      {
        "kb_id": 9999,                  # 固定 ID（避免和其他 test 冲突）
        "manager": VectorStoreManager,  # 向量管理器
        "dim": 384,                     # 维度
        "document_count": 6,            # 文档数
      }
    """
    # 1) 延迟 import（避免 conftest 阶段出问题）
    from app.processors.embedding.embedding_service import (
        EmbeddingService,
        MockEmbeddingProvider,
    )
    from app.processors.retrieval.vector_store import VectorStoreManager

    # 2) 创建 tmp 目录（tmp_path_factory 保证整个 module 跑完才清理）
    tmp_dir = tmp_path_factory.mktemp("golden_kb_vecstore")
    manager = VectorStoreManager(
        base_dir=str(tmp_dir),
        default_dim=MOCK_EMBEDDING_DIM,
        prefer_faiss=True,  # 有 faiss 用 faiss，没有自动降级 PurePython
    )

    # 3) MockEmbeddingProvider（确定性，不缓存以便 snapshot 完全可重现）
    embedding = EmbeddingService(
        provider=MockEmbeddingProvider(dim=MOCK_EMBEDDING_DIM, seed=MOCK_EMBEDDING_SEED),
        use_cache=False,
    )

    # 4) 拿一个 store（固定 kb_id=9999，避免和其他 test 用到的真实 kb 冲突）
    KB_ID = 9999
    store = manager.get_store(KB_ID, dim=embedding.dim)

    # 5) 把 6 篇文档的向量 add 进去
    # 每篇 doc = 1 个 chunk（content = 全文，filename 标在 metadata 里）
    texts = [doc["content"] for doc in GOLDEN_DOCUMENTS]
    vectors = embedding.encode(texts)

    metadatas = [
        {
            "chunk_id": i + 1,
            "document_id": i + 1,
            "document_filename": doc["filename"],
            "content": doc["content"],
        }
        for i, doc in enumerate(GOLDEN_DOCUMENTS)
    ]
    indices = store.add(vectors, metadatas)

    assert len(indices) == len(GOLDEN_DOCUMENTS), (
        "向量 add 数量错误: expected %d, got %d" % (len(GOLDEN_DOCUMENTS), len(indices))
    )
    assert store.total() == len(GOLDEN_DOCUMENTS), "store 总数错误"

    yield {
        "kb_id": KB_ID,
        "manager": manager,
        "embedding": embedding,
        "dim": MOCK_EMBEDDING_DIM,
        "document_count": len(GOLDEN_DOCUMENTS),
    }


# ============================================================
#  Fixture 2: golden_pipeline (module scope)
#   构造一个完整的 RAGPipeline，强制注入 MockEmbedding + MockLLM
# ============================================================
@pytest.fixture(scope="module")
def golden_pipeline(golden_kb: Dict[str, Any]):
    """module scope: 构造 RAGPipeline，强制用 MockEmbedding + MockLLM。

    关键点：
      - RAGPipeline.__init__ 默认会调用 get_llm_service() 拿全局单例 LLM
      - 这里在构造完后 **直接覆盖 pipeline.llm**，绕过单例，确保 100% Mock
      - TD-1 修复后：LLMService.provider_name 已统一为 @property（属性访问），
        所以可以直接 pipeline.llm = MockLLMProvider()，无需 _MockLLMServiceWrapper。
    """
    from app.processors.llm.llm_service import MockLLMProvider
    from app.services.chat_service import RAGPipeline

    pipeline = RAGPipeline(
        embedding=golden_kb["embedding"],
        vector_manager=golden_kb["manager"],
    )
    # 强制覆盖 LLM（绕过 get_llm_service 全局单例）
    # TD-1 修复前：需要 _MockLLMServiceWrapper(MockLLMProvider()) 适配属性→方法
    # TD-1 修复后：LLMService.provider_name 改成 @property，三者统一为属性访问
    pipeline.llm = MockLLMProvider()

    yield pipeline


# ============================================================
#  辅助：跑一条 query，返回稳定结构 dict（供 snapshot 序列化）
# ============================================================
GOLDEN_KB_ID = 9999  # 固定 kb_id，避免和其他 test 用到的真实 kb 冲突


async def _run_one_query(pipeline, query: str) -> Dict[str, Any]:
    """跑一条 query，把 RAGPipelineResult 转成稳定 dict。

    保留字段：
      - query（原始查询）
      - answer（LLM 回答）
      - provider / model（来源标识）
      - success / error（状态）
      - retrieved_chunks（top-k 检索结果，含 filename/score/content 前缀）
    剔除字段：
      - latency_ms / system_prompt（不稳定 / 调试用）
    """
    result = await pipeline.answer(
        knowledge_base_id=GOLDEN_KB_ID,
        query_text=query,
        top_k=RAG_TOP_K,
        min_score=RAG_MIN_SCORE,
    )
    # 转成稳定结构
    return {
        "query": result.query,
        "answer": result.llm_answer,
        "model": result.model,
        "provider": result.provider,
        "success": result.success,
        "error": result.error,
        "retrieved_chunks": [
            {
                "filename": c.document_filename,
                "score": c.score,
                "content_preview": (c.content or "")[:120],
            }
            for c in result.retrieved_chunks
        ],
    }


# ============================================================
#  收集所有 query 的结果（供 snapshot 比对 + 多个 test 复用）
# ============================================================
@pytest.fixture(scope="module")
def golden_results(golden_pipeline) -> List[Dict[str, Any]]:
    """module scope: 跑完所有 GOLDEN_QUERIES，返回结果列表。

    一次跑完，所有 test 共享，避免重复跑（节省时间 + 保证一致性）。

    为什么用 asyncio.run 而不是 pytest-asyncio:
      - pytest-asyncio 默认 mode=auto 会给每个 @pytest.mark.asyncio test 创建 loop
      - 但 module-scope fixture 不是 async function，不能直接 await
      - asyncio.run 每次创建独立 loop 跑完即关，最安全（不会和 test 用的 loop 冲突）
    """
    import asyncio

    results: List[Dict[str, Any]] = []
    for q in GOLDEN_QUERIES:
        # asyncio.run 每次创建并关闭一个新事件循环，最稳定
        result = asyncio.run(_run_one_query(golden_pipeline, q["query"]))
        result["description"] = q["description"]
        result["expected_top_filename"] = q.get("expected_top_filename")
        results.append(result)

    yield results


# ============================================================
#  Test 1: smoke —— snapshot 工具自身可用
# ============================================================
def test_g1_snapshot_utils_work():
    """验证 snapshot_utils 模块的核心函数可用（不依赖 RAG）。"""
    sample = [
        {"query": "q1", "answer": "a1", "retrieved_chunks": [{"filename": "f1", "score": 0.123456789}]},
        {"query": "q2", "answer": "a2", "retrieved_chunks": []},
    ]
    # normalize 应该 round 浮点
    norm = normalize_result(sample[0])
    assert norm["retrieved_chunks"][0]["score"] == 0.123457, "浮点 round 失败: %s" % norm["retrieved_chunks"][0]["score"]

    # compute_hash 稳定（同样的输入两次 hash 必须相同）
    h1 = compute_hash(sample)
    h2 = compute_hash(sample)
    assert h1 == h2, "hash 不稳定: %s vs %s" % (h1, h2)

    # compare: 一致返回 True
    ok, msg = compare(sample, sample)
    assert ok, "compare 自比对应返回 True, 但: %s" % msg

    # compare: 改一个字段必须返回 False + 有 diff 消息
    sample2 = [{"query": "q1", "answer": "CHANGED", "retrieved_chunks": []}]
    ok2, msg2 = compare(sample, sample2)
    assert not ok2, "compare 改字段后应返回 False"
    assert "CHANGED" in msg2 or "q1" in msg2, "diff 消息应包含差异信息"


# ============================================================
#  Test 2: golden_kb fixture 至少建好 6 篇文档向量
# ============================================================
def test_g2_golden_kb_built(golden_kb: Dict[str, Any]):
    """验证 golden_kb fixture 成功建好 6 篇文档的向量索引。"""
    assert golden_kb["document_count"] == len(GOLDEN_DOCUMENTS), (
        "文档数不对: expected %d, got %s" % (len(GOLDEN_DOCUMENTS), golden_kb["document_count"])
    )
    store = golden_kb["manager"].get_store(golden_kb["kb_id"], dim=golden_kb["dim"])
    assert store.total() == len(GOLDEN_DOCUMENTS), (
        "向量总数不对: expected %d, got %d" % (len(GOLDEN_DOCUMENTS), store.total())
    )


# ============================================================
#  Test 3: top-k 检索包含 expected（6 条直接命中查询）
# ============================================================
@pytest.mark.parametrize(
    "query_case",
    [q for q in GOLDEN_QUERIES if q.get("expected_top_filename")],
    ids=[q["description"] for q in GOLDEN_QUERIES if q.get("expected_top_filename")],
)
@pytest.mark.asyncio
async def test_g3_topk_includes_expected(golden_pipeline, query_case: Dict):
    """每条直接命中查询：top-k（k=3）检索结果必须包含 expected filename。

    设计理由（为什么是 top-k 包含而不是 top-1 严格相等）:
      - MockEmbeddingProvider 是 hash+ngram 伪随机，不是真语义模型
      - 相似度分数差异常在 0.01-0.05 范围（噪声级别），top-1 易抖动
      - 但 top-3 应该稳定包含正确文档（如果连 top-3 都没有，才是真 bug）
      - 严格的「top-1 顺序稳定性」由 test_g5 snapshot 比对保证
        （snapshot 包含完整 chunks 顺序 + 分数，任何变动都会 FAIL）

    所以这里只验证「召回率」（expected 在 top-k 里），
    不验证「排序准确率」（top-1 必须是 expected）。
    """
    result = await golden_pipeline.answer(
        knowledge_base_id=GOLDEN_KB_ID,
        query_text=query_case["query"],
        top_k=RAG_TOP_K,
        min_score=RAG_MIN_SCORE,
    )
    assert result.retrieved_chunks, (
        "查询 [%s] 检索结果为空（应该至少命中 1 条）" % query_case["query"]
    )
    expected = query_case["expected_top_filename"]

    # top-k 的所有 filename
    topk_filenames = [c.document_filename for c in result.retrieved_chunks]
    top1 = result.retrieved_chunks[0]

    if _HAS_ALLURE:
        allure.attach(
            "查询: %s\n期望 top-k 包含: %s\n实际 top-1: %s (score=%.4f)\n所有命中:\n%s" % (
                query_case["query"],
                expected,
                top1.document_filename,
                top1.score,
                "\n".join(
                    "  [%d] %s (score=%.4f)%s" % (
                        i + 1, c.document_filename, c.score,
                        " ← expected" if c.document_filename == expected else ""
                    )
                    for i, c in enumerate(result.retrieved_chunks)
                ),
            ),
            name="retrieval_result",
            attachment_type=allure.attachment_type.TEXT,
        )

    assert expected in topk_filenames, (
        "查询 [%s] top-%d 未包含 expected=%s\n"
        "实际命中: %s\n"
        "如果 MockEmbedding 算法改了导致 expected 排到 top-k 外，这是真 bug；\n"
        "如果只是 top-1 顺序变了（expected 还在 top-k 里），不算 bug —— 顺序稳定性由 snapshot 保证。" % (
            query_case["query"],
            RAG_TOP_K,
            expected,
            [(c.document_filename, round(c.score, 4)) for c in result.retrieved_chunks],
        )
    )


# ============================================================
#  Test 4: 确定性元测试 —— 同一 query 跑两次，结果完全一致
# ============================================================
@pytest.mark.asyncio
async def test_g4_deterministic_repeat(golden_pipeline):
    """同一 query 跑两次，结果必须完全一致（验证 MockEmbedding + MockLLM 的确定性）。

    这是「测试自身稳定性」的元测试：如果它都 FAIL，说明 Mock Provider 不是确定性的，
    后续的 snapshot 比对就毫无意义。
    """
    query = "什么是RAG系统"
    r1 = await _run_one_query(golden_pipeline, query)
    r2 = await _run_one_query(golden_pipeline, query)

    # 规范化后比对（剔除 latency_ms 等不稳定字段）
    n1 = normalize_result(r1)
    n2 = normalize_result(r2)
    assert n1 == n2, (
        "同一 query 跑两次结果不一致！\n"
        "  run1: answer=%r, chunks=%r\n"
        "  run2: answer=%r, chunks=%r" % (
            n1.get("answer"), [(c["filename"], c["score"]) for c in n1.get("retrieved_chunks", [])],
            n2.get("answer"), [(c["filename"], c["score"]) for c in n2.get("retrieved_chunks", [])],
        )
    )


# ============================================================
#  Test 5: snapshot 比对（核心回归断言）
# ============================================================
def test_g5_snapshot_matches_baseline(request: pytest.FixtureRequest, golden_results: List[Dict]):
    """对比当前 RAG 链路输出和 snapshot 基线。

    逻辑:
      - 如果 --update-golden-snapshots: 生成/覆盖 snapshot，不做断言
      - 否则: 加载 snapshot，对比 golden_results，不匹配 → FAIL
      - snapshot 文件不存在 + 没 --update: 自动生成（首次跑），并 skip 提示

    失败时:
      - 输出 expected/actual hash + 第一个不同的 query + 字段差异
      - 在 allure 报告里附加 expected/actual 的 JSON
    """
    update_mode = request.config.getoption("--update-golden-snapshots")
    snap_path = str(_SNAPSHOT_FILE)

    # 构造 meta（记录生成时的配置，方便 diff 时定位）
    meta = {
        "embedding_provider": "MockEmbeddingProvider",
        "embedding_dim": MOCK_EMBEDDING_DIM,
        "embedding_seed": MOCK_EMBEDDING_SEED,
        "llm_provider": "MockLLMProvider",
        "rag_top_k": RAG_TOP_K,
        "rag_min_score": RAG_MIN_SCORE,
        "document_count": len(GOLDEN_DOCUMENTS),
        "query_count": len(GOLDEN_QUERIES),
    }

    # -------- 模式 1: 更新基线 --------
    if update_mode:
        snap_hash = save_snapshot(snap_path, golden_results, meta=meta)
        # 用 pytest.skip 而不是 pass，明确告诉用户「这是基线生成模式」
        pytest.skip(
            "[Golden Snapshot] 基线已生成/更新: %s\n"
            "  hash: %s\n"
            "  重新跑（不带 --update-golden-snapshots）即可对比基线" % (snap_path, snap_hash)
        )

    # -------- 模式 2: 对比基线 --------
    # snapshot 文件不存在 → 自动生成首次基线
    if not os.path.isfile(snap_path):
        snap_hash = save_snapshot(snap_path, golden_results, meta=meta)
        pytest.skip(
            "[Golden Snapshot] 首次运行，已自动生成基线: %s\n"
            "  hash: %s\n"
            "  重新跑即可对比基线" % (snap_path, snap_hash)
        )

    # 加载基线
    snapshot_data = load_snapshot(snap_path)
    expected_results = snapshot_data.get("results", [])
    expected_hash = snapshot_data.get("meta", {}).get("hash", "")

    # 对比
    ok, diff_msg = compare(expected_results, golden_results)
    actual_hash = compute_hash(golden_results)

    if _HAS_ALLURE:
        allure.attach(
            "expected hash: %s\nactual hash:   %s\nmatch: %s\n\n%s" % (
                expected_hash, actual_hash, ok, diff_msg
            ),
            name="snapshot_diff",
            attachment_type=allure.attachment_type.TEXT,
        )
        allure.attach(
            json_dumps_safe(expected_results),
            name="expected_snapshot",
            attachment_type=allure.attachment_type.JSON,
        )
        allure.attach(
            json_dumps_safe(golden_results),
            name="actual_results",
            attachment_type=allure.attachment_type.JSON,
        )

    assert ok, (
        "Golden Set snapshot 不匹配！\n"
        "  expected hash: %s\n"
        "  actual   hash: %s\n"
        "  snapshot file: %s\n"
        "  diff:\n%s\n"
        "如果改动是预期的，用 --update-golden-snapshots 更新基线:\n"
        "  pytest tests/golden/test_rag_snapshot.py -v --update-golden-snapshots" % (
            expected_hash, actual_hash, snap_path, diff_msg
        )
    )


# ============================================================
#  Test 6: 所有 query 都能跑通（不抛异常 + 至少有检索结果）
# ============================================================
def test_g6_all_queries_have_results(golden_results: List[Dict]):
    """所有 query 必须跑出结果（即使 LLM 拒绝回答，retrieved_chunks 也要有）。

    这条 test 检查「链路通畅性」，不检查具体语义。
    """
    assert len(golden_results) == len(GOLDEN_QUERIES), (
        "结果数不对: expected %d, got %d" % (len(GOLDEN_QUERIES), len(golden_results))
    )
    for r in golden_results:
        assert r["success"] is True, (
            "query [%s] success=False, error=%s" % (r["query"], r["error"])
        )
        assert r["retrieved_chunks"], (
            "query [%s] 检索结果为空（应该至少命中 1 条）" % r["query"]
        )
        # LLM 回答不能为空
        assert r["answer"], "query [%s] LLM 回答为空" % r["query"]


# ============================================================
#  辅助函数
# ============================================================
def json_dumps_safe(data: Any) -> str:
    """JSON 序列化（带 fallback，保证 allure attach 不爆）。"""
    import json
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)
