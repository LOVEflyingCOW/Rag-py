"""Embedding API - 文本向量化接口

全部需要登录 (以前是匿名可调、并且不计入限流: 任何人都可以用它消耗 CPU 或远程 API 额度)。
"""

from __future__ import annotations

import math

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_current_user, get_db_dep
from app.models.response import ApiResponse
from app.models.schemas import (
    EmbeddingStatus,
    EncodeRequest,
    EncodeResponse,
    EncodeSingleRequest,
    EncodingInfo,
    SimilarityRequest,
    SimilarityResponse,
)
from app.processors.embedding.embedding_service import (
    CachingEmbeddingProvider,
    EmbeddingService,
    cosine_similarity,
    get_embedding_service,
)


router = APIRouter(prefix="/embeddings", tags=["Embeddings"])


def _extract_cache_stats(service: EmbeddingService) -> Optional[Dict[str, Any]]:
    """如果外层是 Caching Provider，返回统计信息"""
    provider = getattr(service, "_provider", None)
    if isinstance(provider, CachingEmbeddingProvider):
        return provider.stats()
    return None


def _interpret_similarity(score: float, provider_name: str) -> str:
    """根据相似度给出文字描述。措辞取决于 embedding 的类型:

    真实的语义模型: 相似度高 = 意思相近。
    字面哈希向量 (hash): 相似度高只是说明两条文本字面上重合得多, 不代表意思相近。
    """
    if provider_name == "hash":
        if score >= 0.6:
            return "字面高度重合（大量相同的词或片段）"
        if score >= 0.35:
            return "字面部分重合"
        if score >= 0.15:
            return "字面重合很少"
        return "字面几乎不重合（注意: 本地向量不衡量语义，意思相近但用词不同的文本也会得到低分）"
    if score >= 0.85:
        return "语义高度相似（近乎复述）"
    if score >= 0.6:
        return "语义较相似（同一主题）"
    if score >= 0.35:
        return "存在部分语义关联"
    if score >= 0.15:
        return "语义较弱关联"
    return "语义几乎无关"


def _encoding_info(vector: list, dim: int) -> EncodingInfo:
    preview_n = min(5, dim)
    norm = math.sqrt(sum(x * x for x in vector))
    return EncodingInfo(
        dim=dim,
        norm=round(norm, 4),
        sample_preview=[round(x, 4) for x in vector[:preview_n]],
    )


# ---------- API ----------


@router.get("/status", response_model=ApiResponse[EmbeddingStatus])
async def get_status(current_user: CurrentUser = Depends(get_current_user)):
    """获取当前 Embedding 服务的状态与质量速览"""
    service = get_embedding_service()
    report = await service.quality_report_async()
    return ApiResponse[EmbeddingStatus](
        data=EmbeddingStatus(
            provider=report["provider"],
            dim=report["dim"],
            caching_enabled=isinstance(getattr(service, "_provider", None), CachingEmbeddingProvider),
            sample_similarity_matrix=report["cosine_similarity_matrix"],
            sample_texts=report["sample_texts"],
        )
    )


@router.post("/encode", response_model=ApiResponse[EncodeResponse])
async def encode_texts(
    payload: EncodeRequest,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_dep),  # 依赖会话是为了让 get_current_user 能查用户状态
):
    """对一组文本进行向量化

    - 返回向量维度、L2 范数、前若干维预览
    - 不返回完整向量（避免响应过大）
    """
    service = get_embedding_service()
    vectors = await service.encode_async(payload.texts)
    dim = service.dim
    return ApiResponse[EncodeResponse](
        data=EncodeResponse(
            provider=service.provider_name,
            dim=dim,
            count=len(vectors),
            items=[_encoding_info(vector, dim) for vector in vectors],
            cache_stats=_extract_cache_stats(service),
        )
    )


@router.post("/encode-single", response_model=ApiResponse[EncodeResponse])
async def encode_single_text(
    payload: EncodeSingleRequest,
    current_user: CurrentUser = Depends(get_current_user),
):
    """单文本向量化"""
    service = get_embedding_service()
    vector = await service.encode_single_async(payload.text)
    dim = service.dim
    return ApiResponse[EncodeResponse](
        data=EncodeResponse(
            provider=service.provider_name,
            dim=dim,
            count=1,
            items=[_encoding_info(vector, dim)],
            cache_stats=_extract_cache_stats(service),
        )
    )


@router.post("/similarity", response_model=ApiResponse[SimilarityResponse])
async def compute_similarity(
    payload: SimilarityRequest,
    current_user: CurrentUser = Depends(get_current_user),
):
    """计算两段文本的相似度（基于余弦相似度）"""
    service = get_embedding_service()
    vectors = await service.encode_async([payload.text_a, payload.text_b])
    score = cosine_similarity(vectors[0], vectors[1])
    return ApiResponse[SimilarityResponse](
        data=SimilarityResponse(
            provider=service.provider_name,
            score=round(float(score), 4),
            interpretation=_interpret_similarity(float(score), service.provider_name),
        )
    )


__all__ = ["router"]
