"""RAG-PY 项目压测场景（项目适配层 🟨）

## 设计
  继承 locustfile.BaseRAGUser（已处理注册/登录/token），在子类里定义 @task。

## 场景列表（用 --tags 选择）
  - auth:   鉴权相关（登录 / me）
  - kb:     知识库 CRUD
  - rag:    检索链路（建 KB → 上传文档 → 向量检索）
  - chat:   问答（检索 + LLM）
  - mixed:  上述混合（默认）

## 运行示例
  ```
  # 单独跑鉴权场景
  locust -f locustfile.py --host http://localhost:8000 --tags auth

  # 跑检索链路（最重，最贴近真实业务）
  locust -f locustfile.py --host http://localhost:8000 --tags rag

  # 混合场景（默认，按 weight 分配）
  locust -f locustfile.py --host http://localhost:8000
  ```

## 压测前
  被测服务要用 RATE_LIMIT_ENABLED=false 启动（原因见 locustfile.py 文件头）。
  rag / chat 场景需要一个有文档的知识库：设 LOAD_KB_ID 指向它；没设或不可用时，
  每个虚拟用户会自己建一个知识库并上传一篇文档（所以不预置数据也能跑）。
"""

from __future__ import annotations

import random

from locust import tag, task
from locustfile import API_PREFIX, DEFAULT_KB_ID, BaseRAGUser, rate_limited_hint, unwrap


# 给自建知识库上传的文档：几段互相独立的内容，让下面的固定查询都能命中
SEED_DOCUMENT = """Retrieval-augmented generation combines a retriever with a large language model.

A vector database stores text embeddings and answers similarity queries with approximate nearest neighbour search.

Redis is an in-memory data store that is often used for caching, rate limiting and task queues.

Celery runs background tasks asynchronously with workers consuming messages from a broker such as Redis.

FastAPI is an asynchronous web framework for Python built on top of Starlette and pydantic.
"""

SEED_QUERIES = [
    "什么是 RAG 系统",
    "FastAPI 性能优化",
    "Redis 缓存穿透",
    "Celery 任务队列",
    "向量数据库",
]


# ============================================================
#  场景 1: 鉴权压力（auth）
# ============================================================
class AuthUser(BaseRAGUser):
    """鉴权场景：模拟用户反复登录、查 /me。

    覆盖:
      - 重复登录（验证 token 生成性能 + DB 压力）
      - /me 查询（验证鉴权依赖 + JWT 解码 + 用户状态查询性能）
    """

    abstract = False
    weight = 2  # 混合场景里占 20%

    @task(3)
    @tag("auth")
    def get_me(self):
        """查 /auth/me，验证 JWT 解码 + DB user 查询性能。"""
        if not self._require_token():
            return
        with self.client.get(
            f"{API_PREFIX}/auth/me",
            headers=self._auth_headers(),
            name="GET /auth/me",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            else:
                resp.failure("/auth/me 异常: HTTP %d%s" % (resp.status_code, rate_limited_hint(resp.status_code)))

    @task(1)
    @tag("auth")
    def relogin(self):
        """重新登录拿新 token（不登出，模拟用户在多设备登录）。"""
        login_payload = {
            "username": self.username,
            "password": self.password,
        }
        with self.client.post(
            f"{API_PREFIX}/auth/login",
            json=login_payload,
            name="POST /auth/login (relogin)",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                data = unwrap(resp.json())
                new_token = data.get("access_token") or data.get("token")
                if new_token:
                    self.token = new_token
                    resp.success()
                else:
                    resp.failure("relogin 响应没找到 token: %s" % list(data.keys()))
            else:
                resp.failure("relogin 失败: HTTP %d%s" % (resp.status_code, rate_limited_hint(resp.status_code)))


# ============================================================
#  场景 2: 知识库 CRUD（kb）
# ============================================================
class KBUser(BaseRAGUser):
    """知识库场景：建 KB → 查列表 → 查详情。

    覆盖:
      - KB 创建（验证 DB 写 + user_id 关联）
      - KB 列表查询（验证分页 + 权限过滤）
      - KB 详情（验证 ownership 校验，防 IDOR）
    """

    abstract = False
    weight = 2  # 混合场景里占 20%

    @task(2)
    @tag("kb")
    def create_and_list_kb(self):
        """建 KB → 查列表，验证「写后立即能查到」。"""
        if not self._require_token():
            return
        # 1) 建 KB
        kb_name = "load_kb_%d" % random.randint(1, 10**9)
        with self.client.post(
            f"{API_PREFIX}/knowledge-bases",
            json={
                "name": kb_name,
                "description": "locust 压测创建的知识库",
                "chunk_size": 500,
                "chunk_overlap": 50,
                "is_public": False,
            },
            headers=self._auth_headers(),
            name="POST /knowledge-bases",
            catch_response=True,
        ) as resp:
            if resp.status_code in (200, 201):
                data = unwrap(resp.json())
                kb_id = data.get("id") or data.get("kb_id")
                if kb_id:
                    self.kb_id = kb_id
                    resp.success()
                else:
                    resp.failure("建 KB 响应没找到 id: %s" % list(data.keys()))
            else:
                resp.failure(
                    "建 KB 失败: HTTP %d%s, body=%s"
                    % (resp.status_code, rate_limited_hint(resp.status_code), resp.text[:200])
                )
                return

        # 2) 查列表
        with self.client.get(
            f"{API_PREFIX}/knowledge-bases?page=1&page_size=10",
            headers=self._auth_headers(),
            name="GET /knowledge-bases",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            else:
                resp.failure("查 KB 列表失败: HTTP %d" % resp.status_code)

    @task(1)
    @tag("kb")
    def get_kb_detail(self):
        """查 KB 详情（如果有 self.kb_id 就用，否则随机 1-100 测 IDOR 防护）。"""
        if not self._require_token():
            return
        kb_id = self.kb_id or random.randint(1, 100)
        with self.client.get(
            f"{API_PREFIX}/knowledge-bases/{kb_id}",
            headers=self._auth_headers(),
            name="GET /knowledge-bases/{id}",
            catch_response=True,
        ) as resp:
            # 200 = 自己的 KB；404 = 别人的或不存在（防 IDOR）
            if resp.status_code in (200, 404):
                resp.success()
            else:
                resp.failure("查 KB 详情异常: HTTP %d" % resp.status_code)


# ============================================================
#  场景 3: 检索链路（rag）
# ============================================================
class RAGUser(BaseRAGUser):
    """检索场景：建 KB → 上传文档 → 向量检索。

    每个虚拟用户第一次执行时准备一个有文档的知识库（优先用 LOAD_KB_ID 指定的，
    否则自建），之后反复检索。建库和上传也算进统计，能看到写入路径的压力。
    """

    abstract = False
    weight = 3  # 混合场景里占 30%（最重要）

    def _default_kb_usable(self) -> bool:
        """LOAD_KB_ID 指定的知识库对当前用户可读吗"""
        with self.client.get(
            f"{API_PREFIX}/knowledge-bases/{DEFAULT_KB_ID}",
            headers=self._auth_headers(),
            name="GET /knowledge-bases/{id}",
            catch_response=True,
        ) as resp:
            # 不可用不算失败：只是没有预置数据，下面会自建
            resp.success()
            return resp.status_code == 200

    def _create_own_kb(self):
        """自建一个知识库并上传一篇文档，返回 kb_id（失败返回 None）"""
        with self.client.post(
            f"{API_PREFIX}/knowledge-bases",
            json={"name": "load_rag_%d" % random.randint(1, 10**9), "is_public": False},
            headers=self._auth_headers(),
            name="POST /knowledge-bases",
            catch_response=True,
        ) as resp:
            if resp.status_code not in (200, 201):
                resp.failure("建 KB 失败: HTTP %d" % resp.status_code)
                return None
            data = unwrap(resp.json())
            kb_id = data.get("id")
            if not kb_id:
                resp.failure("建 KB 响应没找到 id")
                return None
            resp.success()

        with self.client.post(
            f"{API_PREFIX}/knowledge-bases/{kb_id}/documents",
            files={"file": ("load_seed.txt", SEED_DOCUMENT.encode("utf-8"), "text/plain")},
            headers=self._auth_headers(),
            name="POST /knowledge-bases/{id}/documents",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure("上传文档失败: HTTP %d, body=%s" % (resp.status_code, resp.text[:200]))
                return None
            status = (unwrap(resp.json()) or {}).get("document", {}).get("status")
            if status not in ("processed", "skipped"):
                resp.failure("文档没有处理完成: status=%s" % status)
                return None
            resp.success()
        return kb_id

    def _ensure_kb(self):
        if self.kb_id:
            return self.kb_id
        if self._default_kb_usable():
            self.kb_id = DEFAULT_KB_ID
        else:
            self.kb_id = self._create_own_kb()
        return self.kb_id

    @task
    @tag("rag")
    def rag_search_query(self):
        """在知识库里做一次向量检索。"""
        if not self._require_token():
            return
        kb_id = self._ensure_kb()
        if not kb_id:
            return

        query = random.choice(SEED_QUERIES)
        with self.client.post(
            f"{API_PREFIX}/retrieval/search/{kb_id}",
            json={"query_text": query, "top_k": 3, "min_score": 0.0},
            headers=self._auth_headers(),
            name="POST /retrieval/search/{kb_id}",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            else:
                resp.failure(
                    "retrieval/search 异常: HTTP %d%s, body=%s"
                    % (resp.status_code, rate_limited_hint(resp.status_code), resp.text[:200])
                )


# ============================================================
#  场景 4: chat 问答（chat）
# ============================================================
class ChatUser(BaseRAGUser):
    """Chat 场景：发问答请求，验证完整 RAG + LLM 链路性能。

    注意:
      - /chat/message 对公开知识库匿名可访问；带上 token 可以访问自己的知识库
      - 这个场景最重（LLM 调用），weight 给低一点
    """

    abstract = False
    weight = 1  # 混合场景里占 10%（最重，所以权重低）

    @task
    @tag("chat")
    def chat_message(self):
        """发一个 chat 消息（非流式），测端到端延迟。"""
        headers = self._auth_headers()
        kb_id = self.kb_id or DEFAULT_KB_ID
        query = random.choice(SEED_QUERIES)

        with self.client.post(
            f"{API_PREFIX}/chat/message",
            json={"message": query, "knowledge_base_id": kb_id},
            headers=headers,
            name="POST /chat/message",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            elif resp.status_code in (403, 404):
                # 没有 token 且知识库不是公开的, 或知识库不存在: 数据没准备好
                resp.failure(
                    "chat 被拒绝: HTTP %d (知识库 %s 不可访问, 请预置公开知识库并设 LOAD_KB_ID)"
                    % (resp.status_code, kb_id)
                )
            else:
                resp.failure(
                    "chat 异常: HTTP %d%s, body=%s"
                    % (resp.status_code, rate_limited_hint(resp.status_code), resp.text[:200])
                )
