"""Processors - 数据处理管道

document  - 文档文本提取与分块
embedding - 文本向量化服务
retrieval - 重排 (可选)
llm       - 大语言模型调用（DeepSeek / OpenAI / Mock）
"""

from __future__ import annotations

from .document.chunker_factory import ChunkerFactory, ChunkResult
from .document.document_processor import SUPPORTED_EXTENSIONS, DocumentExtractionError, DocumentProcessor
from .document.markdown_parser import (
    MarkdownBlock,
    MarkdownParser,
    ParsedMarkdown,
    parse_markdown,
)
from .document.semantic_chunker import SemanticChunker, chunk_text
from .embedding.embedding_service import (
    BaseEmbeddingProvider,
    CachingEmbeddingProvider,
    EmbeddingService,
    MockEmbeddingProvider,
    RemoteAPIEmbeddingProvider,
    get_embedding_service,
    reset_embedding_service,
)
from .llm.llm_service import (
    BaseLLMProvider,
    ChatMessage,
    ChatResult,
    HTTPLLMProvider,
    LLMService,
    MockLLMProvider,
    get_llm_service,
    reset_llm_service,
)
from .retrieval.reranker import (
    BaseReranker,
    CrossEncoderReranker,
    KeywordReranker,
    RerankerFactory,
    RerankerUnavailable,
    get_reranker,
)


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
    "BaseEmbeddingProvider",
    "MockEmbeddingProvider",
    "RemoteAPIEmbeddingProvider",
    "CachingEmbeddingProvider",
    "EmbeddingService",
    "get_embedding_service",
    "reset_embedding_service",
    "BaseLLMProvider",
    "MockLLMProvider",
    "HTTPLLMProvider",
    "LLMService",
    "ChatMessage",
    "ChatResult",
    "get_llm_service",
    "reset_llm_service",
    "BaseReranker",
    "CrossEncoderReranker",
    "KeywordReranker",
    "RerankerFactory",
    "RerankerUnavailable",
    "get_reranker",
]
