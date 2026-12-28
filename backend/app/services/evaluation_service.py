"""检索质量评估: recall@k / MRR / nDCG, 以及拒答率

    python -m app.cli eval                      # 用当前 embedding 跑 evaluation/retrieval_eval.yaml
    python -m app.cli eval --json report.json   # 同时把结果写成 JSON
    python -m app.cli eval --provider hash      # 临时换一个 embedding 对比

评估集 (evaluation/retrieval_eval.yaml) 里每条有答案的查询只对应一篇期望文档:
    recall@k   期望文档出现在前 k 个结果里的查询比例
    MRR        期望文档名次的倒数的平均值 (第一名 1, 第二名 0.5, 没出现 0)
    nDCG@k     期望文档在第 i 位贡献 1 / log2(i + 1), 再除以理想值 (它排在第一位时的值)
    拒答率      「没有答案」的查询里一个结果都没返回的比例 —— 返回了结果就是误报
    误答率      有答案的查询里一个结果都没返回的比例 (该答的没答上)

指标按语言 (查询里有没有中文) 和查询类型 (keyword / paraphrase / none) 分组统计, 再给总体。
另外给出几组分数分布 (相关结果的最低分、无关结果的最高分), 用来标定 RAG_MIN_SCORE。

tests/evaluation/test_retrieval_quality.py 拿这里的指标和评估集里的 thresholds 比对, 低于下限就失败。
"""

from __future__ import annotations

import json
import math
import re

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATASET_PATH = BACKEND_DIR / "evaluation" / "retrieval_eval.yaml"

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_QUERY_TYPES = ("keyword", "paraphrase", "none")
_RANK_KS = (1, 3, 5)


# ============================================================
#  评估集
# ============================================================


@dataclass(frozen=True)
class EvalQuery:
    """一条评估查询"""

    query: str
    expected: Optional[str]  # 期望被检索到的文档文件名; 没有答案的查询是 None
    type: str  # keyword / paraphrase / none

    @property
    def language(self) -> str:
        return "zh" if _CJK_RE.search(self.query) else "en"

    @property
    def answerable(self) -> bool:
        return self.expected is not None


@dataclass(frozen=True)
class EvalDataset:
    documents: Dict[str, str]  # 文件名 -> 正文
    queries: List[EvalQuery]
    thresholds: Dict[str, Dict[str, float]]  # embedding provider -> 指标下限
    source: Path


class EvalDatasetError(ValueError):
    """评估集本身有问题 (期望的文档不存在 / 查询类型不认识)"""


def load_dataset(path: Optional[Path] = None) -> EvalDataset:
    """读取评估集并校验它的自洽性"""
    source = Path(path) if path else DEFAULT_DATASET_PATH
    try:
        import yaml  # type: ignore
    except ImportError as e:  # pragma: no cover - 开发依赖里带着 PyYAML
        raise EvalDatasetError("读取评估集需要 PyYAML: pip install pyyaml") from e
    raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}

    documents: Dict[str, str] = {}
    for item in raw.get("documents") or []:
        name = (item or {}).get("filename")
        content = (item or {}).get("content")
        if not name or not str(content).strip():
            raise EvalDatasetError("评估集里有没有文件名或正文的文档: %r" % (item,))
        if name in documents:
            raise EvalDatasetError("评估集里文件名重复: %s" % name)
        documents[name] = " ".join(str(content).split())

    queries: List[EvalQuery] = []
    seen_queries = set()
    for item in raw.get("queries") or []:
        query = " ".join(str((item or {}).get("query") or "").split())
        expected = (item or {}).get("expected")
        query_type = (item or {}).get("type") or "none"
        if not query:
            raise EvalDatasetError("评估集里有空的查询: %r" % (item,))
        if query in seen_queries:
            raise EvalDatasetError("评估集里查询重复: %s" % query)
        if query_type not in _QUERY_TYPES:
            raise EvalDatasetError("查询类型只能是 %s, 实际是 %r (%s)" % ("/".join(_QUERY_TYPES), query_type, query))
        if query_type == "none":
            expected = None
        elif expected not in documents:
            raise EvalDatasetError("查询 %r 期望的文档 %r 不在评估集里" % (query, expected))
        if query_type != "none" and expected is None:
            raise EvalDatasetError("查询 %r 有类型 %s 却没有 expected" % (query, query_type))
        seen_queries.add(query)
        queries.append(EvalQuery(query=query, expected=expected, type=query_type))

    thresholds = {str(k): dict(v or {}) for k, v in (raw.get("thresholds") or {}).items()}
    if not documents or not queries:
        raise EvalDatasetError("评估集 %s 里没有文档或没有查询" % source)
    return EvalDataset(documents=documents, queries=queries, thresholds=thresholds, source=source)


# ============================================================
#  指标
# ============================================================


def rank_metrics(ranked: Sequence[str], expected: Optional[str], ks: Sequence[int] = _RANK_KS) -> Dict[str, float]:
    """一条查询的排序指标。ranked 是按名次排好的文档文件名"""
    result: Dict[str, float] = {}
    position = None
    for index, name in enumerate(ranked, start=1):
        if name == expected:
            position = index
            break
    for k in ks:
        result["recall_at_%d" % k] = float(position is not None and position <= k)
    result["mrr"] = 1.0 / position if position else 0.0
    # nDCG@5 只看前 5 个位置; 期望文档排在更后面和没出现一样是 0
    result["ndcg_at_5"] = 1.0 / math.log2(position + 1) if position is not None and position <= 5 else 0.0
    return result


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _rate_metrics(cases: Iterable[Tuple[EvalQuery, Sequence[str], Sequence[float]]]) -> Dict[str, Any]:
    """一组有答案的查询的召回类指标"""
    cases = list(cases)
    per_query = [rank_metrics(ranked, case.expected) for case, ranked, _scores in cases]
    metrics: Dict[str, Any] = {"count": len(cases)}
    for key in ("recall_at_1", "recall_at_3", "recall_at_5", "mrr", "ndcg_at_5"):
        metrics[key] = _mean([m[key] for m in per_query])
    metrics["no_result_rate"] = _mean([1.0 if not ranked else 0.0 for _case, ranked, _scores in cases])
    return metrics


def summarize(
    outcomes: Sequence[Tuple[EvalQuery, Sequence[str], Sequence[float]]], provider: str = ""
) -> Dict[str, Any]:
    """把所有查询的结果汇总成指标

    Args:
        outcomes: (查询, 按名次排好的文档名, 对应的向量相似度) —— 只对实际返回的结果
        provider: 参与评估的 embedding provider 名 (写进报告)
    """
    answerable = [item for item in outcomes if item[0].answerable]
    unanswerable = [item for item in outcomes if not item[0].answerable]

    summary: Dict[str, Any] = {
        "provider": provider,
        "queries": len(outcomes),
        "answerable": len(answerable),
        "unanswerable": len(unanswerable),
        "overall": _rate_metrics(answerable),
    }
    for language in ("zh", "en"):
        summary[language] = _rate_metrics([item for item in answerable if item[0].language == language])
    for query_type in ("keyword", "paraphrase"):
        summary[query_type] = _rate_metrics([item for item in answerable if item[0].type == query_type])

    refused = [1.0 if not ranked else 0.0 for _case, ranked, _scores in unanswerable]
    summary["refusal"] = {
        "count": len(unanswerable),
        "refusal_rate": _mean(refused),
        "false_answer_rate": _mean([1.0 - value for value in refused]),
    }

    # 分数分布: 用来标定相关性下限
    top_of_correct = [
        scores[0] for case, ranked, scores in answerable if ranked and ranked[0] == case.expected and scores
    ]
    top_of_missed = [
        scores[0] for case, ranked, scores in answerable if ranked and ranked[0] != case.expected and scores
    ]
    top_of_none = [scores[0] for case, ranked, scores in unanswerable if ranked and scores]
    summary["scores"] = {
        "min_top_score_when_correct": round(min(top_of_correct), 4) if top_of_correct else None,
        "max_top_score_when_wrong": round(max(top_of_missed), 4) if top_of_missed else None,
        "max_top_score_on_unanswerable": round(max(top_of_none), 4) if top_of_none else None,
    }
    return summary


def flatten_metrics(summary: Dict[str, Any]) -> Dict[str, float]:
    """把报告压成「指标名 -> 值」, 名字和评估集 thresholds 里写的一致"""
    flat: Dict[str, float] = {}
    for group in ("overall", "zh", "en", "keyword", "paraphrase"):
        for key, value in (summary.get(group) or {}).items():
            if key == "count":
                continue
            flat[key if group == "overall" else "%s_%s" % (group, key)] = value
    flat.update({key: value for key, value in (summary.get("refusal") or {}).items() if key != "count"})
    return flat


def check_thresholds(summary: Dict[str, Any], thresholds: Dict[str, float]) -> List[str]:
    """哪些指标低于下限。返回问题描述的列表 (空 = 通过)"""
    flat = flatten_metrics(summary)
    problems = []
    for key, minimum in thresholds.items():
        if key not in flat:
            problems.append("评估集 thresholds 里有不认识的指标 %r (可用: %s)" % (key, ", ".join(sorted(flat))))
        elif flat[key] < float(minimum):
            problems.append("%s = %.4f, 低于下限 %.4f" % (key, flat[key], float(minimum)))
    return problems


def format_report(summary: Dict[str, Any]) -> str:
    """给人看的报告"""
    lines = [
        "embedding provider : %s" % (summary["provider"] or "(未指定)"),
        "queries            : %d (有答案 %d, 没答案 %d)"
        % (summary["queries"], summary["answerable"], summary["unanswerable"]),
    ]
    rows = [
        ("总体", "overall"),
        ("中文查询", "zh"),
        ("英文查询", "en"),
        ("关键词查询", "keyword"),
        ("换种说法", "paraphrase"),
    ]
    lines.append("")
    lines.append(
        "%-12s %6s %10s %10s %10s %8s %8s %10s"
        % ("", "数量", "recall@1", "recall@3", "recall@5", "MRR", "nDCG@5", "没答上")
    )
    for title, key in rows:
        metrics = summary.get(key) or {}
        lines.append(
            "%-12s %6d %10.3f %10.3f %10.3f %8.3f %8.3f %10.1f%%"
            % (
                title,
                metrics.get("count", 0),
                metrics.get("recall_at_1", 0.0),
                metrics.get("recall_at_3", 0.0),
                metrics.get("recall_at_5", 0.0),
                metrics.get("mrr", 0.0),
                metrics.get("ndcg_at_5", 0.0),
                100.0 * metrics.get("no_result_rate", 0.0),
            )
        )
    refusal = summary.get("refusal") or {}
    lines.append("")
    lines.append(
        "没有答案的查询    : 拒答率 %.1f%% (误报 %.1f%%, %d 条)"
        % (
            100.0 * refusal.get("refusal_rate", 0.0),
            100.0 * refusal.get("false_answer_rate", 0.0),
            refusal.get("count", 0),
        )
    )
    scores = summary.get("scores") or {}

    def score_text(value: Optional[float]) -> str:
        return "%.4f" % value if value is not None else "—"

    lines.append(
        "分数分布          : 答对时最低 %s / 答错时最高 %s / 无关查询最高 %s  (相关性下限应落在「答对最低」和「答错/无关最高」之间)"
        % (
            score_text(scores.get("min_top_score_when_correct")),
            score_text(scores.get("max_top_score_when_wrong")),
            score_text(scores.get("max_top_score_on_unanswerable")),
        )
    )
    return "\n".join(lines)


# ============================================================
#  跑评估
# ============================================================


async def evaluate_retrieval(
    db,
    kb_id: int,
    dataset: EvalDataset,
    user_id: Optional[int] = None,
    top_k: int = 5,
    min_score: Optional[float] = None,
) -> Tuple[Dict[str, Any], List[Tuple[EvalQuery, List[str], List[float]]]]:
    """对评估集里的每条查询跑一次真实的检索 (RetrievalService.search), 返回 (指标报告, 每条查询的结果)

    min_score 用默认值 None: 评估的是用户实际会拿到的结果, 包括相关性下限的过滤。
    """
    from app.services.retrieval_service import RetrievalService

    retriever = RetrievalService(db)
    outcomes: List[Tuple[EvalQuery, List[str], List[float]]] = []
    for case in dataset.queries:
        hits = await retriever.search(kb_id, case.query, user_id=user_id, top_k=top_k, min_score=min_score)
        outcomes.append((case, [hit.document_filename for hit in hits], [hit.vector_score for hit in hits]))
    summary = summarize(outcomes, provider=retriever.embedding.provider_name)
    summary["min_score_applied"] = retriever._threshold(min_score)
    return summary, outcomes


def report_to_json(
    summary: Dict[str, Any], outcomes: Sequence[Tuple[EvalQuery, Sequence[str], Sequence[float]]]
) -> str:
    """完整结果 (指标 + 每条查询) 的 JSON 文本, 给 CI 或人工对比用"""
    return json.dumps(
        {
            "summary": summary,
            "queries": [
                {
                    "query": case.query,
                    "expected": case.expected,
                    "type": case.type,
                    "language": case.language,
                    "returned": list(ranked),
                    "scores": [round(score, 4) for score in scores],
                }
                for case, ranked, scores in outcomes
            ],
        },
        ensure_ascii=False,
        indent=2,
    )


__all__ = [
    "EvalQuery",
    "EvalDataset",
    "EvalDatasetError",
    "DEFAULT_DATASET_PATH",
    "load_dataset",
    "rank_metrics",
    "summarize",
    "flatten_metrics",
    "check_thresholds",
    "format_report",
    "evaluate_retrieval",
    "report_to_json",
]
