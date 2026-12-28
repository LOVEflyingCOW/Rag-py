"""检索质量回归门禁: 拿 evaluation/retrieval_eval.yaml 跑一遍真实的检索链路, 指标低于 thresholds 就失败

    python -m app.cli eval                 # 命令行版: 打印报告, 门禁不过时退出码 1

评估集: 24 篇文档 (14 中 10 英), 57 条查询 (24 关键词 / 25 换种说法 / 8 没有答案)。
指标 (app/services/evaluation_service.py): recall@k / MRR / nDCG@5 / 没答上率, 以及没有答案的查询的拒答率。

默认只跑 hash (应用内置的字面哈希向量, 离线、确定性)。真实模型需要本机有模型文件, 显式打开:
    RAG_EVAL_PROVIDERS=local_model pytest tests/evaluation        (bge-small-zh-v1.5, 512 维)
模型从 HF_HOME 下的缓存读; 设 HF_HUB_OFFLINE=1 不会去联网。

改了检索逻辑 / 阈值 / 分块之后指标掉了, 这里会先红: 先确认是改动的问题还是评估集该更新, 不要直接调低 thresholds。
"""

from __future__ import annotations

import asyncio
import json
import math
import os

import pytest
import yaml

from app.core.config import settings
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors.embedding.embedding_service import get_embedding_service, reset_embedding_service
from app.services.document_service import DocumentService
from app.services.evaluation_service import (
    check_thresholds,
    evaluate_retrieval,
    flatten_metrics,
    format_report,
    load_dataset,
    rank_metrics,
    summarize,
)


PROVIDERS = [name.strip() for name in os.environ.get("RAG_EVAL_PROVIDERS", "hash").split(",") if name.strip()]
PROVIDER_DIMS = {"hash": 384, "local_model": 512}

A, B, C = "a.txt", "b.txt", "c.txt"


def case(query: str, expected, query_type: str = "keyword"):
    from app.services.evaluation_service import EvalQuery

    return EvalQuery(query=query, expected=expected, type=query_type)


# ============================================================
#  评估集
# ============================================================
class TestDataset:
    def test_default_dataset_is_well_formed(self):
        dataset = load_dataset()

        assert len(dataset.documents) >= 20
        assert len(dataset.queries) >= 50
        types = [q.type for q in dataset.queries]
        assert types.count("keyword") >= 20 and types.count("paraphrase") >= 20 and types.count("none") >= 8
        assert {q.language for q in dataset.queries} == {"zh", "en"}
        assert all(q.answerable == (q.type != "none") for q in dataset.queries)
        # 每个期望文档至少被一条查询问到 (否则这篇文档白放了)
        assert {q.expected for q in dataset.queries if q.expected} == set(dataset.documents)

    def test_threshold_keys_are_metrics_the_report_actually_has(self):
        dataset = load_dataset()
        report_keys = set(
            flatten_metrics(summarize([(case("退款", A), [A], [0.5]), (case("股价", None, "none"), [], [])]))
        )

        assert set(dataset.thresholds) == {"hash", "local_model"}
        for provider, thresholds in dataset.thresholds.items():
            unknown = set(thresholds) - report_keys
            assert not unknown, f"thresholds.{provider} 里有不认识的指标: {sorted(unknown)}"
            assert thresholds["refusal_rate"] > 0 and thresholds["recall_at_1"] > 0

    def test_validation_errors(self, tmp_path):
        from app.services.evaluation_service import EvalDatasetError

        bad = tmp_path / "bad.yaml"
        bad.write_text(
            "documents:\n  - { filename: a.txt, content: hello }\n"
            "queries:\n  - { query: hi, expected: missing.txt, type: keyword }\n",
            encoding="utf-8",
        )
        with pytest.raises(EvalDatasetError, match="missing.txt"):
            load_dataset(bad)

        bad.write_text("documents:\n  - { filename: a.txt, content: hello }\nqueries: []\n", encoding="utf-8")
        with pytest.raises(EvalDatasetError, match="没有查询"):
            load_dataset(bad)

        bad.write_text(
            "documents:\n  - { filename: a.txt, content: hello }\nqueries:\n  - { query: hi, type: vibe }\n",
            encoding="utf-8",
        )
        with pytest.raises(EvalDatasetError, match="vibe"):
            load_dataset(bad)


# ============================================================
#  指标 (纯函数)
# ============================================================
class TestMetrics:
    def test_rank_metrics(self):
        assert rank_metrics([A], A) == {
            "recall_at_1": 1.0,
            "recall_at_3": 1.0,
            "recall_at_5": 1.0,
            "mrr": 1.0,
            "ndcg_at_5": 1.0,
        }
        second = rank_metrics([B, A], A)
        assert (second["recall_at_1"], second["recall_at_3"], second["mrr"]) == (0.0, 1.0, 0.5)
        assert second["ndcg_at_5"] == pytest.approx(1 / math.log2(3))
        sixth = rank_metrics([B, B, B, B, B, A], A)
        assert (sixth["recall_at_5"], sixth["mrr"], sixth["ndcg_at_5"]) == (0.0, 1 / 6, 0.0)
        assert set(rank_metrics([B], A).values()) == {0.0}

    def test_summarize_groups_by_language_and_type_and_scores(self):
        outcomes = [
            (case("退款政策", A), [A], [0.6]),
            (case("refund policy", B, "paraphrase"), [C, B], [0.5, 0.45]),
            (case("股价多少", None, "none"), [], []),
            (case("weather", None, "none"), [C], [0.3]),
            (case("parking", C), [C], [0.2]),  # 答错: 第一名不是期望文档
        ]

        summary = summarize(outcomes, provider="hash")

        assert (summary["provider"], summary["queries"], summary["answerable"], summary["unanswerable"]) == (
            "hash",
            5,
            3,
            2,
        )
        assert summary["overall"]["count"] == 3
        assert summary["overall"]["recall_at_1"] == pytest.approx(2 / 3, abs=1e-4)
        assert summary["overall"]["no_result_rate"] == 0.0
        assert summary["zh"]["count"] == 1 and summary["en"]["count"] == 2
        assert summary["keyword"]["count"] == 2 and summary["paraphrase"]["count"] == 1
        assert summary["paraphrase"]["recall_at_5"] == 1.0 and summary["paraphrase"]["recall_at_1"] == 0.0
        assert summary["refusal"] == {"count": 2, "refusal_rate": 0.5, "false_answer_rate": 0.5}
        # 答对时最低分取两条答对里较低的那个; 答错时最高分来自第一名不是期望文档的那条
        assert summary["scores"] == {
            "min_top_score_when_correct": 0.2,
            "max_top_score_when_wrong": 0.5,
            "max_top_score_on_unanswerable": 0.3,
        }

        flat = flatten_metrics(summary)
        assert flat["recall_at_1"] == pytest.approx(2 / 3, abs=1e-4)
        assert "count" not in flat and "zh_count" not in flat
        assert flat["en_recall_at_1"] == 0.5 and flat["paraphrase_recall_at_5"] == 1.0 and flat["refusal_rate"] == 0.5

    def test_empty_groups_do_not_crash(self):
        summary = summarize([])

        assert summary["overall"]["count"] == 0 and summary["refusal"]["count"] == 0
        assert summary["scores"] == {
            "min_top_score_when_correct": None,
            "max_top_score_when_wrong": None,
            "max_top_score_on_unanswerable": None,
        }
        assert "—" in format_report(summary)

    def test_check_thresholds_reports_every_metric_below_its_floor(self):
        summary = summarize([(case("退款政策", A), [A], [0.6]), (case("股价", None, "none"), [A], [0.4])])

        assert check_thresholds(summary, {"recall_at_1": 1.0, "refusal_rate": 0.0}) == []
        problems = check_thresholds(summary, {"recall_at_1": 0.9, "mrr": 1.0, "refusal_rate": 0.5, "bogus": 1.0})

        assert len(problems) == 2
        assert any("refusal_rate = 0.0000, 低于下限 0.5000" in problem for problem in problems)
        assert any("bogus" in problem for problem in problems)


# ============================================================
#  真实检索链路上的门禁
# ============================================================
@pytest.fixture
def retrieval_settings(monkeypatch):
    """把影响检索结果的配置钉成代码默认值 (开发机的 .env 可能改过它们)"""
    for name, value in {
        "EMBEDDING_API_URL": "",
        "EMBEDDING_API_KEY": "",
        "EMBEDDING_LOCAL_MODEL": "BAAI/bge-small-zh-v1.5",
        "EMBEDDING_DEVICE": "",
        "EMBEDDING_QUERY_INSTRUCTION": "",
        "EMBEDDING_CACHE_DIR": "",
        "RAG_MIN_SCORE": 0.35,
        "RAG_MIN_SCORE_OVERRIDES": "",
        "RAG_KEYWORD_MIN_COVERAGE": 0.5,
        "RAG_RERANK_ENABLED": False,
        "CHUNKING_STRATEGY": "paragraph",
        "RAG_CANDIDATE_MULTIPLIER": 4,
    }.items():
        monkeypatch.setattr(settings, name, value)
    yield settings
    reset_embedding_service()


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_retrieval_quality_meets_the_gate(db_session, test_user, retrieval_settings, provider):
    """把评估集灌进一个空知识库, 逐条检索, 每项指标都不低于 thresholds.<provider>"""
    if provider != "hash":
        pytest.importorskip("sentence_transformers", reason="真实模型的评估需要 sentence-transformers")
    retrieval_settings.EMBEDDING_PROVIDER = provider
    retrieval_settings.EMBEDDING_DEFAULT_DIM = PROVIDER_DIMS[provider]
    reset_embedding_service()
    dataset = load_dataset()

    kb = KnowledgeBase(name="retrieval-eval", user_id=test_user.id)
    db_session.add(kb)
    await db_session.commit()
    for filename, content in dataset.documents.items():
        document = await DocumentService(db_session).ingest_text(kb.id, filename, content)
        assert document is not None and document.status == "processed", f"{filename}: {document.error_message}"

    summary, outcomes = await evaluate_retrieval(db_session, kb.id, dataset, user_id=test_user.id, top_k=5)

    assert len(outcomes) == len(dataset.queries)
    assert summary["provider"] == provider == get_embedding_service().provider_name
    problems = check_thresholds(summary, dataset.thresholds[provider])
    assert not problems, "检索质量低于门禁:\n" + format_report(summary) + "\n" + "\n".join(problems)
    if provider != "hash":
        # M7-3: 中文查询的召回要接近英文查询 (中文靠双字组合 BM25 + 向量融合, 没有 pgvector 的中文分词扩展)
        assert summary["zh"]["recall_at_5"] >= summary["en"]["recall_at_5"] - 0.10, format_report(summary)


async def test_cli_eval_prints_a_report_and_cleans_up(db_session, retrieval_settings, tmp_path, capsys):
    """python -m app.cli eval: 临时用户 / 知识库用完即删, 门禁不过时退出码 1"""
    from sqlalchemy import func, select

    from app import cli
    from app.models.database import async_engine
    from app.models.entities.user import User

    dataset = load_dataset()
    report_path = tmp_path / "report.json"
    # 命令在自己的事件循环里跑 (和真实进程一样): 先把当前循环上的连接还掉
    await async_engine.dispose()
    exit_code = await asyncio.to_thread(cli.main, ["eval", "--json", str(report_path)])
    reset_embedding_service()

    output = capsys.readouterr().out
    assert exit_code == 0, output
    assert "embedding provider : hash" in output and "回归门禁 (hash): 通过" in output
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["summary"]["provider"] == "hash"
    assert len(report["queries"]) == len(dataset.queries)
    assert {"query", "expected", "returned", "scores"} <= set(report["queries"][0])
    leftovers = {
        "users": (
            await db_session.execute(select(func.count()).select_from(User).where(User.username == "__eval__"))
        ).scalar(),
        "knowledge_bases": (
            await db_session.execute(
                select(func.count()).select_from(KnowledgeBase).where(KnowledgeBase.name == "__eval__")
            )
        ).scalar(),
    }
    assert leftovers == {"users": 0, "knowledge_bases": 0}, "评估用的临时数据没有删干净"

    # --dataset: 门禁要求 recall@1 = 1.0, hash 做不到 → 退出码 1
    strict = yaml.safe_load(dataset.source.read_text(encoding="utf-8"))
    strict["thresholds"]["hash"]["recall_at_1"] = 1.0
    strict_path = tmp_path / "strict.yaml"
    strict_path.write_text(yaml.safe_dump(strict, allow_unicode=True), encoding="utf-8")
    exit_code = await asyncio.to_thread(cli.main, ["eval", "--dataset", str(strict_path)])
    output = capsys.readouterr().out
    assert exit_code == 1
    assert "回归门禁 (hash): 不通过" in output and "recall_at_1 = " in output
