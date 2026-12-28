"""M7-4 · 分块参数在知识库一级生效: chunk_size / chunk_overlap 取知识库自己的配置, 策略取全局 CHUNKING_STRATEGY

验收: 分块数和重叠符合配置。这里走真实的入库路径 (DocumentService.ingest_text → ingestion.process_document →
ChunkerFactory), 再从数据库里把 chunk 读出来量。embedding 是字面哈希, 不依赖网络。
"""

from __future__ import annotations

import json

import pytest

from sqlalchemy import select

from app.core.config import settings
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.services.document_service import DocumentService


PARAGRAPH = "第 %d 段：这一段文字用来验证分块配置是否生效，每一节都写得足够长，分块器有东西可以切。"
LONG_TEXT = "\n\n".join((PARAGRAPH % index) * 2 for index in range(1, 21))  # 20 段, 每段约 90 字
MARKDOWN_TEXT = (
    "# 退款政策\n\n签收后三十天内可以申请退货，退款原路退回到支付账户。\n\n"
    "## 例外\n\n定制商品和清仓商品不支持退货。\n\n"
    "# 年假制度\n\n入职满一年后每年享有五天带薪年假，当年未休完的可以结转到次年三月底。\n"
)


@pytest.fixture(autouse=True)
def recursive_strategy(monkeypatch):
    """分块策略是全局配置 (知识库只存大小和重叠); 测试环境可能被别处改过, 这里钉住"""
    monkeypatch.setattr(settings, "CHUNKING_STRATEGY", "recursive")
    yield


@pytest.fixture
async def make_kb(db_session, test_user):
    async def _make(name: str, chunk_size: int, chunk_overlap: int) -> KnowledgeBase:
        kb = KnowledgeBase(name=name, user_id=test_user.id, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        db_session.add(kb)
        await db_session.commit()
        return kb

    return _make


@pytest.fixture
async def rows_of(db_session):
    """入库一篇文本, 返回它落在数据库里的 chunk: [{"content": …, "metadata": {…}}, …] 按顺序"""

    async def _rows_of(kb: KnowledgeBase, text: str, filename: str) -> list:
        document = await DocumentService(db_session).ingest_text(kb.id, filename, text)
        assert document is not None and document.status == "processed", document.error_message
        rows = (
            await db_session.execute(
                select(Chunk.content, Chunk.metadata_)
                .where(Chunk.document_id == document.id)
                .order_by(Chunk.chunk_index)
            )
        ).all()
        assert document.total_chunks == len(rows)
        return [
            {"content": content, "metadata": json.loads(metadata) if metadata else {}} for content, metadata in rows
        ]

    return _rows_of


@pytest.fixture
async def chunks_of(rows_of):
    async def _chunks_of(kb: KnowledgeBase, text: str, filename: str) -> list:
        return [row["content"] for row in await rows_of(kb, text, filename)]

    return _chunks_of


class TestKnowledgeBaseChunkSettings:
    async def test_size_and_overlap_come_from_the_knowledge_base(self, make_kb, chunks_of):
        big = await make_kb("big", chunk_size=800, chunk_overlap=0)
        small = await make_kb("small", chunk_size=200, chunk_overlap=20)

        big_chunks = await chunks_of(big, LONG_TEXT, "a.txt")
        small_chunks = await chunks_of(small, LONG_TEXT, "b.txt")

        assert 2 <= len(big_chunks) < len(small_chunks), (len(big_chunks), len(small_chunks))
        # 块的正文不超过 chunk_size, 加上重叠后不超过 chunk_size + chunk_overlap (合并小块时允许略宽一点)
        assert max(len(chunk) for chunk in big_chunks) <= 800 + 60
        assert max(len(chunk) for chunk in small_chunks) <= 200 + 20 + 60
        assert min(len(chunk) for chunk in small_chunks) > 60, "不会切出一堆碎片"

    async def test_adjacent_chunks_overlap_by_the_configured_amount(self, make_kb, chunks_of):
        kb = await make_kb("overlap", chunk_size=200, chunk_overlap=30)

        chunks = await chunks_of(kb, LONG_TEXT, "c.txt")

        assert len(chunks) >= 3
        for previous, current in zip(chunks, chunks[1:]):
            # 每一块 (第一块除外) 开头是上一块正文结尾的 30 个字
            assert current[:30] and current[:30] in previous, (previous[-40:], current[:40])

    async def test_zero_overlap_produces_disjoint_chunks(self, make_kb, chunks_of):
        kb = await make_kb("no-overlap", chunk_size=200, chunk_overlap=0)

        chunks = await chunks_of(kb, LONG_TEXT, "d.txt")

        assert len(chunks) >= 3
        for previous, current in zip(chunks, chunks[1:]):
            assert not current.startswith(previous[-10:])

    async def test_every_setting_leaves_the_whole_text_in(self, make_kb, chunks_of):
        """不管怎么切, 原文每个段落都得在某个 chunk 里 (重叠只增不减)"""
        kb = await make_kb("whole", chunk_size=150, chunk_overlap=10)

        chunks = await chunks_of(kb, LONG_TEXT, "e.txt")

        joined = "\n".join(chunks)
        for index in range(1, 21):
            assert (PARAGRAPH % index) in joined


class TestMarkdownStrategy:
    async def test_each_heading_becomes_a_section_and_its_title_is_kept(self, make_kb, rows_of, monkeypatch):
        """按标题切: 每个标题 (含二级标题) 带着自己的正文成一块, 所属标题记在 chunk 的 metadata 里"""
        monkeypatch.setattr(settings, "CHUNKING_STRATEGY", "markdown")
        kb = await make_kb("md", chunk_size=500, chunk_overlap=0)

        rows = await rows_of(kb, MARKDOWN_TEXT, "policy.md")

        assert [row["content"] for row in rows] == [
            "退款政策\n\n签收后三十天内可以申请退货，退款原路退回到支付账户。",
            "例外\n\n定制商品和清仓商品不支持退货。",
            "年假制度\n\n入职满一年后每年享有五天带薪年假，当年未休完的可以结转到次年三月底。",
        ]
        assert [(row["metadata"]["heading"], row["metadata"]["heading_level"]) for row in rows] == [
            ("退款政策", 1),
            ("例外", 2),
            ("年假制度", 1),
        ]
        assert {row["metadata"]["strategy"] for row in rows} == {"markdown"}

    async def test_a_non_markdown_document_falls_back_instead_of_losing_text(self, make_kb, chunks_of, monkeypatch):
        monkeypatch.setattr(settings, "CHUNKING_STRATEGY", "markdown")
        kb = await make_kb("md-plain", chunk_size=300, chunk_overlap=0)

        chunks = await chunks_of(kb, LONG_TEXT, "plain.txt")

        assert len(chunks) >= 2
        assert LONG_TEXT[:40] in chunks[0]
