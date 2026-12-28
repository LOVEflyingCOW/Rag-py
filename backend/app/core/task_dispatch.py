"""Celery 任务投递 + 熔断 + worker 探测

broker (Redis) 掉线时, 每次投递都会去等连接超时 —— 以前审计日志每个请求投递一次,
Redis 一掉线, 每个请求都要多等好几秒。这里做三件事:
  1. 可用性判断带缓存 (探测一次, PROBE_TTL 秒内直接复用结果)
  2. 投递失败后打开熔断 CELERY_CIRCUIT_OPEN_SECONDS 秒, 期间不投递, 调用方直接走本地兜底
  3. 投递前确认「有 worker, 并且它把需要的队列都消费了」—— 任务路由到 audit / document 队列,
     一个只消费默认队列的 worker 对这些任务来说等于不存在 (任务会在队列里一直躺着)。
     审计日志 / 大文档处理都靠 workers_alive() 决定「投队列」还是「就地兜底」。

用法:
    from app.core.task_dispatch import dispatch, workers_alive
    if workers_alive() and dispatch(write_audit_log, user_id=1, path="/x"): ...   # 已入队
    else: ...                                                                # 没入队, 走兜底
"""

from __future__ import annotations

import threading
import time

from typing import Any, Callable, Dict

from app.core.config import settings
from app.core.logging import logger


# 探测结果的有效期 (秒)
PROBE_TTL = 30.0
# 探测连接的超时 (秒)
PROBE_TIMEOUT = 2.0

_state: Dict[str, Any] = {
    "available": None,  # 上次探测 broker 的结果
    "checked_at": 0.0,  # 上次探测时间 (monotonic)
    "failed_at": 0.0,  # 上次投递失败时间 (monotonic); 熔断依据
    "probe": None,  # 上次 worker 探测的结果
    "probed_at": 0.0,
}
_lock = threading.Lock()


def reset() -> None:
    """清空缓存和熔断状态 (测试用)"""
    with _lock:
        _state["available"] = None
        _state["checked_at"] = 0.0
        _state["failed_at"] = 0.0
        _state["probe"] = None
        _state["probed_at"] = 0.0


def _circuit_open(now: float) -> bool:
    open_seconds = max(0, int(settings.CELERY_CIRCUIT_OPEN_SECONDS))
    return _state["failed_at"] > 0 and (now - _state["failed_at"]) < open_seconds


def _probe() -> bool:
    """真的去连一下 broker"""
    connection = None
    try:
        from app.core.celery_app import celery_app

        connection = celery_app.connection_for_read()
        connection.ensure_connection(timeout=PROBE_TIMEOUT)
        return True
    except Exception as exc:
        logger.warning("Celery broker unavailable: %s: %s", type(exc).__name__, str(exc)[:200])
        return False
    finally:
        try:
            if connection is not None:
                connection.release()
        except Exception:
            pass


def celery_available() -> bool:
    """Celery 当前能不能投递任务 (带缓存; 熔断打开期间直接返回 False)"""
    now = time.monotonic()
    with _lock:
        if _circuit_open(now):
            return False
        if _state["available"] is not None and (now - _state["checked_at"]) < PROBE_TTL:
            return _state["available"]

    available = _probe()
    now = time.monotonic()
    with _lock:
        _state["available"] = available
        _state["checked_at"] = now
        if not available:
            _state["failed_at"] = now
    return available


def record_failure() -> None:
    """一次投递失败了: 打开熔断"""
    with _lock:
        _state["available"] = False
        _state["failed_at"] = time.monotonic()


def _required_queues() -> tuple:
    from app.core.celery_app import WORKER_QUEUES

    return tuple(WORKER_QUEUES)


def _query_workers() -> Dict[str, Any]:
    """真的去问一遍 worker (阻塞, 最长约 2 秒)"""
    from app.core.celery_app import celery_app

    result: Dict[str, Any] = {"broker_up": True, "workers": 0, "missing_queues": _required_queues()}
    inspector = celery_app.control.inspect(timeout=1)
    workers = inspector.ping() or {}
    result["workers"] = len(workers)
    if not workers:
        return result

    consumed: set = set()
    for queues in (inspector.active_queues() or {}).values():
        consumed.update(queue.get("name") for queue in (queues or []) if queue.get("name"))
    result["missing_queues"] = tuple(name for name in _required_queues() if name not in consumed)
    return result


def probe_workers() -> Dict[str, Any]:
    """worker 在不在、有没有把需要的队列都消费了 (结果缓存 PROBE_TTL 秒)

    Returns:
        {"broker_up": bool, "workers": int, "missing_queues": tuple[str, ...]}
        broker 连不上时 workers 为 0、missing_queues 是全部需要的队列。
    """
    now = time.monotonic()
    with _lock:
        cached = _state["probe"]
        if cached is not None and (now - _state["probed_at"]) < PROBE_TTL:
            return dict(cached)

    result: Dict[str, Any] = {"broker_up": False, "workers": 0, "missing_queues": _required_queues()}
    if celery_available():
        try:
            result = _query_workers()
        except Exception as exc:
            logger.warning("Celery worker probe failed: %s: %s", type(exc).__name__, str(exc)[:200])

    with _lock:
        _state["probe"] = result
        _state["probed_at"] = time.monotonic()
    return dict(result)


def workers_alive() -> bool:
    """有 worker 在消费, 并且它消费了应用需要的每一个队列。

    只回答「进程在不在」是不够的: 一个没消费 audit / document 队列的 worker 不会处理这些任务。
    """
    probe = probe_workers()
    return probe["workers"] > 0 and not probe["missing_queues"]


def queue_backlogs() -> Dict[str, int]:
    """每个队列里积压了多少任务 (直接问 broker; 阻塞, 只由后台探测调用, 供指标和健康检查用)。

    Redis transport 下队列就是同名的 list。读不到 (broker 不通 / 不是 Redis) 时返回空字典。
    """
    from app.core.celery_app import WORKER_QUEUES, celery_app

    backlogs: Dict[str, int] = {}
    connection = None
    try:
        connection = celery_app.connection_for_read()
        connection.ensure_connection()
        client = getattr(connection.channel(), "client", None)
        if client is None:
            return {}
        for name in WORKER_QUEUES:
            backlogs[name] = int(client.llen(name))
    except Exception as exc:
        logger.debug("celery queue backlog probe failed: %s: %s", type(exc).__name__, str(exc)[:200])
        return {}
    finally:
        try:
            if connection is not None:
                connection.release()
        except Exception:
            pass
    return backlogs


def dispatch(task: Callable, *args: Any, **kwargs: Any) -> bool:
    """把任务投递到 Celery。成功入队返回 True; 不可用或失败返回 False (调用方走本地兜底)。"""
    if not celery_available():
        return False
    try:
        task.apply_async(args=args, kwargs=kwargs)
        return True
    except Exception as exc:
        logger.warning("Celery dispatch failed for %s: %s: %s", getattr(task, "name", task), type(exc).__name__, exc)
        record_failure()
        return False


__all__ = [
    "dispatch",
    "celery_available",
    "probe_workers",
    "queue_backlogs",
    "workers_alive",
    "record_failure",
    "reset",
]
