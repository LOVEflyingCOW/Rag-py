"""运维命令行

    python -m app.cli reindex [--kb ID] [--dim N]   重建向量索引 (全部或指定知识库)
    python -m app.cli requeue-stuck                 把处理中断的文档重新处理
    python -m app.cli status                        数据库 / 索引 / 后台任务的当前状态
    python -m app.cli eval [--provider P] [--json 文件]
                                     检索质量评估: recall@k / MRR / nDCG / 拒答率 (评估集在 evaluation/)

reindex 什么时候用:
  - 换了 embedding 模型 / 维度
  - 从旧版本升级 (旧版本把向量放在独立的索引文件里, chunks.embedding 是空的)
    —— 其实这种情况不用手动跑, 第一次检索时会自动补算; reindex 只是主动一次性做完

--dim N (仅 PostgreSQL): 向量列的类型是 vector(n), 换了维度的模型要先把列改成新的维度。
运行前请把环境变量 EMBEDDING_DEFAULT_DIM 也设成新维度。
"""

from __future__ import annotations

import argparse
import asyncio
import uuid

from pathlib import Path
from typing import List, Optional

from sqlalchemy import func, select, text

from app.core.config import settings
from app.core.logging import logger
from app.models.database import _is_sqlite, sync_engine


async def _reindex_async(kb_ids: Optional[List[int]]) -> None:
    from app.models.database import AsyncSessionLocal
    from app.models.entities.document import DocumentChunk as Chunk
    from app.services.vector_index import VectorIndex

    async with AsyncSessionLocal() as db:
        index = VectorIndex(db)
        if kb_ids is None:
            rows = (
                await db.execute(
                    select(Chunk.knowledge_base_id, func.count(Chunk.id)).group_by(Chunk.knowledge_base_id)
                )
            ).all()
            targets = [(int(kb), int(count)) for kb, count in rows]
        else:
            targets = []
            for kb_id in kb_ids:
                count = (
                    await db.execute(select(func.count(Chunk.id)).where(Chunk.knowledge_base_id == kb_id))
                ).scalar()
                targets.append((kb_id, int(count or 0)))

        for kb_id, count in targets:
            cleared = await index.reset(kb_id)
            filled = await index.ensure_indexed(kb_id)
            print("kb %-6d chunks=%-6d cleared=%-6d rebuilt=%d" % (kb_id, count, cleared, filled))

    # 命令到这里就结束了: 把连接还掉, 进程干净退出 (asyncpg 的连接绑在当前事件循环上, 留在池里没有意义)
    from app.models.database import async_engine

    await async_engine.dispose()


def _alter_pg_vector_dimension(dim: int) -> None:
    """PostgreSQL: 把 chunks.embedding 改成新的维度 (已有向量全部作废, 随后重建)"""
    if _is_sqlite:
        return
    if dim <= 0:
        raise SystemExit("--dim 必须是正整数")
    if dim == settings.EMBEDDING_DEFAULT_DIM:
        # 列类型和配置一致就不用改
        return
    raise SystemExit(
        "--dim %d 和当前配置 EMBEDDING_DEFAULT_DIM=%d 不一致: 请先把环境变量 EMBEDDING_DEFAULT_DIM 设成 %d 再运行"
        % (dim, settings.EMBEDDING_DEFAULT_DIM, dim)
    )


def _ensure_pg_dimension(dim: Optional[int]) -> None:
    if _is_sqlite:
        return
    wanted = dim or settings.EMBEDDING_DEFAULT_DIM
    from app.migrate import embedding_column_dimension

    with sync_engine.begin() as conn:
        current_dim = embedding_column_dimension(conn)
        if current_dim is None:
            raise SystemExit("数据库里没有 chunks.embedding 列: 先执行 python -m app.migrate 建表")
        if current_dim == wanted:
            return
        print("changing chunks.embedding from vector(%s) to vector(%d)" % (current_dim, wanted))
        conn.execute(text("DROP INDEX IF EXISTS ix_chunks_embedding_hnsw"))
        conn.execute(text("UPDATE chunks SET embedding = NULL"))
        conn.execute(text("ALTER TABLE chunks ALTER COLUMN embedding TYPE vector(%d)" % wanted))
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_chunks_embedding_hnsw "
                "ON chunks USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
            )
        )


def cmd_reindex(args: argparse.Namespace) -> int:
    if args.dim:
        _alter_pg_vector_dimension(args.dim)
    _ensure_pg_dimension(args.dim)
    asyncio.run(_reindex_async([int(k) for k in args.kb] if args.kb else None))
    print("reindex done")
    return 0


def cmd_requeue_stuck(_: argparse.Namespace) -> int:
    """处理中断的文档: 后台任务可用就交给它, 否则当场处理"""
    from app.core.task_dispatch import workers_alive
    from app.models.database import SessionLocal
    from app.services.ingestion import find_stuck_documents, process_document

    requeued = processed = 0
    with SessionLocal() as db:
        stuck_ids = [doc.id for doc in find_stuck_documents(db)]
    if not stuck_ids:
        print("no stuck documents")
        return 0

    use_celery = workers_alive()
    for doc_id in stuck_ids:
        if use_celery:
            from app.core.task_dispatch import dispatch
            from app.tasks.document_tasks import process_document as task

            if dispatch(task, doc_id):
                requeued += 1
                continue
        with SessionLocal() as db:
            result = process_document(db, doc_id)
        processed += 1
        print("document %d -> %s%s" % (doc_id, result.status, (" (%s)" % result.error) if result.error else ""))
    print("stuck=%d requeued=%d processed_now=%d" % (len(stuck_ids), requeued, processed))
    return 0


def _embedding_description() -> str:
    """当前用的是哪个 embedding (和启动时实际选出来的一致, 不加载模型)"""
    provider = settings.embedding_provider_name
    if provider == "remote_api":
        return "%s via remote API (%s)" % (settings.EMBEDDING_MODEL, settings.EMBEDDING_API_URL)
    if provider == "local_model":
        return "%s (local sentence-transformers model)" % settings.EMBEDDING_LOCAL_MODEL
    return "character hash (no semantics; set EMBEDDING_PROVIDER=local_model / remote_api for real embeddings)"


def cmd_status(_: argparse.Namespace) -> int:
    from app.migrate import schema_status
    from app.models.database import SessionLocal
    from app.services.ingestion import find_stuck_documents

    print("app env        :", settings.APP_ENV)
    print("database       :", "sqlite" if _is_sqlite else "postgresql")
    print(
        "embedding      :",
        _embedding_description(),
    )
    print("chunking       :", settings.CHUNKING_STRATEGY)
    print("rate limit     :", "on" if settings.RATE_LIMIT_ENABLED else "off")
    print("llm provider   :", settings.LLM_PROVIDER)
    if not _is_sqlite:
        status = schema_status()
        print("schema         :", "up to date (%s)" % status["current"] if status["ready"] else status["detail"])
    with SessionLocal() as db:
        print("stuck documents:", len(find_stuck_documents(db)))
    return 0


# ============================================================
#  eval — 检索质量评估 (recall@k / MRR / nDCG / 拒答率)
# ============================================================

_EVAL_USERNAME = "__eval__"


async def _run_eval(dataset, top_k: int, min_score: Optional[float], json_path: Optional[str]) -> int:
    """在配置的数据库里建一个临时知识库, 灌入评估集, 跑一遍, 删掉临时数据。"""
    from app.core.security import hash_password
    from app.models.database import AsyncSessionLocal
    from app.models.entities.knowledge_base import KnowledgeBase
    from app.models.entities.user import User
    from app.processors.embedding.embedding_service import get_embedding_service
    from app.services.document_service import DocumentService
    from app.services.evaluation_service import (
        check_thresholds,
        evaluate_retrieval,
        format_report,
        report_to_json,
    )
    from app.services.kb_service import KnowledgeBaseService

    embedding = get_embedding_service()
    async with AsyncSessionLocal() as db:
        # 上一次没跑完 (进程被杀) 留下的临时数据先清掉
        leftover_users = (await db.execute(select(User).where(User.username == _EVAL_USERNAME))).scalars().all()
        for old in leftover_users:
            leftover_kbs = (
                (await db.execute(select(KnowledgeBase).where(KnowledgeBase.user_id == old.id))).scalars().all()
            )
            for old_kb in leftover_kbs:
                await DocumentService(db).delete_all_for_kb(int(old_kb.id), user_id=int(old.id))
                await db.delete(old_kb)
            await db.delete(old)
        await db.commit()

        user = User(
            username=_EVAL_USERNAME,
            password_hash=hash_password(uuid.uuid4().hex),
            is_active=True,
        )
        db.add(user)
        await db.flush()
        kb = KnowledgeBase(name="__eval__", user_id=user.id)
        db.add(kb)
        await db.commit()
        try:
            document_service = DocumentService(db)
            for filename, content in dataset.documents.items():
                document = await document_service.ingest_text(int(kb.id), filename, content)
                if document is None or document.status != "processed":
                    print("评估文档 %s 没有入库成功: %s" % (filename, getattr(document, "error_message", None)))
                    return 2

            summary, outcomes = await evaluate_retrieval(
                db, int(kb.id), dataset, user_id=int(user.id), top_k=top_k, min_score=min_score
            )
        finally:
            await DocumentService(db).delete_all_for_kb(int(kb.id), user_id=int(user.id))
            await KnowledgeBaseService(db).delete(int(kb.id), user_id=int(user.id))
            await db.delete(user)
            await db.commit()

    # 命令到这里就结束了: 连接绑在当前事件循环上 (asyncpg / aiosqlite), 留在池里没有意义, 还掉
    from app.models.database import async_engine

    await async_engine.dispose()

    print(format_report(summary))
    print("相关性下限        : %s" % summary["min_score_applied"])
    misses = [
        (case, ranked, scores)
        for case, ranked, scores in outcomes
        if (case.answerable and (not ranked or ranked[0] != case.expected)) or (not case.answerable and ranked)
    ]
    if misses:
        print("\n没有达到预期的查询 (%d 条):" % len(misses))
        for case, ranked, scores in misses:
            want = case.expected or "无结果"
            got = ", ".join("%s(%.3f)" % (name, score) for name, score in zip(ranked[:3], scores[:3])) or "无结果"
            print("  [%s/%s] %-36s 期望 %-24s 实际 %s" % (case.type, case.language, case.query[:36], want, got))

    thresholds = dataset.thresholds.get(embedding.provider_name)
    problems = check_thresholds(summary, thresholds) if thresholds else []
    if thresholds:
        print("\n回归门禁 (%s): %s" % (embedding.provider_name, "通过" if not problems else "不通过"))
        for problem in problems:
            print("  " + problem)

    if json_path:
        Path(json_path).write_text(report_to_json(summary, outcomes), encoding="utf-8", newline="\n")
        print("完整结果写入 %s" % json_path)
    return 1 if problems else 0


def cmd_eval(args: argparse.Namespace) -> int:
    from app.models.database import init_db_sync
    from app.processors.embedding.embedding_service import reset_embedding_service
    from app.services.evaluation_service import EvalDatasetError, load_dataset
    from app.services.vector_index import VectorDimensionMismatch

    try:
        dataset = load_dataset(Path(args.dataset) if args.dataset else None)
    except EvalDatasetError as e:
        print("评估集有问题:", e)
        return 2
    if args.provider:
        if args.provider not in ("hash", "local_model", "remote_api"):
            print("--provider 只能是 hash / local_model / remote_api")
            return 2
        settings.EMBEDDING_PROVIDER = args.provider
        reset_embedding_service()

    init_db_sync()  # 空库 (还没启动过服务) 也能直接评估
    try:
        return asyncio.run(_run_eval(dataset, args.top_k, None, args.json))
    except VectorDimensionMismatch as e:
        print("向量维度对不上: %s" % e)
        return 2
    except Exception as e:  # 模型加载不了 / 数据库连不上: 说清楚原因, 不要只留一段堆栈
        print("评估没有跑完: %s: %s" % (type(e).__name__, e))
        logger.error("eval failed", exc_info=True)
        return 2


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="RAG-PY 运维命令")
    sub = parser.add_subparsers(dest="command", required=True)

    p_reindex = sub.add_parser("reindex", help="重建向量索引")
    p_reindex.add_argument("--kb", action="append", type=int, help="只重建指定知识库 (可重复); 不传则重建全部")
    p_reindex.add_argument("--dim", type=int, default=None, help="新的向量维度 (PostgreSQL)")
    p_reindex.set_defaults(func=cmd_reindex)

    p_stuck = sub.add_parser("requeue-stuck", help="重新处理中断的文档")
    p_stuck.set_defaults(func=cmd_requeue_stuck)

    p_status = sub.add_parser("status", help="当前状态")
    p_status.set_defaults(func=cmd_status)

    p_eval = sub.add_parser("eval", help="检索质量评估 (recall@k / MRR / nDCG / 拒答率)")
    p_eval.add_argument(
        "--provider", default=None, help="这次评估临时换一个 embedding (hash / local_model / remote_api)"
    )
    p_eval.add_argument("--dataset", default=None, help="评估集 YAML (默认 evaluation/retrieval_eval.yaml)")
    p_eval.add_argument("--top-k", type=int, default=5)
    p_eval.add_argument("--json", default=None, help="把完整结果 (指标 + 每条查询) 写到这个文件")
    p_eval.set_defaults(func=cmd_eval)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
