"""客户端真实 IP

只有显式配置了「部署在受信任的反向代理后面」(TRUSTED_PROXY_ENABLED=true) 才会读取
X-Forwarded-For / X-Real-IP, 并且只信任来自 TRUSTED_PROXY_IPS 的连接发来的这些头。

不这样做的话有两种错误:
  - 直接信任转发头: 客户端随便填一个 X-Forwarded-For 就能换一个限流桶
  - 永远不读转发头: 部署在 nginx 后面时所有请求的 IP 都是 nginx 的地址, 全站共用一个匿名限流桶
"""

from __future__ import annotations

from typing import Optional

from app.core.config import settings


UNKNOWN_IP = "unknown"


def get_client_ip(request) -> str:
    """取请求的客户端 IP。取不到时返回 "unknown"。"""
    direct: Optional[str] = request.client.host if request.client else None

    if not settings.TRUSTED_PROXY_ENABLED:
        return direct or UNKNOWN_IP

    trusted = settings.trusted_proxy_ips
    if not direct or direct not in trusted:
        # 不来自受信任的代理: 转发头不可信
        return direct or UNKNOWN_IP

    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        # 格式: <客户端>, <代理1>, <代理2>; 第一个才是原始客户端
        first = forwarded.split(",")[0].strip()
        if first:
            return first

    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()

    return direct or UNKNOWN_IP
