"""检索服务 —— 向量 + 关键词混合检索 (全项目唯一的检索入口)

问答 / Agent / 集成渠道 / 文档搜索都调用这里的 search(), 所以同一个问题从哪个入口进来,
拿到的都是同一组命中、同一套分数。

流程:
    1. 权限: kb_readable (归属 / 公开 / 租户隔离)
    2. 向量检索: chunks.embedding (PostgreSQL 用 pgvector, SQLite 在内存里算)        -> 候选 A
    3. 关键词检索: BM25 (英文按词, 中文按双字; 按知识库建索引并缓存)                 -> 候选 B
    4. 回表核对: 只保留数据库里确实还存在、且属于该知识库的 chunk, 并算出每个候选的关键词覆盖率
    5. 融合: RRF (Reciprocal Rank Fusion) —— 只看每一路里的名次, 不看原始分值。
       两路的分数量纲完全不同 (余弦相似度 vs BM25 得分), 以前把它们加权相加再和一个
       「最小分数」比较, 阈值实际上起不到作用; 按名次融合就没有这个问题。
       关键词这一路只收「字面上确实像」的候选 (关键词覆盖率 >= RAG_KEYWORD_MIN_COVERAGE):
       不设这道门槛的话, 一个泛词的命中就能拿到关键词这一路的第一名, 压过语义上明显更相关的结果。
    6. 相关性下限: 查询与片段的余弦相似度 >= min_score (不达标的不作为回答依据)。
       例外: 关键词覆盖率 >= RAG_KEYWORD_MIN_COVERAGE —— 编号、专有名词这类查询靠这一条找回来,
       不至于因为向量相似度低被丢掉。
    7. 可选: Cross-Encoder 重排 (RAG_RERANK_ENABLED)

分数含义 (RetrievedHit):
    vector_score   余弦相似度, 截断到 [0, 1]
    bm25_score     BM25 得分在本轮候选里归一化到 [0, 1]
    keyword_score  查询内容在片段里的覆盖率 [0, 1] (见 lexical_coverage)
    final_score    混合检索: RRF 融合分归一化到 (0, 1] (每一路都排第一才是 1.0);
                   纯向量检索: 等于 vector_score; 开启重排: 重排模型的得分
"""

from __future__ import annotations

import asyncio
import math
import time

from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.lexical import lexical_coverage, tokenize
from app.core.logging import logger
from app.models.entities.document import Document
from app.models.entities.document import DocumentChunk as Chunk
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors.embedding.embedding_service import EmbeddingService, get_embedding_service
from app.services.access import kb_readable, requires_kb_owner_or_admin
from app.services.vector_index import VectorIndex


RRF_K = 60  # RRF 的平滑常数 (原论文取 60)


# ============================================================
#  分词 + BM25
# ============================================================


class BM25Index:
    """Okapi BM25 (纯 Python)。全部 add() 完之后调用 finalize() 计算逆文档频率。"""

    K1 = 1.5
    B = 0.75

    def __init__(self) -> None:
        self.ids: List[int] = []
        self.term_freqs: List[Dict[str, int]] = []
        self.doc_lens: List[int] = []
        self.avg_len: float = 0.0
        self.idf: Dict[str, float] = {}

    def add(self, chunk_id: int, tokens: List[str]) -> None:
        self.ids.append(int(chunk_id))
        self.term_freqs.append(Counter(tokens))
        self.doc_lens.append(len(tokens))

    def finalize(self) -> None:
        n_docs = len(self.ids)
        self.avg_len = (sum(self.doc_lens) / n_docs) if n_docs else 0.0
        doc_freq: Counter = Counter()
        for term_freq in self.term_freqs:
            doc_freq.update(term_freq.keys())
        self.idf = {term: math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0) for term, df in doc_freq.items()}

    @property
    def n_docs(self) -> int:
        return len(self.ids)

    def score(self, query_tokens: List[str]) -> Dict[int, float]:
        """每个文档的 BM25 得分 (只包含至少命中一个查询词的文档)"""
        result: Dict[int, float] = {}
        if not query_tokens or not self.ids:
            return result
        query_terms = list(dict.fromkeys(query_tokens))
        for position, term_freq in enumerate(self.term_freqs):
            score = 0.0
            length_norm = 1.0 - self.B + self.B * (self.doc_lens[position] / self.avg_len if self.avg_len else 0.0)
            for term in query_terms:
                count = term_freq.get(term)
                if not count:
                    continue
                score += self.idf.get(term, 0.0) * (count * (self.K1 + 1.0)) / (count + self.K1 * length_norm)
            if score > 0.0:
                result[self.ids[position]] = score
        return result


# 关键词索引缓存: kb_id -> (校验戳, BM25Index)。校验戳 = 该知识库 chunk 的 (条数, 最小 id, 最大 id)
_keyword_cache: Dict[int, Tuple[Tuple[int, int, int], BM25Index]] = {}
_keyword_cache_max = 32


def clear_keyword_cache() -> None:
    _keyword_cache.clear()


def _text_overlap(a: str, b: str) -> float:
    """两条文本的字符 Jaccard 相似度"""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    union = len(sa | sb)
    return len(sa & sb) / union if union else 0.0


def rrf_fuse(ranked_lists: Sequence[Sequence[int]]) -> Tuple[List[int], Dict[int, float]]:
    """多路候选按名次融合 (Reciprocal Rank Fusion)

    Args:
        ranked_lists: 每一路的候选 chunk_id, 按该一路的名次排好; 空列表算这一路没有参与

    Returns:
        (融合后的 chunk_id 顺序, 融合分)。分值 = 各路 1 / (RRF_K + 名次) 之和, 再按「每一路都排第一」归一化到 (0, 1];
        同分时 chunk_id 小的在前, 结果稳定。
    """
    fused: Dict[int, float] = {}
    for ranked in ranked_lists:
        for rank, chunk_id in enumerate(ranked, start=1):
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    lists_used = sum(1 for ranked in ranked_lists if ranked)
    if not lists_used:
        return [], {}
    ordered = sorted(fused, key=lambda chunk_id: (-fused[chunk_id], chunk_id))
    norm = lists_used / (RRF_K + 1.0)
    return ordered, {chunk_id: fused[chunk_id] / norm for chunk_id in ordered}


@dataclass
class RetrievedHit:
    """检索命中结果"""

    chunk_id: int
    document_id: int
    knowledge_base_id: int
    content: str
    document_filename: str
    vector_score: float
    bm25_score: float
    keyword_score: float
    final_score: float
    rank: int
    search_type: str = "hybrid"  # vector / hybrid / hybrid_reranked
    rerank_score: Optional[float] = None


class RetrievalService:
    """混合检索服务"""

    def __init__(self, db: AsyncSession, embedding: Optional[EmbeddingService] = None):
        self.db = db
        self.embedding = embedding or get_embedding_service()

    # ---------- 权限 ----------
    async def _can_access_kb(self, kb_id: int, user_id: Optional[int]) -> Optional[KnowledgeBase]:
        return await kb_readable(self.db, kb_id, user_id)

    # ---------- 阈值 ----------
    def _threshold(self, min_score: Optional[float]) -> float:
        """min_score 为 None 时用配置里当前 embedding 的下限 (内置标定值, 或 RAG_MIN_SCORE_OVERRIDES / RAG_MIN_SCORE)"""
        if min_score is None:
            return settings.min_score_for(self.embedding.provider_name, self.embedding.signature)
        return float(min_score)

    # ---------- 核心: 搜索 ----------
    async def search(
        self,
        kb_id: int,
        query_text: str,
        user_id: Optional[int] = None,
        top_k: int = 5,
        min_score: Optional[float] = None,
        enable_rerank: bool = True,
        enable_merge: bool = False,
        access_checked: bool = False,
    ) -> List[RetrievedHit]:
        """在知识库里检索与 query_text 最相关的片段

        Args:
            kb_id: 知识库 ID
            query_text: 查询文本
            user_id: 发起检索的用户 (权限检查); None 表示匿名
            top_k: 最多返回多少条
            min_score: 相关性下限 (余弦相似度)。None 表示用配置的默认值; 传 0 表示不过滤
            enable_rerank: True = 向量 + 关键词混合; False = 只用向量
            enable_merge: 合并内容高度重叠的片段
            access_checked: 调用方已经用别的方式证明了有权访问这个知识库 (例如带着有效的 webhook 令牌),
                不再按 user_id 做归属 / 公开判断。普通请求不要传 True。
        """
        query = (query_text or "").strip()
        if not query:
            return []
        if not access_checked:
            kb = await self._can_access_kb(kb_id, user_id)
            if kb is None:
                return []

        top_k = max(1, int(top_k))
        threshold = self._threshold(min_score)
        started = time.perf_counter()

        index = VectorIndex(self.db, self.embedding)
        # 老数据 / 换过模型: 先把没有向量的 chunk 补上 (换过 embedding 的话, 旧向量在这一步被清掉重算)
        await index.ensure_indexed(kb_id)

        # 问题走 encode_query: BGE 这类模型规定问题前面要加一句检索指令, 文档那一路不加
        query_vector = await self.embedding.encode_query_async(query)
        if not query_vector:
            return []

        candidate_k = max(top_k * max(1, settings.RAG_CANDIDATE_MULTIPLIER), top_k + 10)
        min_coverage = float(settings.RAG_KEYWORD_MIN_COVERAGE)

        # 1) 向量候选
        vector_hits = await index.search(kb_id, query_vector, candidate_k)
        cosine_by_id: Dict[int, float] = {hit.chunk_id: hit.score for hit in vector_hits}

        # 2) 关键词候选 (BM25)。哪些候选有资格参与融合要等第 3) 步回表拿到正文才能判断 (看关键词覆盖率)
        keyword_hits: List[Tuple[int, float]] = []
        if enable_rerank:
            keyword_hits = await self._keyword_search(kb_id, query, candidate_k)

        # 3) 回表核对 (只认数据库里还在、且属于这个知识库的 chunk)
        candidate_ids = list(
            dict.fromkeys([hit.chunk_id for hit in vector_hits] + [chunk_id for chunk_id, _ in keyword_hits])
        )
        rows = await self._hydrate(kb_id, candidate_ids)
        keyword_ids = [chunk_id for chunk_id, _score in keyword_hits if chunk_id in rows]
        # 关键词带出来、但不在向量候选里的 chunk: 补算余弦相似度, 用来过阈值
        cosine_by_id.update(
            await index.cosines([chunk_id for chunk_id in keyword_ids if chunk_id not in cosine_by_id], query_vector)
        )
        # 关键词覆盖率对所有候选都算 (不只是 BM25 带出来的): 相关性下限的例外对任何候选都成立
        coverage_by_id = {chunk_id: lexical_coverage(query, rows[chunk_id][1]) for chunk_id in rows}
        bm25_by_id: Dict[int, float] = {}
        if keyword_hits:
            top_bm25 = keyword_hits[0][1] or 1.0
            bm25_by_id = {chunk_id: score / top_bm25 for chunk_id, score in keyword_hits if chunk_id in rows}

        # 4) RRF 融合 (只看每一路里的名次)。关键词这一路只收「字面上确实像」的候选 ——
        #    查询内容有 RAG_KEYWORD_MIN_COVERAGE 以上出现在片段里。不设这道门槛的话, 一个泛词的命中
        #    (查询里的「公司」碰上食堂文档) 就能拿到关键词这一路的第一名, 在融合里压过语义上明显更相关的结果。
        ordered, fused_scores = rrf_fuse(
            [
                [hit.chunk_id for hit in vector_hits if hit.chunk_id in rows],
                [chunk_id for chunk_id in keyword_ids if coverage_by_id[chunk_id] >= min_coverage],
            ]
        )
        if not ordered:
            return []

        shortlist = ordered[: max(top_k * 3, top_k + 10)]

        hits: List[RetrievedHit] = []
        for chunk_id in shortlist:
            cosine = cosine_by_id.get(chunk_id)
            document_id, content, filename = rows[chunk_id]
            keyword_score = coverage_by_id.get(chunk_id, 0.0)
            # 关键词覆盖率够高的片段视为和查询有关, 不受向量下限约束 (见文件头的 6))
            keyword_match = keyword_score >= min_coverage
            if cosine is None or (cosine < threshold and not keyword_match):
                continue
            vector_score = max(0.0, min(1.0, cosine))
            hits.append(
                RetrievedHit(
                    chunk_id=chunk_id,
                    document_id=document_id,
                    knowledge_base_id=kb_id,
                    content=content,
                    document_filename=filename,
                    vector_score=vector_score,
                    bm25_score=bm25_by_id.get(chunk_id, 0.0),
                    keyword_score=keyword_score,
                    final_score=(fused_scores[chunk_id] if enable_rerank else vector_score),
                    rank=0,
                    search_type="hybrid" if enable_rerank else "vector",
                )
            )

        hits.sort(key=lambda hit: (-hit.final_score, hit.chunk_id))
        hits = hits[:top_k]

        # 5) 可选: Cross-Encoder 重排
        hits = await self._maybe_rerank(query, hits)

        # 6) 可选: 合并重叠片段
        if enable_merge and len(hits) > 1:
            hits = self._merge_hits(hits)

        for rank, hit in enumerate(hits, start=1):
            hit.rank = rank

        logger.debug(
            "retrieval kb=%d query=%r: %d vector / %d keyword candidates -> %d hits in %.1f ms",
            kb_id,
            query[:60],
            len(vector_hits),
            len(bm25_by_id),
            len(hits),
            (time.perf_counter() - started) * 1000,
        )
        return hits

    # ---------- 关键词检索 ----------
    async def _keyword_search(self, kb_id: int, query: str, top_n: int) -> List[Tuple[int, float]]:
        """BM25 检索, 返回 [(chunk_id, 得分)] 按得分降序"""
        index = await self._keyword_index(kb_id)
        if index is None or index.n_docs == 0:
            return []
        scores = await asyncio.to_thread(index.score, tokenize(query))
        return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:top_n]

    async def _keyword_index(self, kb_id: int) -> Optional[BM25Index]:
        """取知识库的 BM25 索引; chunk 有增删时重建"""
        stamp = (
            await self.db.execute(
                select(
                    func.count(Chunk.id),
                    func.coalesce(func.min(Chunk.id), 0),
                    func.coalesce(func.max(Chunk.id), 0),
                ).where(Chunk.knowledge_base_id == kb_id)
            )
        ).one()
        stamp_tuple = (int(stamp[0] or 0), int(stamp[1] or 0), int(stamp[2] or 0))
        cached = _keyword_cache.get(kb_id)
        if cached is not None and cached[0] == stamp_tuple:
            return cached[1]

        rows = (
            await self.db.execute(
                select(Chunk.id, Chunk.content).where(Chunk.knowledge_base_id == kb_id).order_by(Chunk.id)
            )
        ).all()

        def build() -> BM25Index:
            keyword_index = BM25Index()
            for chunk_id, content in rows:
                keyword_index.add(int(chunk_id), tokenize(content or ""))
            keyword_index.finalize()
            return keyword_index

        keyword_index = await asyncio.to_thread(build)
        if len(_keyword_cache) >= _keyword_cache_max:
            _keyword_cache.pop(next(iter(_keyword_cache)))
        _keyword_cache[kb_id] = (stamp_tuple, keyword_index)
        return keyword_index

    # ---------- 回表 ----------
    async def _hydrate(self, kb_id: int, chunk_ids: List[int]) -> Dict[int, Tuple[int, str, str]]:
        """一次性取回 chunk 的正文、所属文档和文件名; 数据库里已经不存在的 chunk 不会出现在结果里"""
        if not chunk_ids:
            return {}
        rows = (
            await self.db.execute(
                select(Chunk.id, Chunk.document_id, Chunk.content, Document.filename)
                .join(Document, Document.id == Chunk.document_id)
                .where(Chunk.id.in_(chunk_ids), Chunk.knowledge_base_id == kb_id)
            )
        ).all()
        return {int(row.id): (int(row.document_id), row.content or "", row.filename or "") for row in rows}

    # ---------- 重排 ----------
    async def _maybe_rerank(self, query: str, hits: List[RetrievedHit]) -> List[RetrievedHit]:
        """配置了重排模型时按 Cross-Encoder 得分重新排序; 模型不可用或出错时保持融合顺序"""
        if not hits or not settings.RAG_RERANK_ENABLED:
            return hits
        try:
            from app.processors.retrieval.reranker import RerankerFactory

            reranker = RerankerFactory.create(model_name=settings.RAG_RERANK_MODEL)
            if getattr(reranker, "using_fallback", False):
                return hits
            reranked = await reranker.rerank(query, [{"content": hit.content} for hit in hits], top_k=len(hits))
        except Exception as e:
            logger.warning("rerank failed, keeping fused order: %s", e)
            return hits

        by_content: Dict[str, List[RetrievedHit]] = {}
        for hit in hits:
            by_content.setdefault(hit.content, []).append(hit)
        result: List[RetrievedHit] = []
        for item in reranked:
            candidates = by_content.get(item.get("content", ""))
            if not candidates:
                continue
            hit = candidates.pop(0)
            hit.rerank_score = float(item.get("rerank_score") or 0.0)
            hit.final_score = hit.rerank_score
            hit.search_type = "hybrid_reranked"
            result.append(hit)
        return result

    # ---------- 合并重叠片段 ----------
    @staticmethod
    def _merge_hits(hits: List[RetrievedHit], threshold: float = 0.7) -> List[RetrievedHit]:
        """内容高度重合的片段只留一条 (保留更长的正文和更高的分数)"""
        kept: List[RetrievedHit] = []
        for hit in hits:
            merged = False
            for kept_hit in kept:
                if _text_overlap(hit.content, kept_hit.content) >= threshold:
                    if len(hit.content) > len(kept_hit.content):
                        kept_hit.content = hit.content
                    kept_hit.vector_score = max(kept_hit.vector_score, hit.vector_score)
                    kept_hit.bm25_score = max(kept_hit.bm25_score, hit.bm25_score)
                    kept_hit.keyword_score = max(kept_hit.keyword_score, hit.keyword_score)
                    kept_hit.final_score = max(kept_hit.final_score, hit.final_score)
                    merged = True
                    break
            if not merged:
                kept.append(hit)
        kept.sort(key=lambda hit: (-hit.final_score, hit.chunk_id))
        return kept

    # ---------- 管理接口 ----------
    async def get_kb_stats(self, kb_id: int, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        kb = await self._can_access_kb(kb_id, user_id)
        if kb is None:
            return None
        total_chunks = (
            await self.db.execute(select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb_id))
        ).scalar()
        total_docs = (
            await self.db.execute(select(func.count(Document.id)).where(Document.knowledge_base_id == kb_id))
        ).scalar()
        index_status = await VectorIndex(self.db, self.embedding).status(kb_id)
        return {
            "kb_id": kb_id,
            "kb_name": kb.name,
            "is_public": bool(kb.is_public),
            "total_documents": int(total_docs or 0),
            "total_chunks": int(total_chunks or 0),
            "vector_store": index_status,
            "search_mode": "hybrid (vector + BM25, RRF fusion)",
            "embedding_dim": self.embedding.dim,
        }

    async def rebuild_index(self, kb_id: int, user_id: int, is_admin: bool = False) -> bool:
        """清空并按当前 embedding 模型重建一个知识库的向量"""
        kb = await requires_kb_owner_or_admin(self.db, kb_id, user_id=user_id, is_admin=is_admin)
        if kb is None:
            return False
        index = VectorIndex(self.db, self.embedding)
        await index.reset(kb_id)
        await index.ensure_indexed(kb_id)
        _keyword_cache.pop(kb_id, None)
        return True

    async def reset_index(self, kb_id: int, user_id: int, is_admin: bool = False) -> bool:
        """只清空向量 (下次检索时自动补算)"""
        kb = await requires_kb_owner_or_admin(self.db, kb_id, user_id=user_id, is_admin=is_admin)
        if kb is None:
            return False
        await VectorIndex(self.db, self.embedding).reset(kb_id)
        _keyword_cache.pop(kb_id, None)
        return True


# tokenize / lexical_coverage 定义在 app/core/lexical.py, 这里重新导出: 调用方和测试都从检索服务取
__all__ = [
    "RetrievedHit",
    "RetrievalService",
    "BM25Index",
    "rrf_fuse",
    "tokenize",
    "lexical_coverage",
    "clear_keyword_cache",
]
