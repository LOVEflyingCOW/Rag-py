"""文档处理模块

- document_processor : 基础文本提取（TXT/Markdown/PDF/Word/HTML/CSV 等）和默认的分块方式
- markdown_parser    : Markdown 结构化解析（标题/代码/表格/列表/引用）
- semantic_chunker   : 语义感知分块（尊重 Markdown 结构 + 句子边界）
- chunker_factory    : 按策略选择分块器 (recursive / markdown / semantic)

入库流程本身在 app.services.ingestion (接口层和 Celery 共用)。
"""

from __future__ import annotations

from .chunker_factory import ChunkerFactory, ChunkResult
from .document_processor import SUPPORTED_EXTENSIONS, DocumentExtractionError, DocumentProcessor
from .markdown_parser import (
    MarkdownBlock,
    MarkdownParser,
    ParsedMarkdown,
    parse_markdown,
)
from .semantic_chunker import SemanticChunker, chunk_text


__all__ = [
    "DocumentProcessor",
    "DocumentExtractionError",
    "SUPPORTED_EXTENSIONS",
    "MarkdownBlock",
    "ParsedMarkdown",
    "MarkdownParser",
    "parse_markdown",
    "SemanticChunker",
    "chunk_text",
    "ChunkResult",
    "ChunkerFactory",
]
