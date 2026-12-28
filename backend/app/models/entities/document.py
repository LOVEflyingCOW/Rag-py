from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.core.clock import utcnow
from app.core.config import settings
from app.models.database import Base, _is_sqlite


# 向量列的类型:
#   PostgreSQL  pgvector 的 Vector(n), n 取自配置 EMBEDDING_DEFAULT_DIM (决定列类型, 见 app/cli.py reindex)
#   SQLite      JSON (开发 / 测试用, 没有固定维度)
if _is_sqlite:
    VectorType = JSON(none_as_null=True)
else:
    from pgvector.sqlalchemy import Vector

    VectorType = Vector(settings.EMBEDDING_DEFAULT_DIM)


class Document(Base):
    """文档表"""

    __tablename__ = "documents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    knowledge_base_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=False, index=True)
    filename = Column(String(500), nullable=False)
    file_path = Column(String(1000), nullable=True)
    file_type = Column(String(50))
    mime_type = Column(String(100))
    file_size = Column(Integer, default=0)
    description = Column(Text, nullable=True)
    content_text = Column(Text, nullable=True)
    # processing / processed / skipped / failed
    status = Column(String(50), default="pending")
    # status=failed 时说明原因 (解析失败、不支持的类型等); 成功时为空
    error_message = Column(Text, nullable=True)
    total_chunks = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow, server_default=func.now())
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    knowledge_base = relationship("KnowledgeBase", back_populates="documents")
    chunks = relationship("DocumentChunk", back_populates="document", lazy="dynamic")

    def __repr__(self):
        return "<Document(id=%d, filename='%s')>" % (self.id, self.filename)


class DocumentChunk(Base):
    """文档分块表

    embedding 列是向量检索的唯一事实来源:
      - 写入文档时把向量写进这一列
      - 删除 chunk 行, 向量自然跟着没了 (不存在「删了文档还能搜到」的问题)
    SQLite 模式下检索时把一个知识库的向量读进内存做精确搜索 (app.services.vector_index)。
    """

    __tablename__ = "chunks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False, index=True)
    knowledge_base_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=False, index=True)
    content = Column(Text, nullable=False)
    chunk_index = Column(Integer, default=0)
    metadata_ = Column("metadata", Text, nullable=True)
    # 历史字段: 旧版把向量写在独立的索引文件里, 用这个序号定位。现在只作为顺序信息保留
    vector_index = Column(Integer, default=-1)
    embedding = Column("embedding", VectorType, nullable=True)

    created_at = Column(DateTime, default=utcnow, server_default=func.now())

    document = relationship("Document", back_populates="chunks")

    __table_args__ = (
        # 同一篇文档的同一个位置只能有一个 chunk: 让「重复处理同一文档」不会越跑越多
        UniqueConstraint("document_id", "chunk_index", name="uq_chunks_document_chunk_index"),
        *(
            (
                # PostgreSQL: HNSW 余弦索引 (不依赖训练数据, 空表也能建)
                Index(
                    "ix_chunks_embedding_hnsw",
                    "embedding",
                    postgresql_using="hnsw",
                    postgresql_with={"m": 16, "ef_construction": 64},
                    postgresql_ops={"embedding": "vector_cosine_ops"},
                ),
            )
            if not _is_sqlite
            else ()
        ),
    )

    def __repr__(self):
        return "<DocumentChunk(id=%d, document_id=%d, index=%d)>" % (self.id, self.document_id, self.chunk_index)
