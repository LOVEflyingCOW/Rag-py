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


async def _watchdog(loop):
    await asyncio.sleep(8)
    print("=== DUMPING ASYNC TASKS ===", file=sys.stderr)
    for t in asyncio.all_tasks():
        print("TASK:", t, file=sys.stderr)
        for f in t.get_stack():
            print("    ", f, file=sys.stderr)
    print("=== END DUMP ===", file=sys.stderr)


async def main():
    loop = asyncio.get_running_loop()
    loop.create_task(_watchdog(loop))

    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    # reload database + entities to bind to fresh in-memory Base
    from app.models import database as db_mod
    importlib.reload(db_mod)
    for sub in ["app.models.entities.tenant", "app.models.entities.user",
                "app.models.entities.knowledge_base", "app.models.entities.document",
                "app.models.entities.conversation", "app.models.entities.auth"]:
        try:
            importlib.reload(importlib.import_module(sub))
        except Exception as e:
            print("reload skip", sub, e)
    try:
        importlib.reload(importlib.import_module("app.models.entities"))
    except Exception as e:
        print("reload pkg skip", e)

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
    from app.core.security import hash_password, create_access_token
    from app.models.entities.user import User

    u = User(username="pytest_diag", email="diag@test.com",
             password_hash=hash_password("Test123456"),
             is_active=True, is_admin=False)
    session.add(u)
    await session.commit()
    await session.refresh(u)
    token = create_access_token(user_id=u.id, username=u.username, roles=[])

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        print("POSTING...")
        r = await c.post("/api/v1/knowledge-bases",
                         json={"name": "diag-kb", "description": "d"},
                         headers={"Authorization": f"Bearer {token}"})
        print("RESULT", r.status_code, r.text[:300])

    await engine.dispose()


asyncio.run(main())
print("DONE")