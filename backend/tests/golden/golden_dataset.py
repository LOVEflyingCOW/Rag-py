"""Golden Set 数据 Loader —— RAG Snapshot 回归的「固定语料 + 期望」

数据在 golden_dataset.yaml（项目适配层 🟨），本文件只有通用的加载和校验逻辑（通用内核 🟦）：
新项目复制本文件不用改代码，只换 YAML；也可以用环境变量 GOLDEN_DATASET_PATH 指向另一份 YAML。

校验原则: 数据写错（引用了不存在的文档、缺字段、文件名 / 查询文本重复）在加载时就报错，
而不是等到某个 fixture 里出现莫名其妙的失败。

数据层面的约定（详见 golden_dataset.yaml 的注释）:
  1. 确定性优先: 每篇文档是一段独立的单行纯文本，短于 chunk_size 且没有空行，
     入库后恰好 1 个 chunk，chunk 正文与文档正文逐字相同。
  2. 主题互斥: 文档覆盖互不相关的主题，避免混合检索（RRF 融合）时互相抢位。
  3. 中英混合: 验证分词和向量对中英文都能工作。
  4. 查询: 有期望的查询断言「期望文档出现在 top-k」; expected_top_filename 为 null 的只进 snapshot。

每条 query 的字段:
  query                   查询文本; 同时是 snapshot 里的 key（不能重复）
  description             用例说明
  expected_top_filename   (必填，可为 null) 期望命中的文档: 字符串或字符串列表
  expected_order          (可选) 期望文档在 top-k 里的相对先后
  requires_real_embedding (可选，默认 false) 在应用默认的相关性规则下这条查询的期望满足不了
                          （hash 向量没有语义，词面覆盖率又不够）→「期望文档在 top-k」断言
                          报告成 xfail(strict=True); 结果自洽断言照常必须通过

模块级常量在 import 时加载一次 YAML，测试直接 import 使用。
"""

from __future__ import annotations

import os

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# ============================================================
#  PyYAML —— 显式依赖（原为传递依赖，TD-2 后变为直接依赖）
# ============================================================
try:
    import yaml  # type: ignore
except ImportError as _e:  # pragma: no cover
    raise ImportError(
        "[golden_dataset] PyYAML 未安装。TD-2 后 Golden Set 数据从 YAML 加载，请运行: pip install PyYAML>=6.0"
    ) from _e


_TAG = "[golden_dataset]"

# ============================================================
#  默认 YAML 路径（同目录下的 golden_dataset.yaml）
#  支持环境变量 GOLDEN_DATASET_PATH 覆盖（多项目 / 多套语料场景）
# ============================================================
_DEFAULT_YAML_NAME = "golden_dataset.yaml"
_THIS_DIR = Path(__file__).resolve().parent
DEFAULT_YAML_PATH = Path(os.environ.get("GOLDEN_DATASET_PATH", str(_THIS_DIR / _DEFAULT_YAML_NAME)))

# config 缺字段时的默认值（和 golden_dataset.yaml 里写的值一致）
_CONFIG_DEFAULTS: Dict[str, Any] = {
    "snapshot_file_name": "golden_rag_snapshot.json",
    "embedding_provider": "hash",
    "embedding_dim": 384,
    "chunk_size": 500,
    "chunk_overlap": 50,
    "chunking_strategy": "paragraph",
    "rag_top_k": 3,
    "rag_max_context_chars": 3000,
}


# ============================================================
#  校验
# ============================================================
def _as_filename_list(value: Any, where: str, path: Path) -> List[str]:
    """expected_top_filename / expected_order 的取值: None → []，字符串 → [它]，列表 → 原样（校验每一项）"""
    if value is None:
        return []
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and v for v in values):
        raise ValueError(
            "%s %s 必须是文件名字符串、文件名列表或 null，实际是 %r (文件: %s)" % (_TAG, where, value, path)
        )
    if len(set(values)) != len(values):
        raise ValueError("%s %s 里有重复的文件名: %r (文件: %s)" % (_TAG, where, values, path))
    return list(values)


def _is_int(value: Any) -> bool:
    # YAML 里的 true / false 会被读成 bool，而 bool 是 int 的子类，要单独排掉
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_documents(documents: Any, path: Path) -> List[str]:
    """校验 documents，返回文件名列表（保持 YAML 里的顺序）"""
    if not isinstance(documents, list) or not documents:
        raise ValueError("%s documents 必须是非空列表 (文件: %s)" % (_TAG, path))
    filenames: List[str] = []
    for i, doc in enumerate(documents):
        if not isinstance(doc, dict) or "filename" not in doc or "content" not in doc:
            raise ValueError("%s documents[%d] 缺少 filename/content (文件: %s)" % (_TAG, i, path))
        if not isinstance(doc["filename"], str) or not doc["filename"].strip():
            raise ValueError("%s documents[%d].filename 必须是非空字符串 (文件: %s)" % (_TAG, i, path))
        if not isinstance(doc["content"], str) or not doc["content"].strip():
            raise ValueError("%s documents[%d].content 必须是非空字符串 (文件: %s)" % (_TAG, i, path))
        if doc["filename"] in filenames:
            raise ValueError("%s documents[%d] 的 filename 重复: %s (文件: %s)" % (_TAG, i, doc["filename"], path))
        filenames.append(doc["filename"])
    return filenames


def _validate_queries(queries: Any, filenames: List[str], path: Path) -> None:
    """校验 queries: 必填字段、期望引用的文档必须存在、查询文本不能重复（它是 snapshot 的 key）"""
    if not isinstance(queries, list) or not queries:
        raise ValueError("%s queries 必须是非空列表 (文件: %s)" % (_TAG, path))
    seen: List[str] = []
    for i, q in enumerate(queries):
        if not isinstance(q, dict):
            raise ValueError("%s queries[%d] 必须是映射 (文件: %s)" % (_TAG, i, path))
        for k in ("query", "description"):
            if not isinstance(q.get(k), str) or not q[k].strip():
                raise ValueError("%s queries[%d] 缺少 %s (文件: %s)" % (_TAG, i, k, path))
        # expected_top_filename 可以为 null（模糊查询），但 key 必须存在
        if "expected_top_filename" not in q:
            raise ValueError(
                "%s queries[%d] 缺少 expected_top_filename (文件: %s)\n  模糊查询请显式写 expected_top_filename: null"
                % (_TAG, i, path)
            )

        expected = _as_filename_list(q["expected_top_filename"], "queries[%d].expected_top_filename" % i, path)
        unknown = [name for name in expected if name not in filenames]
        if unknown:
            raise ValueError(
                "%s queries[%d] 的 expected_top_filename 引用了不存在的文档: %s (文件: %s)" % (_TAG, i, unknown, path)
            )

        order = _as_filename_list(q.get("expected_order"), "queries[%d].expected_order" % i, path)
        outside = [name for name in order if name not in expected]
        if outside:
            raise ValueError(
                "%s queries[%d] 的 expected_order 里的文档必须也写在 expected_top_filename 里: %s (文件: %s)"
                % (_TAG, i, outside, path)
            )

        if not isinstance(q.get("requires_real_embedding", False), bool):
            raise ValueError("%s queries[%d].requires_real_embedding 必须是 true / false (文件: %s)" % (_TAG, i, path))

        if q["query"] in seen:
            raise ValueError(
                "%s queries[%d] 的 query 文本重复: %r —— 它是 snapshot 的 key (文件: %s)" % (_TAG, i, q["query"], path)
            )
        seen.append(q["query"])


def _validate_config(config: Dict[str, Any], path: Path) -> None:
    """config 的类型和取值范围（写错会让检索参数悄悄变成别的值）"""
    for key in ("embedding_dim", "chunk_size", "rag_top_k", "rag_max_context_chars"):
        if not _is_int(config[key]) or config[key] <= 0:
            raise ValueError("%s config.%s 必须是正整数，实际是 %r (文件: %s)" % (_TAG, key, config[key], path))
    if not _is_int(config["chunk_overlap"]) or config["chunk_overlap"] < 0:
        raise ValueError(
            "%s config.chunk_overlap 必须是非负整数，实际是 %r (文件: %s)" % (_TAG, config["chunk_overlap"], path)
        )
    if config["chunk_overlap"] >= config["chunk_size"]:
        raise ValueError(
            "%s config.chunk_overlap (%r) 必须小于 config.chunk_size (%r) (文件: %s)"
            % (_TAG, config["chunk_overlap"], config["chunk_size"], path)
        )
    for key in ("snapshot_file_name", "embedding_provider", "chunking_strategy"):
        if not isinstance(config[key], str) or not config[key].strip():
            raise ValueError("%s config.%s 必须是非空字符串 (文件: %s)" % (_TAG, key, path))


# ============================================================
#  通用加载函数 —— 通用内核 🟦
# ============================================================
def load_golden_dataset(
    yaml_path: Optional[str] = None,
) -> Tuple[List[Dict], List[Dict], Dict]:
    """从 YAML 加载 Golden Set 数据。

    Args:
        yaml_path: YAML 文件路径。None 时用 DEFAULT_YAML_PATH。

    Returns:
        (documents, queries, config)
        - documents: List[Dict]，每条含 filename / content
        - queries:   List[Dict]，每条含 query / description / expected_top_filename，
                     可选 expected_order / requires_real_embedding
        - config:    Dict，含 snapshot_file_name / embedding_provider / embedding_dim /
                     chunk_size / chunk_overlap / chunking_strategy / rag_top_k / rag_max_context_chars
                     (相关性下限不在这里: 测试传 min_score=None, 走应用默认值)

    Raises:
        FileNotFoundError: YAML 不存在
        ValueError: 数据校验不通过（见上面的校验函数）
    """
    path = Path(yaml_path) if yaml_path else DEFAULT_YAML_PATH
    if not path.is_file():
        raise FileNotFoundError(
            "%s YAML 文件不存在: %s\n  默认路径: %s\n  可用环境变量 GOLDEN_DATASET_PATH 指定其他路径"
            % (_TAG, path, DEFAULT_YAML_PATH)
        )

    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    for key in ("documents", "queries", "config"):
        if not isinstance(data, dict) or key not in data:
            raise ValueError("%s YAML 缺少必需字段: %s (文件: %s)" % (_TAG, key, path))

    documents = data["documents"]
    queries = data["queries"]
    config = dict(_CONFIG_DEFAULTS)
    config.update(data["config"])

    filenames = _validate_documents(documents, path)
    _validate_queries(queries, filenames, path)
    _validate_config(config, path)

    return documents, queries, config


def expected_filenames(case: Dict) -> List[str]:
    """一条查询期望命中的文档列表（expected_top_filename: 字符串 / 列表 / null → 列表）"""
    value = case.get("expected_top_filename")
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


# ============================================================
#  模块级常量 —— import 时加载一次，测试直接用
# ============================================================
GOLDEN_DOCUMENTS: List[Dict]
GOLDEN_QUERIES: List[Dict]
GOLDEN_CONFIG: Dict[str, Any]
GOLDEN_DOCUMENTS, GOLDEN_QUERIES, GOLDEN_CONFIG = load_golden_dataset()

# filename -> 文档，断言「chunk 正文和文档逐字相同」时按文件名取正文
GOLDEN_DOCUMENT_BY_FILENAME: Dict[str, Dict] = {doc["filename"]: doc for doc in GOLDEN_DOCUMENTS}
