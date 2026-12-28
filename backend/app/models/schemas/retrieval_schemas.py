"""Retrieval API schemas - 向量索引管理 / 搜索 / 统计"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class VectorSearchQuery(BaseModel):
    """基于文本的向量搜索请求"""

    query_text: str = Field(..., min_length=1, max_length=2048)
    top_k: int = Field(default=5, ge=1, le=100)
    # 相关性下限 (余弦相似度)。默认 0 = 不过滤; 传 null 用系统配置的下限
    min_score: Optional[float] = Field(default=0.0, ge=0.0, le=1.0)


class VectorSearchItem(BaseModel):
    """单个搜索结果项"""

    chunk_id: int
    document_id: int
    document_filename: Optional[str] = None
    content_preview: Optional[str] = None
    # 查询与片段的余弦相似度 (0~1)
    vector_score: float
    bm25_score: float = 0.0
    keyword_score: float = 0.0
    # 排序分: 融合 (或重排) 得分, 0~1
    final_score: float
    rank: int = 0
    search_type: str = "hybrid"
    # 兼容字段: chunk 在其文档里的序号 (旧版是索引文件里的位置)
    vector_index: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None


class VectorSearchResponse(BaseModel):
    """搜索结果响应"""

    knowledge_base_id: int
    query_text: str
    hits: int
    items: List[VectorSearchItem]
    backend: str
    min_score_applied: float = 0.0


class IndexStatusResponse(BaseModel):
    """向量索引状态 (向量存在 chunks.embedding 里, 这里的数字都来自数据库)"""

    knowledge_base_id: int
    # 是否有向量: indexed_chunks > 0
    exists: bool
    loaded: bool = True
    backend: Optional[str] = None
    dim: Optional[int] = None
    total_chunks: int = 0
    indexed_chunks: int = 0
    missing_chunks: int = 0
    embedding_provider: Optional[str] = None
    # 以下为兼容旧响应保留的字段, 不再有实际含义
    consistent: Optional[bool] = True
    total_vectors: Optional[int] = None
    issues: Optional[List[str]] = None


class IndexOperationResponse(BaseModel):
    """索引操作结果"""

    success: bool
    knowledge_base_id: int
    message: str
    details: Optional[Dict[str, Any]] = None


class GlobalIndexStatusResponse(BaseModel):
    """全局索引状态"""

    backend: str
    embedding_provider: str
    default_dim: int
    numpy_available: bool
    # 有向量的知识库数量
    indexed_kbs: int = 0
    # 还没有向量的 chunk 总数 (这些会在下次检索时自动补算)
    missing_chunks: int = 0
    # 兼容字段
    base_dir: str = ""
    total_kbs_on_disk: int = 0
    stored_kbs: List[int] = []
    faiss_available: bool = False


__all__ = [
    "VectorSearchQuery",
    "VectorSearchItem",
    "VectorSearchResponse",
    "IndexStatusResponse",
    "IndexOperationResponse",
    "GlobalIndexStatusResponse",
]
