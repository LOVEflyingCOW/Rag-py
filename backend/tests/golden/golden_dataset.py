"""P1-O-1.5 · Golden Set 数据 Loader —— RAG Snapshot 回归的「固定语料 + 期望」

TD-2 重构说明:
  原本 GOLDEN_DOCUMENTS / GOLDEN_QUERIES / 配置参数都硬编码在本文件里，
  新项目接入需要改 Python 代码，违背「通用内核 🟦 + 项目适配层 🟨」原则。

  现在改成 loader 模式:
    - 数据外置到 golden_dataset.yaml（项目适配层 🟨）
    - 本文件只保留「通用加载逻辑」（通用内核 🟦），新项目复制本文件不用改代码
    - 通过环境变量 GOLDEN_DATASET_PATH 或 load_golden_dataset(path) 支持自定义路径

设计原则（数据层面，搬自原文件，保留语义）:
  1. 确定性优先: 每篇文档是一段独立、关键词明确的纯文本；
     MockEmbeddingProvider(dim=384, seed=42) 用 hash+ngram 累加，
     「query 和对应 doc 共享 ngram」→ top-1 必然命中。
  2. 主题互斥: 6 篇文档覆盖 6 个不相关主题，避免向量空间重叠误命中。
  3. 中英混合: 6 篇里 5 中文 + 1 英文，验证 Mock Embedding 的中英文兼容。
  4. 查询覆盖: 8 条 query = 6 直接命中 + 2 模糊/语义变体，
     用于同时验证「检索召回」和「LLM 引用格式」。

通用化说明（新项目接入）:
  - 复制 tests/golden/ 整个目录（本文件 + golden_dataset.yaml + snapshot_utils.py）
  - 只改 golden_dataset.yaml 里的 documents / queries / config 为你项目的语料
  - 保持每条 query 的 `expected_top_filename` 字段对齐文档 filename
  - 模糊查询可以省略 `expected_top_filename`（设为 null，仅做 snapshot 不做 top-1 断言）
  - 本 loader 文件不用动一行代码
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ============================================================
#  PyYAML —— 显式依赖（原为传递依赖，TD-2 后变为直接依赖）
# ============================================================
try:
    import yaml  # type: ignore
except ImportError as _e:  # pragma: no cover
    raise ImportError(
        "[golden_dataset] PyYAML 未安装。TD-2 后 Golden Set 数据从 YAML 加载，"
        "请运行: pip install PyYAML>=6.0"
    ) from _e


# ============================================================
#  默认 YAML 路径（同目录下的 golden_dataset.yaml）
#  支持环境变量 GOLDEN_DATASET_PATH 覆盖（多项目/多套语料场景）
# ============================================================
_DEFAULT_YAML_NAME = "golden_dataset.yaml"
_THIS_DIR = Path(__file__).resolve().parent
DEFAULT_YAML_PATH = Path(
    os.environ.get("GOLDEN_DATASET_PATH", str(_THIS_DIR / _DEFAULT_YAML_NAME))
)


# ============================================================
#  通用加载函数 —— 通用内核 🟦
#  任何项目都可以调 load_golden_dataset(yaml_path) 拿到标准结构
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
        - queries:   List[Dict]，每条含 query / expected_top_filename / description
        - config:    Dict，含 snapshot_file_name / mock_embedding_dim /
                     mock_embedding_seed / rag_top_k / rag_min_score

    YAML 结构:
        documents: [ {filename, content}, ... ]
        queries:   [ {query, expected_top_filename, description}, ... ]
        config:    { snapshot_file_name, mock_embedding_dim, mock_embedding_seed,
                     rag_top_k, rag_min_score }

    通用化: 本函数不依赖任何项目特定代码，新项目可以直接复用。
    """
    path = Path(yaml_path) if yaml_path else DEFAULT_YAML_PATH
    if not path.is_file():
        raise FileNotFoundError(
            "[golden_dataset] YAML 文件不存在: %s\n"
            "  默认路径: %s\n"
            "  可用环境变量 GOLDEN_DATASET_PATH 指定其他路径" % (path, DEFAULT_YAML_PATH)
        )

    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    # ---- 基础校验（早失败，避免后续 fixture 报莫名其妙的错）----
    for key in ("documents", "queries", "config"):
        if key not in data:
            raise ValueError(
                "[golden_dataset] YAML 缺少必需字段: %s (文件: %s)" % (key, path)
            )

    documents = data["documents"]
    queries = data["queries"]
    config = data["config"]

    # ---- documents 校验 ----
    for i, doc in enumerate(documents):
        if "filename" not in doc or "content" not in doc:
            raise ValueError(
                "[golden_dataset] documents[%d] 缺少 filename/content (文件: %s)" % (i, path)
            )
        if not isinstance(doc["content"], str):
            raise ValueError(
                "[golden_dataset] documents[%d].content 必须是字符串 (文件: %s)" % (i, path)
            )

    # ---- queries 校验 ----
    for i, q in enumerate(queries):
        for k in ("query", "description"):
            if k not in q:
                raise ValueError(
                    "[golden_dataset] queries[%d] 缺少 %s (文件: %s)" % (i, k, path)
                )
        # expected_top_filename 可以为 null（模糊查询），但 key 必须存在
        if "expected_top_filename" not in q:
            raise ValueError(
                "[golden_dataset] queries[%d] 缺少 expected_top_filename (文件: %s)\n"
                "  模糊查询请显式写 expected_top_filename: null" % (i, path)
            )

    # ---- config 校验 + 默认值 ----
    config_defaults = {
        "snapshot_file_name": "golden_rag_snapshot.json",
        "mock_embedding_dim": 384,
        "mock_embedding_seed": 42,
        "rag_top_k": 3,
        "rag_min_score": 0.0,
    }
    for k, default_v in config_defaults.items():
        if k not in config:
            # 缺字段时用默认值，不报错（向后兼容）
            config[k] = default_v

    return documents, queries, config


# ============================================================
#  模块级常量 —— 向后兼容
#  test_rag_snapshot.py 直接 from golden_dataset import GOLDEN_DOCUMENTS ...
#  所以这里在 import 时就加载一次 YAML，把结果暴露成模块属性。
#  多次 import 只读一次磁盘（_LOADED 缓存）。
# ============================================================
_LOADED: Optional[Tuple[List[Dict], List[Dict], Dict]] = None


def _ensure_loaded() -> Tuple[List[Dict], List[Dict], Dict]:
    """单例加载（模块级缓存，避免重复读磁盘）。"""
    global _LOADED
    if _LOADED is None:
        _LOADED = load_golden_dataset()
    return _LOADED


# ---- 暴露为模块属性（向后兼容 test_rag_snapshot.py 的 import）----
_documents, _queries, _config = _ensure_loaded()

GOLDEN_DOCUMENTS: List[Dict] = _documents
GOLDEN_QUERIES: List[Dict] = _queries

# config 里的字段也暴露成模块属性（保持原 API 不变）
SNAPSHOT_FILE_NAME: str = _config["snapshot_file_name"]
MOCK_EMBEDDING_DIM: int = _config["mock_embedding_dim"]
MOCK_EMBEDDING_SEED: int = _config["mock_embedding_seed"]
RAG_TOP_K: int = _config["rag_top_k"]
RAG_MIN_SCORE: float = _config["rag_min_score"]

# 额外暴露整个 config dict（新代码可以用 config 拿到所有参数）
GOLDEN_CONFIG: Dict = _config


# ============================================================
#  reload_golden_dataset(yaml_path) —— 测试辅助
#  允许在测试中切换到不同 YAML（多语料场景），并刷新模块级常量
# ============================================================
def reload_golden_dataset(yaml_path: str) -> Tuple[List[Dict], List[Dict], Dict]:
    """重新加载指定路径的 YAML，并刷新模块级常量。

    主要用途:
      - 测试 loader 自身（换不同 YAML 验证加载逻辑）
      - 同一进程跑多套 Golden Set（切语料）

    注意: 会修改模块级 GOLDEN_DOCUMENTS / GOLDEN_QUERIES / 配置常量，
    生产代码不要随意调用。
    """
    global _LOADED, GOLDEN_DOCUMENTS, GOLDEN_QUERIES, SNAPSHOT_FILE_NAME
    global MOCK_EMBEDDING_DIM, MOCK_EMBEDDING_SEED, RAG_TOP_K, RAG_MIN_SCORE, GOLDEN_CONFIG

    _LOADED = load_golden_dataset(yaml_path)
    docs, queries, cfg = _LOADED

    GOLDEN_DOCUMENTS = docs
    GOLDEN_QUERIES = queries
    SNAPSHOT_FILE_NAME = cfg["snapshot_file_name"]
    MOCK_EMBEDDING_DIM = cfg["mock_embedding_dim"]
    MOCK_EMBEDDING_SEED = cfg["mock_embedding_seed"]
    RAG_TOP_K = cfg["rag_top_k"]
    RAG_MIN_SCORE = cfg["rag_min_score"]
    GOLDEN_CONFIG = cfg

    return _LOADED
