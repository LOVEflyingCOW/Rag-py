import asyncio
import importlib
import sys
import time

BACKEND = r"c:\Users\LEgion\Desktop\backend\RAG-PY\backend"
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

from app.core.config import settings

settings.REDIS_URL = "redis://fake:6379/0"
settings.CELERY_BROKER_URL = "memory://"
settings.CELERY_RESULT_BACKEND = "cache+memory://"
settings.DATABASE_URL = "sqlite+aiosqlite:///:memory:"
settings.DATABASE_SYNC_URL = "sqlite:///:memory:"

import app.tasks.audit_tasks as at_mod
class _NoOpTask:
    def delay(self, *a, **kw):
        return None
    def apply_async(self, *a, **kw):
        return None
at_mod.write_audit_log = _NoOpTask()

import app.core.redis as redis_mod
redis_mod._redis_available = False
redis_mod._redis_client = None


def _println(*a):
    print(*a, flush=True)


def _dump_tasks():
    _println("=== DUMP ===")
    for t in asyncio.all_tasks():
        _println("TASK:", t)
        try:
            stack = t.get_stack()
            for f in stack:
                _println("    FRAME", f.f_code.co_filename, f.f_code.co_name, f.f_lineno)
        except Exception as e:
            _println("    no stack:", e)
        coro = getattr(t, "_coro", None)
        depth = 0
        while coro is not None and depth < 60:
            frame = getattr(coro, "cr_frame", None)
            loc = "?"
            if frame is not None:
                loc = "%s:%s:%s" % (frame.f_code.co_filename, frame.f_code.co_name, frame.f_lineno)
            _println("  " * depth + "AWAIT " + loc)
            coro = getattr(coro, "cr_await", None)
            depth += 1
    _println("=== END DUMP ===")


async def _watchdog():
    await asyncio.sleep(6)
    _dump_tasks()


async def main():
    loop = asyncio.get_running_loop()
    loop.create_task(_watchdog())

    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    from app.models import database as db_mod
    importlib.reload(db_mod)
    for sub in ["app.models.entities.tenant", "app.models.entities.user",
                "app.models.entities.knowledge_base", "app.models.entities.document",
                "app.models.entities.conversation", "app.models.entities.auth"]:
        try:
            importlib.reload(importlib.import_module(sub))
        except Exception as e:
            _println("reload skip", sub, e)

    from app.models.database import Base
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    session = Session()

    from app.main import app
    from app.api.dependencies import get_db_dep

    async def _gen():
        yield session

    app.dependency_overrides[get_db_dep] = _gen

    import httpx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=3.0
    ) as c:
        _println("GET /health ...")
        try:
            r = await asyncio.wait_for(c.get("/health"), timeout=5)
            _println("HEALTH RESULT", r.status_code, r.text[:100], flush=True)
        except Exception as e:
            _println("HEALTH EXC", type(e).__name__, str(e)[:200])

        _println("POST unauth ...")
        try:
            r = await asyncio.wait_for(
                c.post("/api/v1/knowledge-bases", json={"name": "x"}), timeout=5
            )
            _println("POST RESULT", r.status_code, r.text[:200], flush=True)
        except Exception as e:
            _println("POST EXC", type(e).__name__, str(e)[:200])

    await engine.dispose()
    _println("MAIN DONE")


asyncio.run(main())
_println("SCRIPT DONE")