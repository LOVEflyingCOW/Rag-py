"""以编程方式执行 Alembic 迁移 (应用启动、compose 的 migrate 服务、CLI 共用)

用法:
    python -m app.migrate              # 等价于 alembic upgrade head
    python -m app.migrate --status     # 只检查当前版本，不迁移
"""

from __future__ import annotations

import re
import sys

from pathlib import Path
from typing import Any, Dict, Optional

from sqlalchemy import create_engine, text

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.core.config import settings
from app.core.logging import logger


BACKEND_DIR = Path(__file__).resolve().parent.parent


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    # ini 里的 script_location 是相对工作目录的; 这里固定成绝对路径, 在任何目录下调用都能找到
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    # % 在 Config 里是转义字符, 连接串里如果带百分号会被吃掉
    cfg.set_main_option("sqlalchemy.url", settings.database_url_sync.replace("%", "%%"))
    return cfg


def head_revision() -> str:
    return ScriptDirectory.from_config(_alembic_config()).get_current_head() or ""


def run_migrations() -> None:
    """升级到最新版本"""
    logger.info("Running database migrations (alembic upgrade head) ...")
    command.upgrade(_alembic_config(), "head")
    logger.info("Database migrations applied")


def embedding_column_dimension(conn) -> Optional[int]:
    """PostgreSQL: chunks.embedding 列声明的向量维度。列不存在 / 不限维度 / 不是 PostgreSQL 时返回 None。

    不从 atttypmod 自己换算: 不同版本的 pgvector 对 typmod 的编码不一样 (有的存维度, 有的存维度 + 4),
    让数据库用 format_type 报出来再解析最稳。
    """
    if conn.dialect.name != "postgresql":
        return None
    declared = conn.execute(
        text(
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = to_regclass('chunks') AND attname = 'embedding'"
        )
    ).scalar()
    match = re.fullmatch(r"vector\((\d+)\)", declared or "")
    return int(match.group(1)) if match else None


def schema_status() -> Dict[str, Any]:
    """检查数据库是否已迁移到最新版本、向量列维度是否和配置一致 (不修改任何东西)

    维度不一致时服务照常起得来, 但每一篇文档都会入库失败 (数据库拒绝错误维度的向量);
    放在就绪检查里, 没对齐的实例就接不到流量, 报错里直接写明该跑什么命令。

    Returns:
        {ready, current, head, detail}
    """
    head = head_revision()
    try:
        engine = create_engine(settings.database_url_sync, pool_pre_ping=True)
        try:
            with engine.connect() as conn:
                current = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
                dimension = embedding_column_dimension(conn) if current == [head] else None
        finally:
            engine.dispose()
    except Exception as e:
        return {
            "ready": False,
            "current": None,
            "head": head,
            "detail": "读不到 alembic_version 表 (%s: %s)，数据库还没有初始化" % (type(e).__name__, str(e)[:200]),
        }
    if not current:
        return {"ready": False, "current": None, "head": head, "detail": "alembic_version 表是空的"}
    if len(current) > 1:
        return {"ready": False, "current": current, "head": head, "detail": "存在多个 head: %s" % current}
    if current[0] != head:
        return {
            "ready": False,
            "current": current[0],
            "head": head,
            "detail": "数据库版本 %s 落后于代码要求的 %s" % (current[0], head),
        }
    if dimension is not None and dimension != settings.EMBEDDING_DEFAULT_DIM:
        return {
            "ready": False,
            "current": current[0],
            "head": head,
            "detail": "向量列 chunks.embedding 是 %d 维, 但配置的 EMBEDDING_DEFAULT_DIM=%d。先执行 "
            "`python -m app.cli reindex --dim %d` (改列并重建全部向量), 再启动服务"
            % (dimension, settings.EMBEDDING_DEFAULT_DIM, settings.EMBEDDING_DEFAULT_DIM),
        }
    return {"ready": True, "current": current[0], "head": head, "detail": "up to date"}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--status" in args:
        status = schema_status()
        print(("OK" if status["ready"] else "NOT READY") + ": " + status["detail"])
        return 0 if status["ready"] else 1
    run_migrations()
    status = schema_status()
    print(("OK" if status["ready"] else "NOT READY") + ": " + status["detail"])
    return 0 if status["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
