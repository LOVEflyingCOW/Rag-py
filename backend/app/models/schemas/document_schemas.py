from __future__ import annotations

from datetime import datetime
from typing import List, Optional

# Pydantic v1/v2 兼容
from pydantic import BaseModel, Field

from app.models.schemas._compat import ORMBaseModel


__all__ = [
    "DocumentInfo",
    "DocumentListResponse",
    "ChunkInfo",
    "DocumentUploadResponse",
    "DocumentUploadRequest",
    "SearchQuery",
    "SearchResult",
    "SearchResponse",
]


class DocumentUploadRequest(BaseModel):
    """文档上传请求（multipart/form-data 的附加参数）"""

    knowledge_base_id: int
    filename: Optional[str] = None
    description: Optional[str] = None


class DocumentInfo(ORMBaseModel):
    """文档信息响应"""

    id: int
    knowledge_base_id: int
    filename: str
    file_type: Optional[str] = None
    file_size: int = 0
    # pending / processing / processed / skipped / failed
    status: str = "pending"
    # status=failed 时的失败原因 (解析不了、类型不支持等)
    error_message: Optional[str] = None
    total_chunks: int = 0
    created_at: datetime
    updated_at: datetime


class DocumentListResponse(BaseModel):
    """文档列表响应"""

    items: List[DocumentInfo]
    total: int
    page: int
    page_size: int


class ChunkInfo(ORMBaseModel):
    """分块信息"""

    id: int
    document_id: int
    content: str
    chunk_index: int
    vector_index: int = -1


class DocumentUploadResponse(BaseModel):
    """文档上传响应"""

    document: DocumentInfo
    # processed / skipped / failed (当场处理完) 或 queued (已交给后台任务)
    mode: Optional[str] = None
    message: str = "文档已处理"


class SearchQuery(BaseModel):
    """搜索查询"""

    query: str = Field(..., min_length=1, max_length=500, description="查询文本")
    top_k: int = Field(5, ge=1, le=50, description="返回最相关的结果数量")
    min_score: Optional[float] = Field(
        0.0, ge=0.0, le=1.0, description="相关性下限 (余弦相似度)。默认 0 = 不过滤; 传 null 用系统配置的下限"
    )


class SearchResult(BaseModel):
    """单个搜索结果"""

    chunk_id: int
    document_id: int
    knowledge_base_id: int
    content: str
    # 排序分 (混合检索的融合分, 0~1)
    score: float
    # 查询与片段的余弦相似度 (0~1)
    vector_score: Optional[float] = None
    document_filename: Optional[str] = None


class SearchResponse(BaseModel):
    """搜索响应"""

    query: str
    results: List[SearchResult]
    total: int
    search_time_ms: float
