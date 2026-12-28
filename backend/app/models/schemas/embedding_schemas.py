"""Embedding API 请求/响应 Schema"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, validator


# 一次最多向量化多少条文本、每条最长多少字符 (这是一组计算 / 花钱的接口, 不能没有上限)
MAX_ENCODE_TEXTS = 32
MAX_ENCODE_CHARS = 8000
# 一次请求里所有文本的总字符上限
MAX_ENCODE_TOTAL_CHARS = 64000


class EncodeRequest(BaseModel):
    """文本 -> 向量 编码请求"""

    texts: List[str] = Field(
        ...,
        min_items=1,
        max_items=MAX_ENCODE_TEXTS,
        description="待编码的文本列表 (最多 %d 条, 每条 %d 字符)" % (MAX_ENCODE_TEXTS, MAX_ENCODE_CHARS),
    )

    @validator("texts", each_item=True)
    def _limit_length(cls, value: str) -> str:
        if len(value) > MAX_ENCODE_CHARS:
            raise ValueError("单条文本不能超过 %d 字符" % MAX_ENCODE_CHARS)
        return value

    @validator("texts")
    def _limit_total(cls, value: List[str]) -> List[str]:
        total = sum(len(text) for text in value)
        if total > MAX_ENCODE_TOTAL_CHARS:
            raise ValueError("所有文本总长度不能超过 %d 字符" % MAX_ENCODE_TOTAL_CHARS)
        return value


class EncodeSingleRequest(BaseModel):
    """单文本编码请求"""

    text: str = Field(..., min_length=1, max_length=8192, description="待编码的文本")


class EncodingInfo(BaseModel):
    """单个编码结果（不含完整向量，避免响应过大）"""

    dim: int
    norm: float
    sample_preview: List[float]  # 前 N 维预览


class EncodeResponse(BaseModel):
    """编码响应"""

    provider: str
    dim: int
    count: int
    items: List[EncodingInfo]
    cache_stats: Optional[Dict[str, Any]] = None


class SimilarityRequest(BaseModel):
    """相似度计算请求"""

    text_a: str = Field(..., min_length=1, max_length=4096)
    text_b: str = Field(..., min_length=1, max_length=4096)


class SimilarityResponse(BaseModel):
    """相似度响应"""

    provider: str
    score: float
    interpretation: str


class EmbeddingStatus(BaseModel):
    """Embedding 服务状态"""

    provider: str
    dim: int
    caching_enabled: bool
    sample_similarity_matrix: List[List[float]]
    sample_texts: List[str]


__all__ = [
    "EncodeRequest",
    "EncodeSingleRequest",
    "EncodingInfo",
    "EncodeResponse",
    "SimilarityRequest",
    "SimilarityResponse",
    "EmbeddingStatus",
]
