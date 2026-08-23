import asyncio
import faulthandler
import sys

faulthandler.dump_traceback_later(15, exit=False)

async def main():
    import httpx
    print("STEP import app.main")
    from app.main import app
    print("STEP app created, routes:", len(app.routes))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        print("STEP GET /health")
        r = await c.get("/health")
        print("HEALTH", r.status_code, r.text[:200])
        print("STEP GET / (root)")
        r2 = await c.get("/")
        print("ROOT", r2.status_code, r2.text[:200])

try:
    asyncio.run(main())
    print("DONE")
except Exception as e:
    print("ERROR", type(e).__name__, e)
    import traceback
    traceback.print_exc()