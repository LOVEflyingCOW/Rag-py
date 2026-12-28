"""时间工具

utcnow(): 当前 UTC 时间, naive (不带时区) —— 和标准库里已经弃用的那个函数行为完全一样, 只是不再触发弃用警告。
数据库里的时间列都是 TIMESTAMP WITHOUT TIME ZONE, 全项目统一存 naive 的 UTC。
"""

from __future__ import annotations

from datetime import UTC, datetime


def utcnow() -> datetime:
    """当前 UTC 时间 (naive)"""
    return datetime.now(UTC).replace(tzinfo=None)


__all__ = ["utcnow"]
