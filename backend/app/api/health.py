"""健康检查

  GET /health            总览: 数据库 + Redis + 后台任务 (给监控 / 人看的)
  GET /health/liveness   存活探针: 只说明进程还在, 不碰任何依赖
  GET /health/readiness  就绪探针: 数据库能不能用、schema 是否最新、Redis 是否可达; 任一关键项不过 → 503
  GET /health/metrics    Prometheus 指标

探针的两个原则:
  - liveness 不依赖外部组件 (Kubernetes 按固定频率调用它; 它变慢或失败会触发重启)
  - readiness 里每个检查都有超时 (HEALTH_CHECK_TIMEOUT_SECONDS), 依赖挂了时在超时内返回 503, 而不是一直等
    (以前这里同步调用 celery.control.inspect, 会阻塞事件循环)

响应里只说「哪一项不通、什么类型的错误」, 不带异常原文 (可能含主机名、SQL、路径)。
"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text

from app.api.health_tasks import celery_snapshot
from app.core.clock import utcnow
from app.core.config import APP_VERSION, settings
from app.core.logging import logger
from app.core.metrics import get_metrics, is_metrics_enabled
from app.core.redis import health_check as redis_health
from app.models.database import async_engine, get_pool_metrics


router = APIRouter(prefix="/health", tags=["Health"])

# 健康接口里的版本号和 OpenAPI 文档里的是同一个来源
__version__ = APP_VERSION

# schema 状态的缓存 (检查它要开一个同步连接, 不必每个探针都查)
_schema_cache: dict = {"checked_at": 0.0, "result": None}
_SCHEMA_CACHE_TTL = 30.0


@router.get("", response_model_exclude_none=True)
async def health_check():
    """系统健康检查接口 (完整)"""
    db_status, db_detail = await _check_database()
    redis_status, redis_detail = await _check_redis()
    celery = celery_snapshot()

    all_ok = db_status == "ok" and redis_status != "error"
    return {
        "success": True,
        "data": {
            "status": "ok" if all_ok else "degraded",
            "app_name": settings.APP_NAME,
            "version": __version__,
            "env": settings.APP_ENV,
            "database": db_status,
            "redis": redis_status,
            "celery": celery,
            "pool": await get_pool_metrics(),
            "timestamp": utcnow().isoformat(),
        },
    }


@router.get("/ping")
async def ping():
    """简易 Ping 接口"""
    return {"success": True, "data": "pong"}


# ============================================================
#  健康探针分离
# ============================================================


@router.get("/liveness")
async def liveness():
    """存活探针 — 进程是否在运行

    - 200: 进程存活
    不检查依赖, 也不做任何可能阻塞的事。
    """
    return {"status": "alive", "timestamp": utcnow().isoformat()}


async def _check_database() -> tuple[str, str]:
    """数据库能不能执行一条查询。返回 (状态, 说明)"""
    timeout = settings.HEALTH_CHECK_TIMEOUT_SECONDS
    try:
        async with async_engine.connect() as conn:
            await asyncio.wait_for(conn.execute(text("SELECT 1")), timeout=timeout)
        return "ok", ""
    except TimeoutError:
        return "error", f"timeout after {timeout}s"
    except Exception as exc:
        logger.warning("Database health check failed: %s: %s", type(exc).__name__, str(exc)[:200])
        return "error", type(exc).__name__


async def _check_redis() -> tuple[str, str]:
    """Redis 是否可达。没配置 / 不可达不算致命 (有限流和黑名单的内存降级)。返回 (状态, 说明)"""
    timeout = settings.HEALTH_CHECK_TIMEOUT_SECONDS
    try:
        info = await asyncio.wait_for(redis_health(), timeout=timeout)
        return info.get("status", "unknown"), info.get("mode", "")
    except TimeoutError:
        return "error", f"timeout after {timeout}s"
    except Exception as exc:
        return "error", type(exc).__name__


async def _schema_status() -> dict:
    """表结构是否就绪 (带缓存)。SQLite 是启动时按模型建的, 总是就绪; PostgreSQL 看 alembic 版本"""
    if settings.is_sqlite:
        return {"ready": True, "detail": "sqlite (schema from models)"}
    now = time.monotonic()
    if _schema_cache["result"] is not None and now - _schema_cache["checked_at"] < _SCHEMA_CACHE_TTL:
        return _schema_cache["result"]

    def check() -> dict:
        try:
            from app.migrate import schema_status

            return schema_status()
        except Exception as exc:
            return {"ready": False, "detail": "%s: %s" % (type(exc).__name__, str(exc)[:200])}

    # 开同步连接是阻塞的, 放到线程里
    result = await asyncio.to_thread(check)
    _schema_cache["checked_at"] = time.monotonic()
    _schema_cache["result"] = result
    return result


@router.get("/readiness")
async def readiness():
    """就绪探针 — 是否可以接收流量

    - 200: 数据库可用且表结构是最新的
    - 503: 关键依赖异常 (Redis 不可达时也是 503, 但它只影响限流 / 黑名单的跨进程共享)
    """
    checks: dict = {}

    db_status, db_detail = await _check_database()
    checks["database"] = "ok" if db_status == "ok" else f"fail: {db_detail}"

    schema = await _schema_status()
    checks["schema"] = "ok" if schema["ready"] else f"fail: {schema['detail']}"

    redis_status, redis_detail = await _check_redis()
    checks["redis"] = (
        "ok" if redis_status == "ok" else ("degraded" if redis_status == "degraded" else f"fail: {redis_detail}")
    )

    # 后台任务: 只读最近一次后台探测的结果, 不在这里等 broker
    celery = celery_snapshot()
    checks["celery"] = celery["status"]
    if celery.get("missing_queues"):
        # worker 在线但没消费这些队列 —— 路由过去的任务 (审计 / 文档) 不会被处理
        checks["celery"] = "%s: %s" % (celery["status"], ", ".join(celery["missing_queues"]))

    checks["metrics"] = "enabled" if is_metrics_enabled() else "disabled"

    ready = checks["database"] == "ok" and checks["schema"] == "ok" and checks["redis"] == "ok"
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "checks": checks,
            "version": __version__,
            "timestamp": utcnow().isoformat(),
        },
    )


# ============================================================
#  Prometheus 指标端点
# ============================================================


@router.get("/metrics", include_in_schema=False)
async def metrics():
    """Prometheus 指标端点 (供 Prometheus 抓取, 文本格式)"""
    data, content_type = get_metrics()
    return PlainTextResponse(content=data, media_type=content_type)


__all__ = ["router"]
