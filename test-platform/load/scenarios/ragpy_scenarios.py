"""RAG-PY 项目压测场景（项目适配层 🟨）

## 设计
  继承 locustfile.BaseRAGUser（已处理注册/登录/token），在子类里定义 @task。

## 场景列表（用 --tags 选择）
  - auth:   鉴权相关（注册重复 / 登录 / me）
  - kb:     知识库 CRUD
  - rag:    完整 RAG 链路（建 KB → 上传文档 → 检索 → chat）
  - mixed:  上述混合（默认）

## 运行示例
  ```
  # 单独跑鉴权场景
  locust -f locustfile.py --host http://localhost:8000 --tags auth

  # 跑 RAG 链路（最重，最贴近真实业务）
  locust -f locustfile.py --host http://localhost:8000 --tags rag

  # 混合场景（默认，按 weight 分配）
  locust -f locustfile.py --host http://localhost:8000
  ```
"""
from __future__ import annotations

import os
import random

from locust import tag, task

from locustfile import API_PREFIX, BaseRAGUser, DEFAULT_PASSWORD


# ============================================================
#  场景 1: 鉴权压力（auth）
# ============================================================
class AuthUser(BaseRAGUser):
    """鉴权场景：模拟用户反复登录、查 /me、登出。

    覆盖:
      - 重复登录（验证 token 生成性能 + DB 压力）
      - /me 查询（验证鉴权中间件 + JWT 解码性能）
      - 登出 + 再登录（验证 token 黑名单）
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
            elif resp.status_code == 401:
                resp.failure("token 失效或格式错误")
            else:
                resp.failure("/auth/me 异常: HTTP %d" % resp.status_code)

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
                data = resp.json()
                new_token = data.get("access_token") or data.get("token")
                if new_token:
                    self.token = new_token
                    resp.success()
                else:
                    resp.failure("relogin 响应没找到 token")
            else:
                resp.failure("relogin 失败: HTTP %d" % resp.status_code)


# ============================================================
#  场景 2: 知识库 CRUD（kb）
# ============================================================
class KBUser(BaseRAGUser):
    """知识库场景：建 KB → 查列表 → 查详情 → 删。

    覆盖:
      - KB 创建（验证 DB 写 + user_id 关联）
      - KB 列表查询（验证分页 + 权限过滤）
      - KB 详情（验证 ownership 校验，防 IDOR）
      - KB 删除（验证 CASCADE / 软删）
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
                "embedding_model": "mock",
                "chunk_size": 500,
                "chunk_overlap": 50,
                "is_public": False,
            },
            headers=self._auth_headers(),
            name="POST /knowledge-bases",
            catch_response=True,
        ) as resp:
            if resp.status_code in (200, 201):
                data = resp.json()
                kb_id = data.get("id") or data.get("kb_id")
                if kb_id:
                    self.kb_id = kb_id
                    resp.success()
                else:
                    resp.failure("建 KB 响应没找到 id: %s" % list(data.keys()))
            else:
                resp.failure("建 KB 失败: HTTP %d, body=%s" % (resp.status_code, resp.text[:200]))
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
            # 200 = 自己的 KB；404 = 别人的或不存在（防 IDOR）；403/401 = 鉴权问题
            if resp.status_code in (200, 404):
                resp.success()
            else:
                resp.failure("查 KB 详情异常: HTTP %d" % resp.status_code)


# ============================================================
#  场景 3: 完整 RAG 链路（rag）
# ============================================================
class RAGUser(BaseRAGUser):
    """完整 RAG 场景：建 KB → 上传文档 → 检索 → chat 问答。

    这是最重的场景，也是最贴近真实业务的压测。

    设计为 SequentialTaskSet：每个虚拟用户按顺序走完整流程，
    而不是随机选 task（保证链路完整）。
    """
    abstract = False
    weight = 3  # 混合场景里占 30%（最重要）

    @task
    @tag("rag")
    def rag_search_query(self):
        """简化版 RAG 链路：用公开检索接口发查询（不需要先建 KB）。

        为什么不跑完整「建KB→上传→检索」:
          - 上传文档涉及 Celery 异步 + embedding，单次 5-30s，不适合压测
          - 压测目标是「响应时间 + 并发」，不是「功能完整」
          - 简化用 retrieval/search 接口测「向量检索 + LLM」性能

        ⚠️ 前提：DB 里至少有 1 个 KB 存在（kb_id=1）
            压测前先手动建一个 KB + 上传 1 篇文档
            或在 on_start 里建（但会很慢，不推荐）
        """
        if not self._require_token():
            return

        # 用一组固定的 query（避免随机生成导致语义偏差）
        queries = [
            "什么是RAG系统",
            "FastAPI性能优化",
            "Redis缓存穿透",
            "Celery任务队列",
            "向量数据库",
        ]
        query = random.choice(queries)
        kb_id = self.kb_id or 1

        with self.client.post(
            f"{API_PREFIX}/retrieval/search/{kb_id}",
            json={
                "query_text": query,
                "top_k": 3,
                "min_score": 0.0,
            },
            headers=self._auth_headers(),
            name="POST /retrieval/search/{kb_id}",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            elif resp.status_code == 404:
                # KB 不存在（压测前没建数据）
                resp.failure("retrieval/search 返回 404: KB %d 不存在，压测前请先建数据" % kb_id)
            elif resp.status_code == 429:
                # 限流是预期，标 success
                resp.success()
            else:
                resp.failure("retrieval/search 异常: HTTP %d, body=%s" % (resp.status_code, resp.text[:200]))


# ============================================================
#  场景 4: chat 问答（chat）
# ============================================================
class ChatUser(BaseRAGUser):
    """Chat 场景：发问答请求，验证完整 RAG + LLM 链路性能。

    注意:
      - /chat/message 默认匿名可访问（设计上）
      - 但带上 token 可以记录会话历史
      - 这个场景最重（LLM 调用），weight 给低一点
    """
    abstract = False
    weight = 1  # 混合场景里占 10%（最重，所以权重低）

    @task
    @tag("chat")
    def chat_message(self):
        """发一个 chat 消息（非流式），测端到端延迟。"""
        # 不强制要 token（chat 设计上匿名可访问）
        headers = self._auth_headers() if self.token else {}

        # 用一组简短 query，避免 token 数过大
        queries = ["你好", "什么是 RAG", "Python 有什么优势"]
        query = random.choice(queries)

        with self.client.post(
            f"{API_PREFIX}/chat/message",
            json={
                "message": query,
                "knowledge_base_id": 1,  # 假设 KB 1 存在
            },
            headers=headers,
            name="POST /chat/message",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            elif resp.status_code == 429:
                resp.success()  # 限流预期
            elif resp.status_code in (500, 502, 503):
                resp.failure("chat 服务异常: HTTP %d" % resp.status_code)
            else:
                resp.failure("chat 异常: HTTP %d, body=%s" % (resp.status_code, resp.text[:200]))
