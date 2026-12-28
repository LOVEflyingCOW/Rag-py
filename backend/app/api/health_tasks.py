"""后台状态探测: Celery worker 数量、broker 是否可达、卡在处理中的文档数

探测是有阻塞的操作 (连 broker、查数据库), 所以不在健康检查的请求里做, 而是由一个后台任务
每隔 PROBE_INTERVAL 秒跑一次, 把结果放在快照里。健康检查和指标只读快照。
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time

from typing import Any, Dict, Optional

from app.core.logging import logger
from app.core.metrics import record_document_processed, set_celery_status, set_queue_backlog, set_stuck_documents


PROBE_INTERVAL = 30.0

_snapshot: Dict[str, Any] = {
    "status": "unknown",  # ok | no_workers | queues_uncovered | broker_down | unknown
    "workers": 0,
    "broker_up": False,
    "missing_queues": (),  # 在线的 worker 没有消费的那些队列
    "queue_backlog": {},  # 每个队列里积压的任务数
    "stuck_documents": None,
    "checked_at": 0.0,
}
_probe_task: Optional[asyncio.Task] = None
_probe_lock = threading.Lock()


def celery_snapshot() -> Dict[str, Any]:
    """最近一次探测的结果 (只读拷贝)"""
    return dict(_snapshot)


def record_document_status(status: str) -> None:
    """文档处理结束时调用 (ingestion 之外的地方也可以用), 同时更新指标"""
    with contextlib.suppress(Exception):
        record_document_processed(status)


def _probe_blocking() -> Dict[str, Any]:
    """在线程里跑: 探 broker / worker / 队列、数一下卡住的文档"""

    result: Dict[str, Any] = {
        "workers": 0,
        "broker_up": False,
        "missing_queues": (),
        "queue_backlog": {},
        "stuck_documents": None,
    }

    try:
        from app.core.task_dispatch import probe_workers, queue_backlogs

        result.update(probe_workers())
        # 积压: 有 worker 但处理不过来 (或 worker 刚好不消费某个队列) 时, 这里会一直涨
        if result["broker_up"]:
            result["queue_backlog"] = queue_backlogs()
    except Exception as exc:
        logger.debug("celery probe failed: %s: %s", type(exc).__name__, exc)

    try:
        from app.models.database import SessionLocal
        from app.services.ingestion import find_stuck_documents

        with SessionLocal() as db:
            result["stuck_documents"] = len(find_stuck_documents(db))
    except Exception as exc:
        logger.debug("stuck-document probe failed: %s: %s", type(exc).__name__, exc)

    return result


async def _probe_once() -> None:
    try:
        probed = await asyncio.to_thread(_probe_blocking)
    except Exception as exc:  # 探测本身出错不影响任何请求
        logger.debug("background probe error: %s: %s", type(exc).__name__, exc)
        return

    missing_queues = tuple(probed.get("missing_queues") or ())
    if not probed["broker_up"]:
        status = "broker_down"
    elif probed["workers"] == 0:
        status = "no_workers"
    elif missing_queues:
        # worker 在, 但没把需要的队列都消费掉: 路由到这些队列的任务没人处理
        status = "queues_uncovered"
    else:
        status = "ok"

    _snapshot.update(
        {
            "status": status,
            "workers": probed["workers"],
            "broker_up": probed["broker_up"],
            "missing_queues": missing_queues,
            "queue_backlog": dict(probed.get("queue_backlog") or {}),
            "stuck_documents": probed["stuck_documents"],
            "checked_at": time.time(),
        }
    )
    with contextlib.suppress(Exception):
        set_celery_status(probed["workers"], probed["broker_up"])
        set_queue_backlog(probed.get("queue_backlog") or {})
        if probed["stuck_documents"] is not None:
            set_stuck_documents(probed["stuck_documents"])


async def _probe_loop() -> None:
    while True:
        await _probe_once()
        await asyncio.sleep(PROBE_INTERVAL)


async def start_background_probe() -> None:
    """应用启动时调用"""
    global _probe_task
    with _probe_lock:
        if _probe_task is not None and not _probe_task.done():
            return
        _probe_task = asyncio.get_running_loop().create_task(_probe_loop())
    logger.info("background status probe started (every %.0fs)", PROBE_INTERVAL)


async def stop_background_probe() -> None:
    """应用关闭时调用"""
    global _probe_task
    task = _probe_task
    _probe_task = None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


__all__ = [
    "celery_snapshot",
    "record_document_status",
    "start_background_probe",
    "stop_background_probe",
    "PROBE_INTERVAL",
]
