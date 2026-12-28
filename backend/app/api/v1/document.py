"""Document API 路由

提供文档的上传、列表、详情、分块、删除，以及检索接口。

上传:
  - 文件类型不在支持列表里 → 415
  - 不超过 UPLOAD_INLINE_MAX_BYTES 的文件当场处理完, 返回 200, status 是 processed / skipped / failed
  - 更大的文件交给 Celery (有 worker 在跑时), 返回 202, status 是 processing, 之后用 GET /{doc_id} 查进度
  - 处理失败时 status=failed, 原因在 error_message
"""

from __future__ import annotations

import time

from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    CurrentUser,
    get_db_dep,
    optional_permission,
    require_permission,
)
from app.core.config import settings
from app.models.entities.document import Document
from app.models.entities.knowledge_base import KnowledgeBase
from app.models.response import ApiResponse
from app.models.schemas import (
    ChunkInfo,
    DocumentInfo,
    DocumentListResponse,
    DocumentUploadResponse,
    SearchResponse,
)
from app.services.access import kb_readable
from app.services.document_service import DocumentService, UnsupportedDocumentError
from app.services.ingestion import STATUS_PROCESSED, STATUS_QUEUED_MODE, STATUS_SKIPPED


router = APIRouter(prefix="/knowledge-bases/{kb_id}/documents", tags=["Documents"])

_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1MB

_UPLOAD_MESSAGES = {
    "processed": "文档处理完成，共 {chunks} 个分块",
    "skipped": "文档内容太少（少于 10 个字符），没有建立索引",
    "failed": "文档处理失败：{error}",
}


def _doc_info(doc: Document) -> DocumentInfo:
    return DocumentInfo(
        id=doc.id,
        knowledge_base_id=doc.knowledge_base_id,
        filename=doc.filename,
        file_type=doc.file_type,
        file_size=doc.file_size,
        status=doc.status,
        error_message=doc.error_message,
        total_chunks=doc.total_chunks,
        created_at=doc.created_at,
        updated_at=doc.updated_at,
    )


async def _read_limited(file: UploadFile, limit: int) -> bytes:
    """分块读取上传文件，超过 limit 时直接拒绝，避免整个文件读进内存"""
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="文件大小超过限制（最大 %d MB）" % (limit // (1024 * 1024)),
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _require_readable(db: AsyncSession, kb_id: int, user_id: Optional[int]) -> None:
    """读取类接口: 知识库不存在 → 404; 无权访问 → 403"""
    if (await db.execute(select(KnowledgeBase.id).where(KnowledgeBase.id == kb_id))).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在")
    if await kb_readable(db, kb_id, user_id) is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该知识库")


# ============================================================
# 上传文档
# ============================================================
@router.post("", response_model=ApiResponse[DocumentUploadResponse], status_code=status.HTTP_200_OK)
async def upload_document(
    kb_id: int,
    response: Response,
    file: UploadFile = File(..., description="要上传的文件 (.txt, .md, .pdf, .docx 等)"),
    chunk_size: Optional[int] = Form(None, ge=100, le=2000, description="分块大小（字符），默认使用知识库配置"),
    chunk_overlap: Optional[int] = Form(None, ge=0, le=500, description="分块重叠（字符），默认使用知识库配置"),
    current_user: CurrentUser = Depends(require_permission("document", "create")),
    db: AsyncSession = Depends(get_db_dep),
):
    """上传文档到知识库（仅知识库所有者或管理员）

    处理策略:
    - 小文件: 当场处理 (在线程里, 不阻塞服务), 响应里直接给出处理结果
    - 大文件: 交给 Celery 异步处理, 返回 202 和 status=processing, 通过 GET /{doc_id} 查进度
    """
    content = await _read_limited(file, settings.MAX_UPLOAD_SIZE)
    filename = file.filename or "unnamed.txt"

    service = DocumentService(db)
    try:
        submitted = await service.submit_upload(
            kb_id,
            current_user.user_id,
            filename,
            content,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            is_admin=current_user.is_admin,
        )
    except UnsupportedDocumentError as exc:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc)) from exc
    except ValueError as exc:
        # 文件名 / 路径不合法之类的输入问题
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if submitted is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在或无权访问")

    doc, mode = submitted
    if mode == STATUS_QUEUED_MODE:
        response.status_code = status.HTTP_202_ACCEPTED
        message = "文档已提交后台处理，请稍后通过 GET /{doc_id} 查看处理状态"
    elif mode == STATUS_PROCESSED:
        message = _UPLOAD_MESSAGES["processed"].format(chunks=doc.total_chunks)
    elif mode == STATUS_SKIPPED:
        message = _UPLOAD_MESSAGES["skipped"]
    else:
        message = _UPLOAD_MESSAGES["failed"].format(error=doc.error_message or "未知原因")

    return ApiResponse[DocumentUploadResponse](
        data=DocumentUploadResponse(document=_doc_info(doc), mode=mode, message=message)
    )


# ============================================================
# 文档列表
# ============================================================
@router.get("", response_model=ApiResponse[DocumentListResponse])
async def list_documents(
    kb_id: int,
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页数量"),
    current_user: Optional[CurrentUser] = Depends(optional_permission("document", "read")),
    db: AsyncSession = Depends(get_db_dep),
):
    """获取知识库的文档列表

    - 未登录用户: 仅能查看公开知识库
    - 已登录用户: 可以查看自己的和公开知识库
    """
    user_id = current_user.user_id if current_user else None
    await _require_readable(db, kb_id, user_id)

    docs, total = await DocumentService(db).list_documents(kb_id, user_id=user_id, page=page, page_size=page_size)

    return ApiResponse[DocumentListResponse](
        data=DocumentListResponse(
            items=[_doc_info(d) for d in docs],
            total=total,
            page=page,
            page_size=page_size,
        )
    )


# ============================================================
# 文档详情
# ============================================================
@router.get("/{doc_id}", response_model=ApiResponse[DocumentInfo])
async def get_document(
    kb_id: int,
    doc_id: int,
    current_user: Optional[CurrentUser] = Depends(optional_permission("document", "read")),
    db: AsyncSession = Depends(get_db_dep),
):
    """获取单个文档详情 (包括处理状态和失败原因)"""
    user_id = current_user.user_id if current_user else None
    doc = await DocumentService(db).get_document(doc_id, user_id=user_id)
    if doc is None or doc.knowledge_base_id != kb_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在或无权访问")
    return ApiResponse[DocumentInfo](data=_doc_info(doc))


# ============================================================
# 文档分块列表
# ============================================================
@router.get("/{doc_id}/chunks", response_model=ApiResponse[dict])
async def get_document_chunks(
    kb_id: int,
    doc_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: Optional[CurrentUser] = Depends(optional_permission("document", "read")),
    db: AsyncSession = Depends(get_db_dep),
):
    """获取文档的分块列表"""
    user_id = current_user.user_id if current_user else None
    service = DocumentService(db)
    doc = await service.get_document(doc_id, user_id=user_id)
    if doc is None or doc.knowledge_base_id != kb_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在或无权访问")

    chunks, total = await service.get_document_chunks(doc_id, user_id=user_id, page=page, page_size=page_size)
    return ApiResponse[dict](
        data={
            "items": [
                ChunkInfo(
                    id=c.id,
                    document_id=c.document_id,
                    content=c.content,
                    chunk_index=c.chunk_index,
                    vector_index=c.vector_index,
                )
                for c in chunks
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }
    )


# ============================================================
# 删除文档
# ============================================================
@router.delete("/{doc_id}", response_model=ApiResponse[dict])
async def delete_document(
    kb_id: int,
    doc_id: int,
    current_user: CurrentUser = Depends(require_permission("document", "delete")),
    db: AsyncSession = Depends(get_db_dep),
):
    """删除文档及其全部分块和向量（需要 document:delete 权限；仅限知识库所有者）"""
    success = await DocumentService(db).delete_document(
        doc_id, user_id=current_user.user_id, is_admin=current_user.is_admin
    )
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在或无权删除")
    return ApiResponse[dict](data={"message": "删除成功", "doc_id": doc_id})


# ============================================================
# 检索
# ============================================================
@router.post("/search", response_model=ApiResponse[SearchResponse])
async def search_knowledge_base(
    kb_id: int,
    query: str = Query(..., min_length=1, max_length=500, description="搜索查询文本"),
    top_k: int = Query(5, ge=1, le=50, description="返回最相关的结果数量"),
    min_score: Optional[float] = Query(
        0.0, ge=0.0, le=1.0, description="相关性下限 (余弦相似度)。默认 0 = 不过滤; 传 null 用系统配置的下限"
    ),
    current_user: Optional[CurrentUser] = Depends(optional_permission("retrieval", "use")),
    db: AsyncSession = Depends(get_db_dep),
):
    """在知识库中进行混合检索 (向量 + 关键词)

    - 返回最相关的分块（chunk）及分数
    - 未登录用户: 仅可搜索公开知识库
    - 已登录用户: 可以搜索自己的和公开知识库
    """
    user_id = current_user.user_id if current_user else None
    await _require_readable(db, kb_id, user_id)

    started = time.perf_counter()
    results = await DocumentService(db).search_in_kb(
        kb_id=kb_id, user_id=user_id, query_text=query, top_k=top_k, min_score=min_score
    )
    elapsed_ms = (time.perf_counter() - started) * 1000

    return ApiResponse[SearchResponse](
        data=SearchResponse(
            query=query,
            results=results,
            total=len(results),
            search_time_ms=elapsed_ms,
        )
    )


__all__ = ["router"]
