"""Retrieval API - 向量索引管理与搜索"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.response import ApiResponse
from app.api.dependencies import (
    get_current_user,
    get_current_user_optional,
    get_current_admin,
    get_db_dep,
    CurrentUser,
)
from app.models.schemas import (
    VectorSearchQuery,
    VectorSearchItem,
    VectorSearchResponse,
    IndexStatusResponse,
    IndexOperationResponse,
    GlobalIndexStatusResponse,
)
from app.processors import (
    EmbeddingService,
    VectorStoreManager,
    _HAS_FAISS,
    _HAS_NUMPY,
)
from app.services.access import kb_readable, requires_kb_owner_or_admin

router = APIRouter(prefix="/retrieval", tags=["Retrieval"])

# 全局 VectorStoreManager 单例
_manager_singleton: Optional[VectorStoreManager] = None
_embedding_singleton: Optional[EmbeddingService] = None


def _get_manager() -> VectorStoreManager:
    global _manager_singleton
    if _manager_singleton is None:
        _manager_singleton = VectorStoreManager(
            base_dir=settings.VECTOR_STORE_DIR,
            default_dim=settings.EMBEDDING_DEFAULT_DIM,
            prefer_faiss=True,
        )
    return _manager_singleton


def _get_embedding() -> EmbeddingService:
    global _embedding_singleton
    if _embedding_singleton is None:
        _embedding_singleton = EmbeddingService.from_settings(settings)
    return _embedding_singleton


async def _require_owner_or_admin(
    db: AsyncSession,
    kb_id: int,
    user: CurrentUser,
) -> None:
    if await requires_kb_owner_or_admin(
        db, kb_id, user_id=user.user_id, is_admin=user.is_admin
    ) is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权管理该知识库索引",
        )


async def _require_readable(
    db: AsyncSession,
    kb_id: int,
    user: Optional[CurrentUser],
) -> None:
    user_id = user.user_id if user else None
    if await kb_readable(db, kb_id, user_id) is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权访问该知识库",
        )


# ---------- 全局索引状态 ----------
@router.get("/status", response_model=ApiResponse[GlobalIndexStatusResponse])
async def get_global_status(
    manager: VectorStoreManager = Depends(_get_manager),
    user: CurrentUser = Depends(get_current_admin),
):
    """全局索引状态 - 列出磁盘上所有知识库索引"""
    stored = manager.list_stored_kbs()
    return ApiResponse[GlobalIndexStatusResponse](
        data=GlobalIndexStatusResponse(
            base_dir=manager.base_dir,
            total_kbs_on_disk=len(stored),
            stored_kbs=stored,
            faiss_available=bool(_HAS_FAISS),
            numpy_available=bool(_HAS_NUMPY),
            default_dim=manager.default_dim,
        )
    )


# ---------- 知识库索引状态 ----------
@router.get("/index/{kb_id}", response_model=ApiResponse[IndexStatusResponse])
async def get_kb_index_status(
    kb_id: int,
    manager: VectorStoreManager = Depends(_get_manager),
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(get_current_user),
):
    """查询某个知识库的向量索引状态"""
    await _require_owner_or_admin(db, kb_id, user)
    st = manager.get_status(kb_id)
    return ApiResponse[IndexStatusResponse](
        data=IndexStatusResponse(
            knowledge_base_id=kb_id,
            exists=st.get("exists", False),
            loaded=st.get("loaded", False),
            consistent=st.get("consistent"),
            backend=st.get("backend"),
            dim=st.get("dim"),
            total_vectors=st.get("total_vectors"),
            next_index=st.get("next_index"),
            metadata_count=st.get("metadata_count"),
            nlist=st.get("nlist"),
            nprobe=st.get("nprobe"),
            is_trained=st.get("is_trained"),
            ntotal=st.get("ntotal"),
            issues=st.get("issues"),
            path=st.get("path"),
        )
    )


# ---------- 强制落盘 ----------
@router.post("/index/{kb_id}/flush", response_model=ApiResponse[IndexOperationResponse])
async def flush_kb_index(
    kb_id: int,
    manager: VectorStoreManager = Depends(_get_manager),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """将内存中的向量索引强制写入磁盘

    ⚠️ 必须登录（TD-5 修复：原 get_current_user_optional 形同虚设，匿名能 flush）
    """
    await _require_owner_or_admin(db, kb_id, user)
    ok = manager.save(kb_id)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=ok,
            knowledge_base_id=kb_id,
            message=("已写入磁盘" if ok else "该知识库未在内存中加载或写入失败"),
        )
    )


# ---------- 删除索引 ----------
@router.delete("/index/{kb_id}", response_model=ApiResponse[IndexOperationResponse])
async def delete_kb_index(
    kb_id: int,
    manager: VectorStoreManager = Depends(_get_manager),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """删除某个知识库的向量索引（同时清内存和磁盘）

    ⚠️ 必须登录（TD-5 修复：原代码完全没加 Depends(get_current_user)，匿名能 DELETE）
    """
    await _require_owner_or_admin(db, kb_id, user)
    ok = manager.delete(kb_id)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=ok,
            knowledge_base_id=kb_id,
            message=("已删除索引" if ok else "没有可删除的索引"),
        )
    )


# ---------- 清理内存缓存 ----------
@router.post("/index/clear-memory", response_model=ApiResponse[IndexOperationResponse])
async def clear_memory_cache(
    manager: VectorStoreManager = Depends(_get_manager),
    user: CurrentUser = Depends(get_current_admin),
):
    """释放内存中已加载的所有索引（磁盘文件保留）"""
    manager.clear_memory(None)
    return ApiResponse[IndexOperationResponse](
        data=IndexOperationResponse(
            success=True,
            knowledge_base_id=0,
            message="内存中的所有向量索引已释放",
        )
    )


# ---------- 直接向量搜索 (文本 -> 向量 -> top_k) ----------
@router.post("/search/{kb_id}", response_model=ApiResponse[VectorSearchResponse])
async def vector_search(
    kb_id: int,
    payload: VectorSearchQuery,
    manager: VectorStoreManager = Depends(_get_manager),
    embedding: EmbeddingService = Depends(_get_embedding),
    db: AsyncSession = Depends(get_db_dep),
    current_user: Optional[CurrentUser] = Depends(get_current_user_optional),
):
    """基于文本在指定知识库做向量相似度搜索

    - 自动编码查询文本
    - 检索 top_k 个相似 chunk
    - 过滤 score 低于 min_score 的结果
    """
    await _require_readable(db, kb_id, current_user)
    store = manager.get_store(kb_id, dim=embedding.dim)
    if store.total() == 0:
        return ApiResponse[VectorSearchResponse](
            data=VectorSearchResponse(
                knowledge_base_id=kb_id,
                query_text=payload.query_text,
                hits=0,
                items=[],
                backend=store.stats().get("backend", "unknown"),
            )
        )

    # 编码查询
    query_vec = embedding.encode_single(payload.query_text)

    # 搜索
    raw_results = store.search(query_vec, top_k=payload.top_k)

    items = []
    for r in raw_results:
        # store.search 返回 List[Dict]: {"index": int, "score": float, "metadata": Dict}
        vec_idx = r.get("index")
        score = r.get("score", 0.0)
        meta = r.get("metadata") or store.get_metadata(vec_idx) or {}
        if score < payload.min_score:
            continue
        items.append(
            VectorSearchItem(
                vector_index=vec_idx,
                score=float(score),
                chunk_id=meta.get("chunk_id"),
                document_id=meta.get("document_id"),
                content_preview=(meta.get("content") or "")[:120] if meta.get("content") else None,
                metadata=meta,
            )
        )

    return ApiResponse[VectorSearchResponse](
        data=VectorSearchResponse(
            knowledge_base_id=kb_id,
            query_text=payload.query_text,
            hits=len(items),
            items=items,
            backend=store.stats().get("backend", "unknown"),
        )
    )


__all__ = ["router", "_get_manager", "_get_embedding"]
