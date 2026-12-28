"""审计日志中间件 — 记录 API 调用, 异步写入 audit_logs 表

写入路径:
  1. Celery 可用 → 投递 write_audit_log 任务, 由 worker 写库
  2. Celery 不可用 (没部署 / broker 掉线) → 在后台直接写库 (每个进程自己写)
  投递是「发完响应之后」在后台做的, 不占用请求时间。broker 掉线时熔断打开, 不会每个请求都去等超时。

记录什么:
  - 方法、路径、状态码、耗时、用户、IP、User-Agent、脱敏后的请求体
  - 路径里出现令牌的段落 (webhook/{token}) 打码
  - 请求体里字段名含有 password / token / secret / authorization 等的一律打码 (按子串匹配)
  - 健康探针 (/health/*) 和文档不记录: 频率极高, 没有审计价值
"""

from __future__ import annotations

import asyncio
import json
import re
import time

from typing import Any, Dict, Set

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.logging import logger


# 不记录审计日志的路径
EXEMPT_PATHS = {"/", "/favicon.ico"}
EXEMPT_PREFIXES = ("/health", "/docs", "/openapi.json", "/redoc")

# 请求体最大记录长度
MAX_BODY_LOG = 2000

# 字段名里含有这些子串的, 值一律打码
SENSITIVE_MARKERS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "cookie",
    "session_id",
    "private_key",
)

# 超过此大小 (bytes) 的请求不记录 body
MAX_BODY_SIZE = 10000

# 后台直接写库时最多同时挂多少个写入, 超过的丢弃 (只计数)
_MAX_DIRECT_WRITES_INFLIGHT = 50

# 路径里「下一格是机密」的段
_SECRET_AFTER_SEGMENTS = {"webhook", "token", "tokens"}
_MASK = "***"

# 运行状态 (供诊断 / 测试查看)
_dispatch_state: Dict[str, Any] = {
    "last_mode": None,  # "celery" | "db" | "dropped"
    "celery": 0,
    "db": 0,
    "dropped": 0,
}
_background_tasks: Set[asyncio.Task] = set()


def is_exempt(path: str) -> bool:
    return path in EXEMPT_PATHS or any(path == prefix or path.startswith(prefix + "/") for prefix in EXEMPT_PREFIXES)


def redact_path(path: str) -> str:
    """/api/v1/integration/webhook/<token> -> /api/v1/integration/webhook/***(避免令牌进入审计表和日志)"""
    segments = path.split("/")
    redacted = False
    for i in range(1, len(segments)):
        if segments[i - 1] in _SECRET_AFTER_SEGMENTS and segments[i]:
            segments[i] = _MASK
            redacted = True
    return "/".join(segments) if redacted else path


def _is_sensitive_key(key: Any) -> bool:
    lowered = str(key).lower()
    return any(marker in lowered for marker in SENSITIVE_MARKERS)


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    """递归脱敏: 敏感字段打码; 字符串截断; 层级太深直接截断"""
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {str(k): (_MASK if _is_sensitive_key(k) else _sanitize_value(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value[:50]]
    if isinstance(value, str):
        return value[:500]
    return value


def _sanitize_body(body: str) -> str:
    """脱敏请求体中的敏感字段; 不是 JSON 就只保留一小段, 并遮掉看起来像凭据的部分"""
    if not body:
        return ""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        # 表单 / 纯文本: 三种东西要遮 —— 长的随机串; JWT (三段, 每段都不够长, 上一条遮不到); 敏感字段的值
        text = re.sub(r"[A-Za-z0-9_\-]{24,}", _MASK, body)
        text = re.sub(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", _MASK, text)
        text = re.sub(
            # 字段名以敏感词结尾即可 (client_secret / refresh_token / X-API-Key ...), 不区分大小写
            r"(?i)([A-Za-z0-9_\-]*(?:password|passwd|pwd|token|secret|api_?key|authorization|credential|cookie))=([^&\s]+)",
            lambda match: "%s=%s" % (match.group(1), _MASK),
            text,
        )
        return text[:MAX_BODY_LOG]
    return json.dumps(_sanitize_value(data), ensure_ascii=False)[:MAX_BODY_LOG]


def _extract_user_id_from_token(auth_header: str) -> tuple:
    """从 Authorization 头提取 user_id 和 username (验签后提取 payload)

    Returns:
        (user_id, username) 或 (None, "anonymous")
    """
    if not auth_header.startswith("Bearer "):
        return None, "anonymous"

    token = auth_header[7:]
    if len(token) < 20:
        return None, "anonymous"

    from app.core.security import decode_token

    payload = decode_token(token)
    if not payload or payload.get("type") != "access":
        return None, "authenticated"

    try:
        return int(payload["sub"]) if payload.get("sub") else None, str(payload.get("username", ""))
    except (KeyError, TypeError, ValueError):
        return None, "authenticated"


async def _write_audit_direct(entry: Dict[str, Any]) -> None:
    """Celery 不可用时: 用应用自己的会话直接写一条审计日志"""
    from app.models.database import AsyncSessionLocal
    from app.models.entities.auth import AuditLog

    async with AsyncSessionLocal() as session:
        session.add(AuditLog(**entry))
        await session.commit()


def _on_background_done(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("audit write failed: %s: %s", type(exc).__name__, exc)


def _try_celery(entry: Dict[str, Any]) -> bool:
    """在线程里跑: 探测 worker 并投递任务 (探测是有阻塞的连接操作)

    必须确认有 worker 在消费: broker 通着但一个 worker 都没有时 (本地开发、worker 挂了的部署),
    任务会在队列里一直躺着, 审计记录等于丢了 —— 这种情况不如直接写库。
    """
    from app.core.task_dispatch import dispatch, workers_alive
    from app.tasks.audit_tasks import write_audit_log

    if not workers_alive():
        return False
    return dispatch(write_audit_log, **entry)


async def _deliver_audit(entry: Dict[str, Any]) -> None:
    """先试 Celery; 不行 (没部署 / broker 掉线 / 没有 worker / 投递失败) 就直接写库"""
    try:
        if await asyncio.get_running_loop().run_in_executor(None, _try_celery, entry):
            _dispatch_state["last_mode"] = "celery"
            _dispatch_state["celery"] += 1
            return
    except Exception as exc:  # Celery 相关模块导入失败、broker 探测失败等
        logger.debug("audit: celery path unavailable, writing directly: %s", exc)

    await _write_audit_direct(entry)
    _dispatch_state["last_mode"] = "db"
    _dispatch_state["db"] += 1


def record_audit(entry: Dict[str, Any]) -> None:
    """把一条审计记录排到后台 (投递 Celery, 或直接写库)。非阻塞, 不占用请求时间。"""
    loop = asyncio.get_running_loop()
    if len(_background_tasks) >= _MAX_DIRECT_WRITES_INFLIGHT:
        _dispatch_state["last_mode"] = "dropped"
        _dispatch_state["dropped"] += 1
        logger.warning("audit: too many pending writes, dropping one audit entry for %s", entry.get("path"))
        return
    task = loop.create_task(_deliver_audit(entry))
    task.add_done_callback(_on_background_done)
    _background_tasks.add(task)


async def wait_for_pending_audit_writes(timeout: float = 5.0) -> None:
    """等后台的审计写入结束 (测试和优雅关闭时用)"""
    pending = [t for t in _background_tasks if not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


class AuditLogMiddleware(BaseHTTPMiddleware):
    """审计日志中间件"""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if is_exempt(path):
            return await call_next(request)

        start_time = time.perf_counter()
        method = request.method
        client_ip = request.client.host if request.client else "unknown"
        user_agent = request.headers.get("User-Agent", "")[:500]

        # 仅对较小的 JSON 请求记录请求体 (避免消费文件 / 大报文)
        request_body = None
        content_length = request.headers.get("content-length", "")
        content_type = request.headers.get("content-type", "")
        if content_length.isdigit() and int(content_length) <= MAX_BODY_SIZE and "application/json" in content_type:
            try:
                raw_body = await request.body()
                if raw_body:
                    request_body = _sanitize_body(raw_body.decode("utf-8", errors="ignore"))

                async def _replay_body() -> dict:
                    return {"type": "http.request", "body": raw_body, "more_body": False}

                request = Request(request.scope, receive=_replay_body)
            except Exception:
                request_body = None

        # 执行请求
        response = await call_next(request)

        duration_ms = int((time.perf_counter() - start_time) * 1000)

        # 从 Authorization 头提取用户信息 (只解析 JWT payload, 不查 DB)
        auth_header = request.headers.get("Authorization", "")
        user_id, username = _extract_user_id_from_token(auth_header)

        try:
            record_audit(
                {
                    "user_id": user_id,
                    "username": username,
                    "method": method,
                    "path": redact_path(path),
                    "status_code": response.status_code,
                    "ip_address": client_ip[:45],
                    "user_agent": user_agent,
                    "request_body": request_body,
                    "response_time_ms": duration_ms,
                }
            )
        except Exception as exc:  # 审计永远不能影响正常请求
            logger.warning("audit recording failed: %s", exc)

        return response
