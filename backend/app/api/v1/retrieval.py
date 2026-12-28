"""Retrieval API - 向量索引管理与搜索

向量存在 chunks.embedding 里, 这里的「索引」指的是那一些向量:
  GET    /retrieval/status                   全局状态 (管理员)
  GET    /retrieval/index/{kb_id}            某个知识库的索引状态
  POST   /retrieval/index/{kb_id}/flush      给缺向量的 chunk 补算向量 (兼容旧路径)
  POST   /retrieval/index/{kb_id}/rebuild    清空并按当前 embedding 模型重建
  DELETE /retrieval/index/{kb_id}            清空向量 (下次检索时自动补算)
  POST   /retrieval/index/clear-memory       释放进程内缓存 (管理员)
  POST   /retrieval/search/{kb_id}           检索
  GET    /retrieval/stats/{kb_id}            知识库检索统计
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    CurrentUser,
    get_current_admin,
    get_db_dep,
    optional_permission,
    require_permission,
)
from app.models.database import _is_sqlite
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.models.response import ApiResponse
from app.models.schemas import (
    GlobalIndexStatusResponse,
    IndexOperationResponse,
    IndexStatusResponse,
    VectorSearchItem,
    VectorSearchQuery,
    VectorSearchResponse,
)
from app.processors.embedding.embedding_service import get_embedding_service
from app.services.access import kb_readable, requires_kb_owner_or_admin
from app.services.retrieval_service import RetrievalService, clear_keyword_cache
from app.services.vector_index import VectorIndex, clear_cache


router = APIRouter(prefix="/retrieval", tags=["Retrieval"])


def _backend_name() -> str:
    return "pgvector" if not _is_sqlite else "in-memory (from chunks.embedding)"


async def _require_owner_or_admin(db: AsyncSession, kb_id: int, user: CurrentUser) -> None:
    if await requires_kb_owner_or_admin(db, kb_id, user_id=user.user_id, is_admin=user.is_admin) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在或无权管理其索引")


async def _require_readable(db: AsyncSession, kb_id: int, user: Optional[CurrentUser]) -> None:
    """读取类接口: 知识库不存在 → 404; 无权访问 → 403 (不把「无权访问」伪装成空结果)"""
    if (await db.execute(select(KnowledgeBase.id).where(KnowledgeBase.id == kb_id))).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在")
    if await kb_readable(db, kb_id, user.user_id if user else None) is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该知识库")


# ---------- 全局索引状态 ----------
@router.get("/status", response_model=ApiResponse[GlobalIndexStatusResponse])
async def get_global_status(user: CurrentUser = Depends(get_current_admin), db: AsyncSession = Depends(get_db_dep)):
    """全局索引状态"""
    embedding = get_embedding_service()
    indexed_kbs = (
        await db.execute(select(func.count(func.distinct(Chunk.knowledge_base_id))).where(Chunk.embedding.is_not(None)))
    ).scalar()
    missing = (await db.execute(select(func.count(Chunk.id)).where(Chunk.embedding.is_(None)))).scalar()
    return ApiResponse[GlobalIndexStatusResponse](
        data=GlobalIndexStatusResponse(
            backend=_backend_name(),
            embedding_provider=embedding.provider_name,
            default_dim=embedding.dim,
            numpy_available=True,
            indexed_kbs=int(indexed_kbs or 0),
            missing_chunks=int(missing or 0),
            faiss_available=False,
        )
    )


# ---------- 知识库索引状态 ----------
@router.get("/index/{kb_id}", response_model=ApiResponse[IndexStatusResponse])
async def get_kb_index_status(
    kb_id: int,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "update")),
):
    """某个知识库的向量状态: 一共有多少 chunk、多少已经有向量"""
    await _require_owner_or_admin(db, kb_id, user)
    index_status = await VectorIndex(db).status(kb_id)
    return ApiResponse[IndexStatusResponse](
        data=IndexStatusResponse(
            knowledge_base_id=kb_id,
            exists=index_status["indexed_chunks"] > 0,
            backend=index_status["backend"],
            dim=index_status["embedding_dim"],
            total_chunks=index_status["total_chunks"],
            indexed_chunks=index_status["indexed_chunks"],
            missing_chunks=index_status["missing_chunks"],
            embedding_provider=index_status["embedding_provider"],
            total_vectors=index_status["indexed_chunks"],
        )
    )


# ---------- 补算 / 重建 / 清空 ----------
@router.post("/index/{kb_id}/flush", response_model=ApiResponse[IndexOperationResponse])
async def flush_kb_index(
    kb_id: int,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "update")),
):
    """给还没有向量的 chunk 补算向量 (老数据导入后、或换了 embedding 模型之后调用)"""
    await _require_owner_or_admin(db, kb_id, user)
    filled = await VectorIndex(db).ensure_indexed(kb_id)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=True,
            knowledge_base_id=kb_id,
            message="已为 %d 个片段补算向量" % filled,
        )
    )


@router.post("/index/{kb_id}/rebuild", response_model=ApiResponse[IndexOperationResponse])
async def rebuild_kb_index(
    kb_id: int,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "update")),
):
    """清空并按当前 embedding 模型重建这个知识库的全部向量"""
    await _require_owner_or_admin(db, kb_id, user)
    ok = await RetrievalService(db).rebuild_index(kb_id, user_id=user.user_id, is_admin=user.is_admin)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(success=ok, knowledge_base_id=kb_id, message="已按当前 embedding 模型重建索引")
    )


@router.delete("/index/{kb_id}", response_model=ApiResponse[IndexOperationResponse])
async def delete_kb_index(
    kb_id: int,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "update")),
):
    """清空这个知识库的向量 (文档不受影响; 下次检索时自动补算)"""
    await _require_owner_or_admin(db, kb_id, user)
    cleared = await VectorIndex(db).reset(kb_id)
    clear_keyword_cache()
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(success=True, knowledge_base_id=kb_id, message="已清空 %d 条向量" % cleared)
    )


@router.post("/index/clear-memory", response_model=ApiResponse[IndexOperationResponse])
async def clear_memory_cache(user: CurrentUser = Depends(get_current_admin)):
    """释放本进程的向量 / 关键词缓存"""
    clear_cache()
    clear_keyword_cache()
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(success=True, knowledge_base_id=0, message="本进程的索引缓存已释放")
    )


# ---------- 检索 ----------
@router.post("/search/{kb_id}", response_model=ApiResponse[VectorSearchResponse])
async def vector_search(
    kb_id: int,
    payload: VectorSearchQuery,
    db: AsyncSession = Depends(get_db_dep),
    current_user: Optional[CurrentUser] = Depends(optional_permission("retrieval", "use")),
):
    """在指定知识库里做混合检索 (向量 + 关键词)

    min_score: 相关性下限 (余弦相似度)。默认 0 = 不过滤; 传 null 用系统配置的下限。
    """
    user_id = current_user.user_id if current_user else None
    await _require_readable(db, kb_id, current_user)
    service = RetrievalService(db)
    hits = await service.search(
        kb_id, payload.query_text, user_id=user_id, top_k=payload.top_k, min_score=payload.min_score
    )
    items = [
        VectorSearchItem(
            chunk_id=hit.chunk_id,
            document_id=hit.document_id,
            document_filename=hit.document_filename,
            content_preview=hit.content[:120],
            vector_score=round(hit.vector_score, 4),
            bm25_score=round(hit.bm25_score, 4),
            keyword_score=round(hit.keyword_score, 4),
            final_score=round(hit.final_score, 4),
            rank=hit.rank,
            search_type=hit.search_type,
            metadata={"knowledge_base_id": kb_id},
        )
        for hit in hits
    ]
    return ApiResponse[VectorSearchResponse](
        data=VectorSearchResponse(
            knowledge_base_id=kb_id,
            query_text=payload.query_text,
            hits=len(items),
            items=items,
            backend=_backend_name(),
            min_score_applied=service._threshold(payload.min_score),
        )
    )


@router.get("/stats/{kb_id}", response_model=ApiResponse[dict])
async def kb_retrieval_stats(
    kb_id: int,
    db: AsyncSession = Depends(get_db_dep),
    current_user: Optional[CurrentUser] = Depends(optional_permission("retrieval", "use")),
):
    """知识库的检索统计 (文档数、分块数、向量状态)"""
    await _require_readable(db, kb_id, current_user)
    stats = await RetrievalService(db).get_kb_stats(kb_id, user_id=current_user.user_id if current_user else None)
    if stats is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在或无权访问")
    return ApiResponse[dict](data=stats)


__all__ = ["router"]
