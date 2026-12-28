"""FastAPI 应用入口

启动顺序 (create_app):
  1. 校验配置 —— 非开发环境拒绝默认 SECRET_KEY / 开着的 APP_DEBUG (进程直接退出)
  2. 建目录、创建 app、注册中间件和路由

生命周期 (lifespan):
  启动: (可选) 执行数据库迁移 → 检查 / 初始化表结构 → 连 Redis → 启动后台状态探测
  关闭: 停探测 → 等审计写入落盘 → 关 Redis → 释放数据库连接
"""

from __future__ import annotations

import asyncio

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app.api import health
from app.api.health_tasks import start_background_probe, stop_background_probe
from app.api.v1 import api_router
from app.core.config import APP_VERSION, settings
from app.core.exceptions import global_exception_handler, validation_exception_handler
from app.core.logging import logger


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Application starting up...")
    await _startup()
    yield
    await _shutdown()


async def _startup() -> None:
    from app.models.database import init_db

    if settings.RUN_MIGRATIONS_ON_STARTUP and not settings.is_sqlite:
        from app.migrate import run_migrations

        await asyncio.to_thread(run_migrations)

    try:
        await init_db()
    except Exception as exc:
        # 启动不会因此失败; /health/readiness 会报 not_ready
        logger.exception("Failed to initialize database: %s", exc)

    redis_ok = await _connect_redis()
    if redis_ok:
        from app.core.middleware.rate_limit import _load_lua_script

        await _load_lua_script()
        logger.info("Redis initialized (rate limiter + token blacklist active)")
    else:
        logger.warning("Redis unavailable, using in-memory fallback for rate limiting and blacklist")

    await start_background_probe()
    logger.info("Application started successfully")


async def _connect_redis() -> bool:
    """连 Redis; 最多等几秒, 不让启动卡住"""
    from app.core.redis import init_redis

    try:
        return bool(await asyncio.wait_for(init_redis(), timeout=10.0))
    except TimeoutError:
        logger.warning("Redis connection timed out during startup")
        return False
    except Exception as exc:
        logger.warning("Redis initialization failed: %s: %s", type(exc).__name__, exc)
        return False


async def _shutdown() -> None:
    from app.core.middleware.audit import wait_for_pending_audit_writes
    from app.core.redis import close_redis
    from app.models.database import dispose_async_engine, dispose_sync_engine

    logger.info("Application shutting down...")
    await stop_background_probe()
    with _swallow("waiting for audit writes"):
        await wait_for_pending_audit_writes(timeout=5.0)
    with _swallow("closing redis"):
        await close_redis()
    with _swallow("disposing async engine"):
        await dispose_async_engine()
    with _swallow("disposing sync engine"):
        dispose_sync_engine()
    logger.info("Application shut down")


class _swallow:
    """关闭阶段每一步都尽力执行, 不因为一步失败就跳过后面的"""

    def __init__(self, what: str):
        self.what = what

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc is not None and not isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
            logger.warning("shutdown step failed (%s): %s: %s", self.what, type(exc).__name__, exc)
        return exc is None or not isinstance(exc, (asyncio.CancelledError, GeneratorExit))


def create_app() -> FastAPI:
    """创建 FastAPI 应用实例"""
    # 不安全的配置在这里就被拒绝: 进程直接起不来, 而不是带着空密钥 / 默认密钥对外服务
    settings.validate_for_runtime()

    settings.ensure_dirs()

    app = FastAPI(
        title=settings.APP_NAME,
        version=APP_VERSION,
        description="RAG Knowledge Base System",
        docs_url="/docs",
        redoc_url="/redoc",
        debug=settings.APP_DEBUG,
        lifespan=lifespan,
    )

    # 中间件 (注册顺序: 后注册的先执行)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from app.core.middleware import (
        AuditLogMiddleware,
        IdempotencyMiddleware,
        MetricsMiddleware,
        RateLimitMiddleware,
        SecurityHeadersMiddleware,
        TracingMiddleware,
    )

    # 注册顺序 (后注册先执行): Tracing → Metrics → Security → Idempotency → RateLimit → Audit
    app.add_middleware(AuditLogMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(MetricsMiddleware)
    app.add_middleware(TracingMiddleware)

    app.add_exception_handler(Exception, global_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)

    app.include_router(health.router)
    app.include_router(api_router, prefix="/api")

    @app.get("/", tags=["Root"])
    async def root():
        return {
            "name": settings.APP_NAME,
            "version": app.version,
            "status": "running",
            "docs": "/docs",
            "health": "/health",
        }

    return app


app = create_app()
