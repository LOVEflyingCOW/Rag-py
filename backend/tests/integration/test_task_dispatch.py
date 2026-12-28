"""worker 探测: 「有 worker 进程」不等于「任务会有人处理」

任务被路由到 audit / document 队列。worker 启动时如果没有消费这些队列 (老版本的 compose 里靠手写 --queues),
进程看起来是健康的, 审计日志和大文档却会在队列里一直躺着。这里锁住三件事:
  1. worker 默认消费的队列 == 任务路由用到的全部队列
  2. workers_alive() 只在「有 worker 且需要的队列都被消费」时为 True
  3. 探测结果有缓存, 不会每次投递都去问一遍 broker
"""

from __future__ import annotations

from app.core import task_dispatch
from app.core.celery_app import WORKER_QUEUES, celery_app


class _FakeInspector:
    def __init__(self, ping_result, queues_by_worker):
        self.ping_result = ping_result
        self.queues_by_worker = queues_by_worker
        self.ping_calls = 0
        self.active_queues_calls = 0

    def ping(self):
        self.ping_calls += 1
        return self.ping_result

    def active_queues(self):
        self.active_queues_calls += 1
        return self.queues_by_worker


def _install(monkeypatch, *, broker_up=True, workers=(("celery@host", ("default", "audit", "document")),)):
    inspector = _FakeInspector(
        {name: "ok" for name, _ in workers} if workers else None,
        {name: [{"name": queue} for queue in queues] for name, queues in workers},
    )
    monkeypatch.setattr(task_dispatch, "celery_available", lambda: broker_up)
    monkeypatch.setattr(celery_app.control, "inspect", lambda timeout=None: inspector)
    task_dispatch.reset()
    return inspector


class TestQueueConfiguration:
    def test_worker_default_queues_cover_every_routed_queue(self):
        routed = {route["queue"] for route in celery_app.conf.task_routes.values()}
        routed.add(celery_app.conf.task_default_queue)
        assert set(WORKER_QUEUES) == routed
        # 不带 -Q 启动的 worker 消费的就是 app.amqp.queues 里的这些
        assert set(celery_app.amqp.queues) == set(WORKER_QUEUES)

    def test_audit_and_document_tasks_are_not_on_the_celery_default_queue(self):
        # celery 自带的默认队列叫 "celery"; 我们的任务一个都不该落在那里
        assert "celery" not in WORKER_QUEUES
        for route in celery_app.conf.task_routes.values():
            assert route["queue"] in WORKER_QUEUES


class TestWorkersAlive:
    def test_true_when_every_queue_is_consumed(self, monkeypatch):
        _install(monkeypatch)
        assert task_dispatch.workers_alive() is True
        assert task_dispatch.probe_workers() == {"broker_up": True, "workers": 1, "missing_queues": ()}

    def test_false_when_broker_is_down(self, monkeypatch):
        inspector = _install(monkeypatch, broker_up=False)
        assert task_dispatch.workers_alive() is False
        probe = task_dispatch.probe_workers()
        assert probe == {"broker_up": False, "workers": 0, "missing_queues": WORKER_QUEUES}
        assert inspector.ping_calls == 0  # broker 都不通, 不去问 worker

    def test_false_when_no_worker_responds(self, monkeypatch):
        _install(monkeypatch, workers=())
        assert task_dispatch.workers_alive() is False
        assert task_dispatch.probe_workers()["workers"] == 0

    def test_false_when_a_worker_ignores_a_required_queue(self, monkeypatch):
        # 只消费 default 的 worker: 审计 / 文档任务没人处理
        _install(monkeypatch, workers=(("celery@host", ("default",)),))
        assert task_dispatch.workers_alive() is False
        assert task_dispatch.probe_workers()["missing_queues"] == ("audit", "document")

    def test_queues_may_be_split_across_workers(self, monkeypatch):
        # 两个 worker 各消费一部分, 合起来覆盖了全部队列也算可用
        _install(monkeypatch, workers=(("a", ("default",)), ("b", ("audit", "document"))))
        assert task_dispatch.workers_alive() is True

    def test_probe_failure_is_reported_as_no_workers(self, monkeypatch):
        def _explode(timeout=None):
            raise RuntimeError("broker reset")

        monkeypatch.setattr(task_dispatch, "celery_available", lambda: True)
        monkeypatch.setattr(celery_app.control, "inspect", _explode)
        task_dispatch.reset()
        assert task_dispatch.workers_alive() is False

    def test_result_is_cached_until_reset(self, monkeypatch):
        inspector = _install(monkeypatch, workers=(("celery@host", ("default",)),))
        assert task_dispatch.workers_alive() is False
        assert task_dispatch.workers_alive() is False
        assert inspector.ping_calls == 1

        task_dispatch.reset()
        # 缓存清掉之后, 现在把队列补全的 worker 能被看到
        inspector.queues_by_worker["celery@host"] = [{"name": queue} for queue in WORKER_QUEUES]
        assert task_dispatch.workers_alive() is True
        assert inspector.ping_calls == 2


def test_dispatch_does_not_touch_the_broker_when_unavailable(monkeypatch):
    calls = []

    class _Task:
        name = "app.tasks.audit_tasks.write_audit_log"

        def apply_async(self, args=None, kwargs=None):
            calls.append((args, kwargs))

    monkeypatch.setattr(task_dispatch, "celery_available", lambda: False)
    assert task_dispatch.dispatch(_Task(), user_id=1) is False
    assert calls == []


def test_record_failure_opens_the_circuit(monkeypatch):
    task_dispatch.reset()
    monkeypatch.setattr(task_dispatch, "_probe", lambda: True)
    assert task_dispatch.celery_available() is True
    task_dispatch.record_failure()
    # 熔断打开: 不再去探测, 直接报告不可用
    assert task_dispatch.celery_available() is False
    task_dispatch.reset()
