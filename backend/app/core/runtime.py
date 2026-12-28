"""进程内运行时状态的重置入口

限流窗口、令牌黑名单、登录失败计数、OAuth state、索引缓存这些都存在进程内存里 (Redis 不可用时的降级,
或者本身就是进程级缓存)。测试需要在每个用例之间把它们清空, 否则前一个用例的限流计数
会让下一个用例莫名其妙地 429。

这里只做「按名字找到并清空」, 各模块仍然自己持有自己的状态。
"""

from __future__ import annotations

from typing import Callable, List


_RESETTERS: List[Callable[[], None]] = []


def _clear_attr(module_name: str, attr: str, *path: str) -> Callable[[], None]:
    """返回一个清空 `module.attr.path...` 的函数; 模块或属性不存在时静默跳过。"""

    def _clear() -> None:
        try:
            import importlib

            target = getattr(importlib.import_module(module_name), attr)
            for part in path:
                target = getattr(target, part)
            target.clear()
        except Exception:
            pass

    return _clear


def _call(module_name: str, func_name: str) -> Callable[[], None]:
    """返回一个调用 `module.func()` 的函数; 不存在时静默跳过。"""

    def _run() -> None:
        try:
            import importlib

            getattr(importlib.import_module(module_name), func_name)()
        except Exception:
            pass

    return _run


# 各模块里的进程内状态。新增带内存状态的模块时在这里登记一行。
_RESETTERS = [
    _clear_attr("app.core.security", "_blacklist"),  # access token 内存黑名单
    _clear_attr("app.core.security", "_login_failures"),  # 登录失败计数
    _clear_attr("app.core.middleware.rate_limit", "_memory_limiter", "_windows"),  # 内存限流窗口
    _clear_attr("app.api.v1.oauth", "_auth_state"),  # OAuth state (内存降级)
    _clear_attr("app.services.vector_index", "_cache"),  # 进程内向量缓存
    _clear_attr("app.services.retrieval_service", "_keyword_cache"),  # BM25 索引缓存
    _call("app.core.task_dispatch", "reset"),  # Celery 探测缓存 / 熔断状态
    _call("app.processors.embedding.embedding_service", "reset_embedding_service"),  # 单例 (带配置缓存)
    _call("app.processors.llm.llm_service", "reset_llm_service"),
]


def register_resetter(fn: Callable[[], None]) -> None:
    """给新模块登记自己的重置函数"""
    _RESETTERS.append(fn)


def reset_in_memory_state() -> None:
    """清空本进程的全部运行时状态 (测试用例之间调用)"""
    for fn in _RESETTERS:
        fn()
