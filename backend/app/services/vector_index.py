"""向量索引: chunks.embedding 是向量检索的唯一事实来源

写入文档时向量写进 chunks.embedding; 删掉 chunk 行, 向量自然跟着没了。
不存在独立于数据库的索引文件, 所以不会有「文件和数据库对不上」的问题。

两种数据库的检索方式:
  PostgreSQL  交给 pgvector: ORDER BY embedding <=> :query (HNSW 索引), 天然支持多进程
  SQLite      把一个知识库的向量读进内存做精确搜索。进程内按知识库缓存, 每次检索前用
              一条很轻的查询 (条数 + 最大 id) 校验缓存是否还有效, 有增删就重新加载。

向量还没有写入的 chunk (老版本导入的数据) 在第一次检索时补算。

换了 embedding 模型之后: 旧模型算的向量和新模型算的不可比, 混在一起检索结果就是噪声。
所以每个知识库都记着自己的向量是哪个 embedding 算的 (knowledge_bases.embedding_model 里存「指纹」),
和当前的不一致时把旧向量清空, 随后按当前模型重新补算 —— 见 VectorIndex.align_embedding()。
"""

from __future__ import annotations

import asyncio
import json
import math
import threading

from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import InternalError
from app.core.logging import logger
from app.models.database import _is_sqlite
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors.embedding.embedding_service import (
    HASH_PROVIDER_NAME,
    EmbeddingService,
    get_embedding_service,
    is_legacy_embedding_label,
)


class VectorDimensionMismatch(InternalError):
    """embedding 模型返回的维度和数据库列的维度对不上 (换了模型之后需要重建索引)"""


@dataclass
class VectorHit:
    """一次向量检索的命中"""

    chunk_id: int
    document_id: int
    score: float  # 余弦相似度, 范围 [-1, 1]


@dataclass
class _KbVectors:
    ids: np.ndarray  # int64 [n]
    doc_ids: np.ndarray  # int64 [n]
    matrix: np.ndarray  # float32 [n, dim], 每行已归一化
    stamp: Tuple[int, int]  # (向量条数, 最大 chunk id)


# 每次最多给这么多条缺向量的 chunk 补算
_BACKFILL_BATCH = 512

# 进程内缓存: kb_id -> 向量矩阵 (只有 SQLite 模式用)
_cache: OrderedDict[int, _KbVectors] = OrderedDict()
_cache_lock = threading.Lock()


def clear_cache() -> None:
    """清空本进程的向量缓存 (SQLite 模式)"""
    with _cache_lock:
        _cache.clear()


def invalidate_kb(kb_id: int) -> None:
    """某个知识库的向量被原地改写时调用 (缓存校验只看条数和最大 id, 发现不了原地改写)"""
    with _cache_lock:
        _cache.pop(kb_id, None)


def _to_unit_row(vector) -> Optional[np.ndarray]:
    """把一条向量 (list / ndarray / 文本形式的 JSON) 转成长度为 1 的 float32 行"""
    if vector is None:
        return None
    if isinstance(vector, str):
        try:
            vector = json.loads(vector)
        except ValueError:
            return None
    try:
        row = np.asarray(vector, dtype="float32")
    except (TypeError, ValueError):
        return None
    if row.ndim != 1 or row.size == 0 or not np.all(np.isfinite(row)):
        return None
    norm = float(np.linalg.norm(row))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return row / norm


class VectorIndex:
    """读写某个知识库的向量 (通过 chunks 表)"""

    def __init__(self, db: AsyncSession, embedding: Optional[EmbeddingService] = None):
        self.db = db
        self.embedding = embedding or get_embedding_service()

    # ============================================================
    #  读取
    # ============================================================
    async def search(self, kb_id: int, query_vector: Sequence[float], top_k: int) -> List[VectorHit]:
        """最相似的 top_k 个 chunk"""
        top_k = max(1, int(top_k))
        if _is_sqlite:
            return await self._search_sqlite(kb_id, query_vector, top_k)
        return await self._search_postgres(kb_id, query_vector, top_k)

    async def _search_postgres(self, kb_id: int, query_vector: Sequence[float], top_k: int) -> List[VectorHit]:
        distance = Chunk.embedding.cosine_distance(list(query_vector))
        stmt = (
            select(Chunk.id, Chunk.document_id, (1.0 - distance).label("score"))
            .where(Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_not(None))
            .order_by(distance)
            .limit(top_k)
        )
        rows = (await self.db.execute(stmt)).all()
        return [VectorHit(chunk_id=int(r.id), document_id=int(r.document_id), score=float(r.score)) for r in rows]

    async def _search_sqlite(self, kb_id: int, query_vector: Sequence[float], top_k: int) -> List[VectorHit]:
        data = await self._load_kb(kb_id)
        if data is None or data.ids.size == 0:
            return []
        query = _to_unit_row(query_vector)
        if query is None or query.shape[0] != data.matrix.shape[1]:
            return []
        scores = await asyncio.to_thread(self._dot, data.matrix, query)
        k = min(top_k, scores.shape[0])
        if k <= 0:
            return []
        top = np.argpartition(-scores, k - 1)[:k]
        top = top[np.argsort(-scores[top], kind="stable")]
        return [VectorHit(int(data.ids[i]), int(data.doc_ids[i]), float(scores[i])) for i in top]

    @staticmethod
    def _dot(matrix: np.ndarray, query: np.ndarray) -> np.ndarray:
        return matrix @ query

    async def _load_kb(self, kb_id: int) -> Optional[_KbVectors]:
        stamp = await self._stamp(kb_id)
        with _cache_lock:
            cached = _cache.get(kb_id)
            if cached is not None and cached.stamp == stamp:
                _cache.move_to_end(kb_id)
                return cached

        rows = (
            await self.db.execute(
                select(Chunk.id, Chunk.document_id, Chunk.embedding)
                .where(Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_not(None))
                .order_by(Chunk.id)
            )
        ).all()
        data = await asyncio.to_thread(self._build, kb_id, rows, stamp)
        with _cache_lock:
            _cache[kb_id] = data
            _cache.move_to_end(kb_id)
            while len(_cache) > max(1, settings.INDEX_CACHE_MAX_KBS):
                _cache.popitem(last=False)
        return data

    @staticmethod
    def _build(kb_id: int, rows, stamp) -> _KbVectors:
        ids: List[int] = []
        doc_ids: List[int] = []
        unit_rows: List[np.ndarray] = []
        for row in rows:
            unit = _to_unit_row(row.embedding)
            if unit is None:
                continue
            if unit_rows and unit.shape[0] != unit_rows[0].shape[0]:
                logger.warning(
                    "kb %d: chunk %d 的向量维度是 %d, 和同一知识库其它向量 (%d 维) 不一致, 已跳过",
                    kb_id,
                    row.id,
                    unit.shape[0],
                    unit_rows[0].shape[0],
                )
                continue
            ids.append(int(row.id))
            doc_ids.append(int(row.document_id))
            unit_rows.append(unit)
        if not unit_rows:
            return _KbVectors(
                np.zeros(0, dtype="int64"), np.zeros(0, dtype="int64"), np.zeros((0, 0), dtype="float32"), stamp
            )
        return _KbVectors(
            np.asarray(ids, dtype="int64"),
            np.asarray(doc_ids, dtype="int64"),
            np.vstack(unit_rows).astype("float32"),
            stamp,
        )

    async def _stamp(self, kb_id: int) -> Tuple[int, int]:
        row = (
            await self.db.execute(
                select(func.count(Chunk.id), func.coalesce(func.max(Chunk.id), 0)).where(
                    Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_not(None)
                )
            )
        ).one()
        return int(row[0] or 0), int(row[1] or 0)

    async def cosines(self, chunk_ids: Sequence[int], query_vector: Sequence[float]) -> Dict[int, float]:
        """给定 chunk 的余弦相似度 (关键词检索带出来、不在向量候选里的 chunk 需要它来过阈值)"""
        if not chunk_ids:
            return {}
        if _is_sqlite:
            result: Dict[int, float] = {}
            by_kb: Dict[int, List[int]] = {}
            rows = (
                await self.db.execute(select(Chunk.id, Chunk.knowledge_base_id).where(Chunk.id.in_(list(chunk_ids))))
            ).all()
            for r in rows:
                by_kb.setdefault(int(r.knowledge_base_id), []).append(int(r.id))
            for kb_id, ids in by_kb.items():
                data = await self._load_kb(kb_id)
                if data is None or data.ids.size == 0:
                    continue
                query = _to_unit_row(query_vector)
                if query is None or query.shape[0] != data.matrix.shape[1]:
                    continue
                position = {int(cid): i for i, cid in enumerate(data.ids)}
                for cid in ids:
                    i = position.get(cid)
                    if i is not None:
                        result[cid] = float(data.matrix[i] @ query)
            return result

        rows = (
            await self.db.execute(
                select(Chunk.id, Chunk.embedding).where(Chunk.id.in_(list(chunk_ids)), Chunk.embedding.is_not(None))
            )
        ).all()
        query = _to_unit_row(query_vector)
        result = {}
        if query is None:
            return result
        for r in rows:
            unit = _to_unit_row(r.embedding)
            if unit is not None and unit.shape[0] == query.shape[0]:
                result[int(r.id)] = float(unit @ query)
        return result

    # ============================================================
    #  写入
    # ============================================================
    # ============================================================
    #  写入
    # ============================================================
    async def ensure_indexed(self, kb_id: int) -> int:
        """给还没有向量的 chunk 补算向量。返回这次补了多少条。"""
        await self.align_embedding(kb_id)
        total = 0
        while True:
            rows = (
                await self.db.execute(
                    select(Chunk.id, Chunk.content)
                    .where(Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_(None))
                    .order_by(Chunk.id)
                    .limit(_BACKFILL_BATCH)
                )
            ).all()
            if not rows:
                break
            vectors = await self.embedding.encode_async([r.content for r in rows])
            self._check_dimension(vectors)
            for (chunk_id, _), vector in zip(rows, vectors):
                await self.db.execute(update(Chunk).where(Chunk.id == chunk_id).values(embedding=list(vector)))
            await self.db.commit()
            total += len(rows)
        if total:
            logger.info("backfilled embeddings for %d chunks in kb %d", total, kb_id)
            invalidate_kb(kb_id)
        return total

    @staticmethod
    def _check_dimension(vectors: List[List[float]]) -> None:
        if not vectors:
            return
        dim = len(vectors[0])
        if any(len(v) != dim for v in vectors):
            raise InternalError("embedding 模型返回的向量维度不一致")
        expected = _expected_dimension()
        if expected and dim != expected:
            raise VectorDimensionMismatch(
                "embedding 模型返回 %d 维向量, 但数据库的向量列是 %d 维 (EMBEDDING_DEFAULT_DIM=%d)。"
                "换了模型请把 EMBEDDING_DEFAULT_DIM 设成 %d, 再执行 `python -m app.cli reindex --dim %d` 重建索引"
                % (dim, expected, expected, dim, dim)
            )

    async def align_embedding(self, kb_id: int) -> bool:
        """让这个知识库的向量和当前 embedding 是同一套; 不是就把旧向量清空 (随后由 ensure_indexed 重新补算)。

        返回这次是否清过旧向量。清空是安全的: 向量是从 chunk 正文算出来的派生数据, 丢了可以重算;
        而留着旧模型的向量, 它们和新向量根本不可比, 检索出来的是噪声, 还会被当成「相关片段」交给 LLM。
        """
        # populate_existing: 每次都从数据库读最新的指纹。会话里已经加载过这个知识库时 (长会话 / 测试里多个请求共用一个会话),
        # 不加的话 get() 直接返回内存里的旧对象, 指纹看着永远是旧值, 每次检索都会去写一遍
        kb = await self.db.get(KnowledgeBase, kb_id, populate_existing=True)
        if kb is None:
            return False
        current = self.embedding.signature
        recorded = (kb.embedding_model or "").strip()
        vector_count, _ = await self._stamp(kb_id)
        legacy = is_legacy_embedding_label(recorded)
        stored_dim = await self._stored_vector_dim(kb_id) if (legacy and vector_count) else None
        stale, dimension_changed = embedding_stale(
            recorded, vector_count, stored_dim, current, self.embedding.provider_name, self.embedding.dim
        )
        if stale:
            cleared = await self.reset(kb_id)
            logger.warning(
                "kb %d: embedding 换了 (%s -> %s%s), 清掉 %d 条旧向量, 按当前 embedding 重新计算",
                kb_id,
                recorded or "未记录",
                current,
                (", 维度 %s -> %d" % (stored_dim, self.embedding.dim)) if dimension_changed else "",
                cleared,
            )
        if recorded != current and (legacy or stale or vector_count == 0):
            kb.embedding_model = current  # type: ignore[assignment]  # SQLAlchemy 列标注成 Column[str]
            await self.db.commit()
        return stale

    async def _stored_vector_dim(self, kb_id: int) -> Optional[int]:
        """知识库里已有的向量是几维 (取一条看看); 没有向量时是 None"""
        stored = (
            await self.db.execute(
                select(Chunk.embedding).where(Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_not(None)).limit(1)
            )
        ).scalar()
        return len(stored) if stored else None

    async def reset(self, kb_id: int) -> int:
        """清空一个知识库的向量 (下次检索时按当前 embedding 模型重新补算)。返回清掉的条数。"""
        result = await self.db.execute(
            update(Chunk).where(Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_not(None)).values(embedding=None)
        )
        await self.db.commit()
        invalidate_kb(kb_id)
        return int(result.rowcount or 0)

    async def status(self, kb_id: int) -> dict:
        total = (await self.db.execute(select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb_id))).scalar()
        indexed = (
            await self.db.execute(
                select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb_id, Chunk.embedding.is_not(None))
            )
        ).scalar()
        return {
            "backend": "pgvector" if not _is_sqlite else "in-memory (from chunks.embedding)",
            "total_chunks": int(total or 0),
            "indexed_chunks": int(indexed or 0),
            "missing_chunks": int(total or 0) - int(indexed or 0),
            "embedding_provider": self.embedding.provider_name,
            "embedding_dim": self.embedding.dim,
        }


def embedding_stale(
    recorded: str,
    vector_count: int,
    stored_dim: Optional[int],
    current_signature: str,
    current_provider: str,
    current_dim: int,
) -> Tuple[bool, bool]:
    """知识库里已有的向量要不要作废。返回 (是否过期, 是否因为维度变了)。

    知识库上记的指纹 (knowledge_bases.embedding_model) 和当前 embedding 不一样 → 过期。
    旧版本没有记指纹 (占位名字), 那个时候的向量只可能是字面哈希算的: 现在还是字面哈希就只比维度
    (它没有模型名, 维度就是它的全部), 换成了别的 embedding 一律过期。
    """
    if vector_count <= 0:
        return False, False
    if is_legacy_embedding_label(recorded):
        if current_provider != HASH_PROVIDER_NAME:
            return True, False
        return stored_dim is not None and stored_dim != current_dim, True
    return recorded != current_signature, False


def _expected_dimension() -> Optional[int]:
    """数据库向量列的维度: PostgreSQL 上列类型是 vector(n), n 由配置决定; SQLite 上没有限制"""
    if _is_sqlite:
        return None
    return int(settings.EMBEDDING_DEFAULT_DIM or 0) or None


__all__ = ["VectorIndex", "VectorHit", "VectorDimensionMismatch", "clear_cache", "invalidate_kb"]
