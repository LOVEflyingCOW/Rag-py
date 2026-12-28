"""压测前预置数据：注册一个用户，建一个公开知识库，上传几篇文档，输出知识库 ID。

用法:
    python test-platform/load/seed_data.py [--host http://localhost:8000]

输出:
    最后一行是  LOAD_KB_ID=<id>
    如果设置了 GITHUB_ENV (GitHub Actions 运行器)，同时把它写进去，供后续步骤使用。

被测服务要用 RATE_LIMIT_ENABLED=false 启动，否则注册/登录会被匿名限流挡住 (30 次/分钟)。
退出码: 0 = 成功; 1 = 任一步失败。
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from typing import Any

import httpx


DEFAULT_PASSWORD = os.environ.get("LOAD_DEFAULT_PASSWORD", "Test123456")

DOCUMENTS = {
    "rag_intro.txt": (
        "Retrieval-augmented generation (RAG) combines a retriever with a large language model. "
        "The retriever searches a knowledge base for relevant passages and the model writes an answer "
        "grounded in those passages, citing the sources it used."
    ),
    "vector_search.txt": (
        "A vector database stores text embeddings and answers similarity queries with approximate "
        "nearest neighbour search. Cosine similarity is the most common distance metric for text."
    ),
    "redis.txt": (
        "Redis is an in-memory data store that is often used for caching, rate limiting, distributed "
        "locks and task queues. Cache penetration happens when many requests miss the cache at once."
    ),
    "celery.txt": (
        "Celery runs background tasks asynchronously. Workers consume messages from a broker such as "
        "Redis or RabbitMQ and report results to a result backend."
    ),
    "fastapi.txt": (
        "FastAPI is an asynchronous web framework for Python built on Starlette and pydantic. "
        "It generates an OpenAPI schema automatically from the route definitions."
    ),
}


def _unwrap(data: Any) -> Any:
    """接口统一响应 {"success", "code", "data"} 里取出 data"""
    if isinstance(data, dict) and isinstance(data.get("data"), (dict, list)):
        return data["data"]
    return data


def _fail(step: str, resp: httpx.Response) -> None:
    body = resp.text[:300]
    hint = " (被限流: 请用 RATE_LIMIT_ENABLED=false 启动被测服务)" if resp.status_code == 429 else ""
    print("[FAIL] %s: HTTP %d%s body=%s" % (step, resp.status_code, hint, body))
    sys.exit(1)


def wait_until_ready(base: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(base + "/health/liveness", timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    print("[FAIL] 被测服务在 %.0f 秒内没有就绪: %s" % (timeout, base))
    sys.exit(1)


def seed(base: str, username: str) -> int:
    api = base.rstrip("/") + "/api/v1"

    # 1) 注册 (已存在 = 409, 视为成功)
    r = httpx.post(
        api + "/auth/register",
        json={
            "username": username,
            "email": "%s@example.com" % username,
            "password": DEFAULT_PASSWORD,
            "confirm_password": DEFAULT_PASSWORD,
        },
        timeout=30,
    )
    if r.status_code not in (200, 201, 409):
        _fail("注册 %s" % username, r)

    # 2) 登录
    r = httpx.post(api + "/auth/login", json={"username": username, "password": DEFAULT_PASSWORD}, timeout=30)
    if r.status_code != 200:
        _fail("登录 %s" % username, r)
    token = _unwrap(r.json()).get("access_token")
    if not token:
        print("[FAIL] 登录响应里没有 access_token")
        sys.exit(1)
    headers = {"Authorization": "Bearer %s" % token}

    # 3) 建一个公开知识库 (公开 => 所有压测用户都能检索它)
    r = httpx.post(
        api + "/knowledge-bases",
        json={"name": "load_seed_%d" % int(time.time()), "description": "压测预置知识库", "is_public": True},
        headers=headers,
        timeout=30,
    )
    if r.status_code not in (200, 201):
        _fail("创建知识库", r)
    kb_id = _unwrap(r.json()).get("id")
    if not kb_id:
        print("[FAIL] 创建知识库的响应里没有 id")
        sys.exit(1)

    # 4) 上传文档
    for name, text in DOCUMENTS.items():
        r = httpx.post(
            api + "/knowledge-bases/%d/documents" % kb_id,
            files={"file": (name, text.encode("utf-8"), "text/plain")},
            headers=headers,
            timeout=60,
        )
        if r.status_code != 200:
            _fail("上传 %s" % name, r)
        status = ((_unwrap(r.json()) or {}).get("document") or {}).get("status")
        if status not in ("processed", "skipped"):
            print("[FAIL] 文档 %s 没有处理完成: status=%s" % (name, status))
            sys.exit(1)

    return int(kb_id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=os.environ.get("LOAD_HOST", "http://localhost:8000"))
    parser.add_argument("--username", default="load_seed_user")
    args = parser.parse_args()

    wait_until_ready(args.host)
    kb_id = seed(args.host, args.username)
    print("LOAD_KB_ID=%d" % kb_id)

    github_env = os.environ.get("GITHUB_ENV")
    if github_env:
        with open(github_env, "a", encoding="utf-8") as fh:
            fh.write("LOAD_KB_ID=%d\n" % kb_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
