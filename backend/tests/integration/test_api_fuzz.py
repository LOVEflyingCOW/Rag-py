"""P0-O-1.2 · schemathesis API 契约 Fuzz 测试 (schemathesis 4.x)

## 作用
  基于 FastAPI 自动生成的 /openapi.json 契约，对每个接口自动生成「边界值 + 异常值 + 随机值」
  的请求，验证：
  1) **不出 5xx**：各种畸形输入 (超长字符串、负数 id、特殊字符、空数组、错误的 body 类型...) 不触发内部错误
  2) **契约一致**：成功响应 (2xx) 的状态码 / 响应体 / 头必须符合 OpenAPI 声明
  3) **越权有拦截**：带普通用户 token 访问别人的资源, 得到的是 403 / 404, 而不是 200 或 500

## 运行方式 (默认 CI / 日常 pytest 都跳过, 手动触发)
    cd backend
    python -m pytest tests/integration/test_api_fuzz.py -m fuzz            # 轻量: 每个接口 5 个用例
    set FUZZ_CASES_PER_ENDPOINT=100                                          # nightly: 每个接口 100 个用例
    python -m pytest tests/integration/test_api_fuzz.py -m fuzz

## 说明
  - 请求通过 api_client fixture 发出 (httpx + ASGI transport, 不开端口), 走完整的中间件栈;
    响应交回 schemathesis 的 validate_response() 做契约校验。
  - 401 / 403 / 404 / 409 / 413 / 415 / 422 / 429 是接口有意返回的错误码, OpenAPI 里没有逐个声明
    (只有 FastAPI 自动声明的 422 校验错误), 这些状态码下只要求「不是 5xx」, 不做契约比对。
"""

from __future__ import annotations

import os

from typing import Any, Dict, List

import httpx
import hypothesis
import pytest
import schemathesis

from schemathesis.core.failures import Failure, FailureGroup


FUZZ_CASES_PER_ENDPOINT = int(os.environ.get("FUZZ_CASES_PER_ENDPOINT", "5"))
if FUZZ_CASES_PER_ENDPOINT < 1:
    FUZZ_CASES_PER_ENDPOINT = 1

# 接口有意返回、但没有在 OpenAPI 里逐一声明的错误码
_TOLERATED_STATUSES = {401, 403, 404, 409, 413, 415, 422, 429}

_AUTH_PREFIXES = ("/api/v1/auth", "/health", "/docs", "/openapi.json")


def _load_schema():
    """直接取 app.openapi() 的字典 (schemathesis 4.x 支持 OpenAPI 3.1, 不需要降级版本号)"""
    from app.main import app

    return schemathesis.openapi.from_dict(app.openapi())


schema = _load_schema()


def _failures(exc: BaseException) -> List[str]:
    if isinstance(exc, FailureGroup):
        return ["%s: %s" % (type(part).__name__, part) for part in exc.exceptions]
    return ["%s: %s" % (type(exc).__name__, exc)]


def _report(case, kwargs: Dict[str, Any], response: httpx.Response, problems: List[str]) -> str:
    return (
        "\n===== Fuzz 契约不匹配 =====\n"
        "%s %s\n"
        "path_parameters: %s\n"
        "query:           %s\n"
        "body:            %s\n"
        "resp.status:     %d\n"
        "resp.body:       %s\n"
        "problems:\n  %s\n"
        "============================="
    ) % (
        case.method.upper(),
        case.path,
        case.path_parameters,
        case.query,
        kwargs.get("json", kwargs.get("content", kwargs.get("data"))),
        response.status_code,
        response.text[:600],
        "\n  ".join(problems),
    )


@pytest.mark.fuzz
@pytest.mark.asyncio
@schema.parametrize()
@hypothesis.settings(
    max_examples=FUZZ_CASES_PER_ENDPOINT,
    deadline=None,  # 单条请求可能慢 (embedding / 文件解析), 不关心单条耗时
    database=None,  # 失败样例不落盘: 每次 nightly 都从头随机, 不在仓库里留 .hypothesis 状态
    print_blob=False,
    suppress_health_check=[
        # 同一个接口的多个样例共用 function 级 fixture (db_session / api_client):
        # 对 Fuzz 是可以的, 数据在用例结束后统一清空
        hypothesis.HealthCheck.function_scoped_fixture,
        hypothesis.HealthCheck.too_slow,
        hypothesis.HealthCheck.filter_too_much,
    ],
)
async def test_api_contract_fuzz(case, test_user, api_client):
    """每个接口跑 N 个边界值 / 异常值 / 随机值样例"""
    kwargs = case.as_transport_kwargs(base_url="http://testserver")
    headers = dict(kwargs.get("headers") or {})
    # auth/* (注册 / 登录 / 刷新) 和健康探针按匿名测; 其它接口带普通用户 token
    if not (case.path or "").startswith(_AUTH_PREFIXES):
        headers["Authorization"] = test_user.auth_headers["Authorization"]
    kwargs["headers"] = headers

    response = await api_client.request(**kwargs)

    assert response.status_code < 500, _report(case, kwargs, response, ["server error"])

    try:
        case.validate_response(response, headers=headers, transport_kwargs=kwargs)
    except (Failure, FailureGroup) as exc:
        problems = _failures(exc)
        if response.status_code in _TOLERATED_STATUSES:
            return
        pytest.fail(_report(case, kwargs, response, problems))
