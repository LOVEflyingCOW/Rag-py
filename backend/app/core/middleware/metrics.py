"""Prometheus 指标中间件 — 自动采集 HTTP 请求指标

每个请求记录:
- 请求计数 (method, 路由模板, status)
- 请求延迟 (method, 路由模板)

标签用的是路由模板 (/api/v1/knowledge-bases/{kb_id}), 不是原始路径:
  - 原始路径里的 id 各不相同, 会把标签基数撑爆
  - 原始路径里可能有机密 (webhook 令牌), 不能进指标
"""

from __future__ import annotations

import re
import time

from starlette.middleware.base import BaseHTTPMiddleware

from app.core.metrics import is_metrics_enabled, record_http_request


_DIGITS_RE = re.compile(r"^\d+$")
_HEX_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{20,}$")
# 这些段之后的一格是机密
_SECRET_AFTER = {"webhook", "token", "tokens"}


def route_template(request) -> str:
    """这个请求对应的路由模板; 没匹配到路由时把数字段和高熵串归一化"""
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if template:
        return template

    path = request.url.path
    segments = path.split("/")
    normalized = []
    previous = ""
    for segment in segments:
        if _DIGITS_RE.match(segment):
            normalized.append("{id}")
        elif previous in _SECRET_AFTER and segment or _HEX_TOKEN_RE.fullmatch(segment):
            normalized.append("***")
        else:
            normalized.append(segment)
        previous = segment
    return "/".join(normalized)


class MetricsMiddleware(BaseHTTPMiddleware):
    """Prometheus 指标采集中间件"""

    async def dispatch(self, request, call_next):
        if not is_metrics_enabled():
            return await call_next(request)

        # 跳过 /metrics 自身 (抓取非常频繁, 没必要统计)
        if request.url.path == "/metrics" or request.url.path.endswith("/health/metrics"):
            return await call_next(request)

        started = time.perf_counter()
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception:
            # 请求异常, 记录 500
            record_http_request(request.method, route_template(request), 500, time.perf_counter() - started)
            raise

        record_http_request(request.method, route_template(request), status, time.perf_counter() - started)
        return response
