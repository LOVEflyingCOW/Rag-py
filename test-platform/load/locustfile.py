"""locust 压测脚本 - 通用化设计（平台内核 🟦）

## 作用
  替代 backend/tests/load/test_concurrent.py 的「asyncio.gather 并发」伪压测，
  用 locust 提供：
    - 真 RPS 控制（--spawn-rate / --users）
    - P50/P95/P99 延迟分布
    - 失败率 / 错误统计
    - HTML 报告 + CSV 导出
    - Web UI 实时曲线（本地）

## 架构（通用核心 🟦 + 项目适配层 🟨）
  🟦 平台内核（本文件）:
     - BaseRAGUser: 处理「注册→登录→token 管理」的通用流程
     - 通过环境变量读项目特定配置（API 路由前缀、登录端点、payload 模板）
     - 用 @tag 标记 task，--tags 选择场景

  🟨 项目适配层（scenarios/ragpy_scenarios.py）:
     - 定义具体项目的 @task（健康检查/鉴权/RAG 查询/混合）
     - 覆盖路由前缀、payload 字段
     - 新项目复制 scenarios/ 改一份即可

## 运行方式
  ```
  # 0) 装依赖 (在已经装了 backend/requirements-dev.txt 的环境里再装 locust)
  pip install locust

  # 1) 起 app（任意方式，端口 8000）
  cd backend
  python -m uvicorn app.main:app --port 8000

  # 2) Web UI 模式（本地调试，浏览器实时看曲线）
  cd test-platform/load
  locust -f locustfile.py --host http://localhost:8000

  # 3) 无头模式（CI / 一次性压测，生成 HTML 报告）
  locust -f locustfile.py --host http://localhost:8000 ^
      --headless --users 50 --spawn-rate 5 --run-time 30s ^
      --tags rag --html ../../backend/reports/locust_report.html

  # 4) 一键脚本
  run_load.bat rag 50 5 30s      (Windows)
  ./run_load.sh rag 50 5 30s     (Linux / macOS)
  ```

## 环境变量（CI / 脚本用）
- LOAD_API_PREFIX: 路由前缀，默认 /api/v1
- LOAD_AUTH_REGISTER: 注册端点，默认 {prefix}/auth/register
- LOAD_AUTH_LOGIN:    登录端点，默认 {prefix}/auth/login
- LOAD_DEFAULT_PASSWORD: 注册默认密码，默认 Test123456
- LOAD_SCENARIO: 默认场景，默认 mixed（可被 --tags 覆盖）
- LOAD_KB_ID: rag / chat 场景默认使用的知识库 ID（默认 1；rag 场景在拿不到时会自建）

## 被测服务的限流
注册和登录是匿名接口，受匿名限流（默认 30 次/分钟）约束。压测时每个虚拟用户都要注册 + 登录，
几十个并发用户几秒钟就会触发限流，之后的请求全是 429。所以压测时要关掉被测服务的限流：

    set RATE_LIMIT_ENABLED=false   # 然后再启动 app

脚本遇到 429 会记为失败并提示这一点，不会把它当成「预期行为」。

## 通用化说明（新项目接入）
  1. 复制 test-platform/load/ 整个目录
  2. 改 scenarios/ 下的 .py 文件，定义你项目的 @task
  3. 改 locustfile.py 末尾的 `from scenarios.ragpy_scenarios import *`
     → 指向你项目的 scenarios
  4. 启 app + 跑 locust，路由前缀通过环境变量适配
"""

from __future__ import annotations

import os
import random
import time

from typing import Any, Optional

from locust import HttpUser, between, tag, task


# ============================================================
#  配置（环境变量驱动，避免硬编码）
# ============================================================
API_PREFIX = os.environ.get("LOAD_API_PREFIX", "/api/v1").rstrip("/")
REGISTER_URL = os.environ.get("LOAD_AUTH_REGISTER", f"{API_PREFIX}/auth/register")
LOGIN_URL = os.environ.get("LOAD_AUTH_LOGIN", f"{API_PREFIX}/auth/login")
DEFAULT_PASSWORD = os.environ.get("LOAD_DEFAULT_PASSWORD", "Test123456")
DEFAULT_KB_ID = int(os.environ.get("LOAD_KB_ID", "1"))


def unwrap(data: Any) -> Any:
    """取出接口统一响应包装里的 data 字段。

    本项目的接口都返回 {"success": ..., "code": ..., "data": {...}}，
    token、id 等字段在 data 里面，不在顶层。
    """
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], (dict, list)):
        return data["data"]
    return data


def rate_limited_hint(status_code: int) -> str:
    """429 的统一提示"""
    if status_code != 429:
        return ""
    return "被限流 (HTTP 429): 压测时请用 RATE_LIMIT_ENABLED=false 启动被测服务"


# ============================================================
#  平台内核 🟦 BaseRAGUser
#  通用登录基类：所有项目共享的「注册→登录→token」流程
# ============================================================
class BaseRAGUser(HttpUser):
    """通用压测用户基类。

    生命周期:
      1. on_start: 注册一个唯一用户 → 登录拿 token → 后续请求带 Authorization
      2. wait_time: 1-3 秒随机间隔（模拟真实用户思考时间）
      3. on_stop:  （可选）登出 / 撤销 token

    子类化:
      - 在 scenarios/ 下定义 @task 方法
      - 用 self.client.get/post/... 发请求（locust 自动统计延迟/失败）
      - 用 self._auth_headers() 拿带 token 的 headers

    ⚠️ 重要：on_start 失败会直接 return，后续 task 全部跳过（避免 401 噪声）
    """

    # 每次请求间隔 1-3 秒（模拟真实用户）
    wait_time = between(1, 3)

    # 抽象属性：子类必须设 abstract = False 或定义 @task 才会被实例化
    abstract = True

    def on_start(self):
        """每个虚拟用户启动时：注册 + 登录 + 拿 token。"""
        self.username = "load_%d_%d" % (int(time.time()), random.randint(1, 10**6))
        self.password = DEFAULT_PASSWORD
        self.email = "%s@example.com" % self.username
        self.token: Optional[str] = None
        self.kb_id: Optional[int] = None

        # 1) 注册
        reg_payload = {
            "username": self.username,
            "email": self.email,
            "password": self.password,
            "confirm_password": self.password,
        }
        with self.client.post(
            REGISTER_URL,
            json=reg_payload,
            name="POST /auth/register",
            catch_response=True,
        ) as resp:
            # 200 / 201 = 成功；409 = 已存在（重试时可能）；其他 = 失败
            if resp.status_code in (200, 201):
                resp.success()
            elif resp.status_code == 409:
                # 用户名撞了（极小概率）：不算失败，继续用同一个账号登录
                resp.success()
            else:
                resp.failure(
                    "注册失败: HTTP %d%s, body=%s"
                    % (resp.status_code, rate_limited_hint(resp.status_code), resp.text[:200])
                )
                return  # 注册失败后续没必要继续

        # 2) 登录
        login_payload = {
            "username": self.username,
            "password": self.password,
        }
        with self.client.post(
            LOGIN_URL,
            json=login_payload,
            name="POST /auth/login",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(
                    "登录失败: HTTP %d%s, body=%s"
                    % (resp.status_code, rate_limited_hint(resp.status_code), resp.text[:200])
                )
                return
            data = unwrap(resp.json())
            # 兼容多种 token 字段名（access_token / token / accessToken）
            self.token = data.get("access_token") or data.get("token") or data.get("accessToken")
            if not self.token:
                resp.failure("登录响应没找到 token 字段: %s" % list(data.keys()))
                return
            resp.success()

    def _auth_headers(self) -> dict:
        """返回带 Authorization Bearer 的 headers。"""
        if not self.token:
            return {}
        return {"Authorization": "Bearer %s" % self.token}

    def _require_token(self) -> bool:
        """检查 token 是否可用；不可用则返回 False（task 直接 return）。

        用法:
            def some_task(self):
                if not self._require_token():
                    return
                self.client.get("/api/v1/...", headers=self._auth_headers())
        """
        return self.token is not None


# ============================================================
#  默认 task：健康检查（最轻量，任何项目都有）
# ============================================================
class HealthCheckUser(BaseRAGUser):
    """轻量场景：只打 /health/liveness。

    用途:
      - 验证 ASGI 中间件不死锁（大量并发）
      - 快速回归（不需要 DB / Redis 准备）

    健康探针不应该被限流 (Kubernetes 会按固定频率探测它, 被限流就会被判定为故障并重启),
    所以这里 429 记为失败。

    用 --tags health 单独跑这个场景。
    """

    abstract = False
    weight = 1  # 默认权重，--tags 没指定时混合场景里用的比例

    @task
    @tag("health")
    def healthz_live(self):
        """打 /health/liveness 端点。"""
        # 用 self.client.get 而不是 requests，locust 才会统计延迟
        with self.client.get(
            "/health/liveness",
            name="GET /health/liveness",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            else:
                resp.failure("health 异常: HTTP %d%s" % (resp.status_code, rate_limited_hint(resp.status_code)))


# ============================================================
#  导入项目特定场景（🟨 项目适配层）
# ============================================================
# 默认从 scenarios.ragpy_scenarios 导入所有 @task class
# 新项目改这一行指向自己的 scenarios 模块
try:
    from scenarios.ragpy_scenarios import *  # noqa: F401,F403
except ImportError as e:
    # scenarios 目录不存在时降级（只用 HealthCheckUser）
    import sys

    sys.stderr.write(
        "[locustfile] 警告: scenarios.ragpy_scenarios 导入失败 (%s)\n"
        "  只会跑 HealthCheckUser 场景。\n"
        "  新项目请在 test-platform/load/scenarios/ 下创建 .py 文件\n" % e
    )
