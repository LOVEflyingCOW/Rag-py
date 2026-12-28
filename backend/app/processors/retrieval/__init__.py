"""检索处理

- reranker : Cross-Encoder 重排 (可选; 没装 sentence-transformers 或模型加载失败时自动跳过)

向量检索和混合检索在 app.services.vector_index / app.services.retrieval_service。
"""

from __future__ import annotations

from .reranker import (
    BaseReranker,
    CrossEncoderReranker,
    KeywordReranker,
    RerankerFactory,
    RerankerUnavailable,
    get_reranker,
)


__all__ = [
    "BaseReranker",
    "CrossEncoderReranker",
    "KeywordReranker",
    "RerankerFactory",
    "RerankerUnavailable",
    "get_reranker",
]
