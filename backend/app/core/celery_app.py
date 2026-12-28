"""Celery 应用配置 — 后台任务异步处理

Broker: Redis (db 1)
Result Backend: Redis (db 2)

任务模块 (自动发现):
  - app.tasks.audit_tasks: 审计日志异步写入 DB
  - app.tasks.document_tasks: 文档向量化异步处理

队列 (task_queues 里声明了, 不带 -Q 启动的 worker 会把它们全部消费):
  default   没有专门路由的任务
  audit     审计日志
  document  文档处理

启动 Worker (Windows):
  celery -A app.core.celery_app worker --loglevel=info --pool=solo

启动 Worker (Linux/Mac):
  celery -A app.core.celery_app worker --loglevel=info

worker 在不在、有没有把这几个队列都消费掉, 由 app.core.task_dispatch.probe_workers() 探测;
少消费任何一个队列 (比如启动时只写了 -Q document), 就绪检查都会报出来。
"""

from __future__ import annotations

from celery import Celery
from celery.schedules import crontab
from kombu import Queue

from app.core.config import settings
from app.core.logging import logger


# 应用用到的全部队列 (顺序也是健康检查 / 日志里的显示顺序)
WORKER_QUEUES = ("default", "audit", "document")

# kombu 的 Redis 连接参数 (broker 和结果后端共用): 默认的 redis-py 客户端没有网络超时
REDIS_TRANSPORT_OPTIONS = {
    "socket_connect_timeout": 3,
    "socket_timeout": 5,
    "retry_on_timeout": True,
    "health_check_interval": 30,
}

# 创建 Celery 应用
celery_app = Celery(
    "rag_system",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.tasks.audit_tasks",
        "app.tasks.document_tasks",
    ],
)

# Celery 配置
celery_app.conf.update(
    # 序列化
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # 时区
    timezone="Asia/Shanghai",
    enable_utc=True,
    # 任务超时
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT,
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
    # Worker 配置
    worker_prefetch_multiplier=settings.CELERY_WORKER_PREFETCH_MULTIPLIER,
    worker_max_tasks_per_child=settings.CELERY_WORKER_MAX_TASKS_PER_CHILD,
    # 任务路由
    task_routes={
        "app.tasks.audit_tasks.write_audit_log": {"queue": "audit"},
        "app.tasks.audit_tasks.cleanup_old_audit_logs": {"queue": "audit"},
        "app.tasks.document_tasks.process_document": {"queue": "document"},
        "app.tasks.document_tasks.requeue_stuck_documents": {"queue": "document"},
    },
    # 声明了 task_queues, worker 默认就消费这里的每一个队列。
    # 不声明的话 worker 只消费 celery 默认的 "celery" 队列 —— 而上面路由到 audit / document 的任务
    # 没有任何人消费, 会一直躺在 Redis 里 (worker 看起来是健康的, 审计和大文档却静默丢失)。
    task_queues=tuple(Queue(name, routing_key=name) for name in WORKER_QUEUES),
    # 默认队列
    task_default_queue="default",
    # 结果过期时间 (1 小时)
    result_expires=3600,
    # 任务失败重试
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # broker 连不上时不要长时间等待 (投递前的可用性探测在 app.core.task_dispatch 里)
    broker_connection_timeout=5,
    broker_connection_max_retries=2,
    # 和 Redis 的每一次网络往返都有超时: broker 挂起时 worker / 投递不会无限等
    broker_transport_options=REDIS_TRANSPORT_OPTIONS,
    result_backend_transport_options=REDIS_TRANSPORT_OPTIONS,
)

# 定时任务 (Beat)
celery_app.conf.beat_schedule = {
    # 每天凌晨 3 点清理过期的审计日志
    "cleanup-old-audit-logs": {
        "task": "app.tasks.audit_tasks.cleanup_old_audit_logs",
        "schedule": crontab(hour=3, minute=0),
    },
    # 每 10 分钟: 把处理中断、一直停在 processing 的文档重新处理
    "requeue-stuck-documents": {
        "task": "app.tasks.document_tasks.requeue_stuck_documents",
        "schedule": 600.0,
    },
}


@celery_app.task(bind=True)
def debug_task(self):
    """Celery 连通性测试任务"""
    logger.info("Celery debug task called: %s", self.request.id)
    return {"status": "ok", "message": "Celery is working"}


# 初始化日志
logger.info(
    "Celery configured: broker=%s, backend=%s",
    settings.CELERY_BROKER_URL,
    settings.CELERY_RESULT_BACKEND,
)
