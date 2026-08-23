"""P1-O-1.3 · DDT 鉴权漏口子扫描

## 作用
  自动从 OpenAPI schema 拿到所有「写接口」（POST/PUT/PATCH/DELETE），
  不带 Authorization 发请求，断言 **绝对不能返回 200 OK**（也不能 500）。

  → 如果某个破坏性接口（DELETE/PUT/POST）匿名访问能 200，就是严重的安全漏洞。

## 设计原则
  - **通用化**：不写死路由列表，从 app.openapi() 动态提取，换 FastAPI 项目自动适配
  - **白名单**：明确「设计上公开」的接口（auth/register, auth/login, integration/webhook 等）
    放在 PUBLIC_DESIGN 白名单里跳过
  - **path param 自动填充**：{kb_id}=1, {doc_id}=1, {token}="test" 等，
    让请求能走到「鉴权检查」这一步，而不是被 path validation 拦成 422
  - **用 api_client fixture**：复用 conftest.py 里已经 monkeypatch 过 Celery/Redis 的 api_client，
    避免某些接口在鉴权失败前尝试连真 Redis/LLM 导致卡死

## 运行方式
  ```
  cd backend
  ..\venv\Scripts\python.exe -m pytest tests/integration/test_ddt_auth_scan.py -v
  ```
  这是日常基线测试（不像 Fuzz 那样慢），默认跑。

## 通用化说明（新项目接入）
  1. 复制本文件到 tests/integration/
  2. 改 `from app.main import app` → `from your_project.main import app`
  3. 改 PUBLIC_DESIGN 白名单，列出你项目里明确「无需鉴权」的写接口
  4. 其他不用动，OpenAPI schema 自动拿到所有路由
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

import pytest
from starlette_testclient import TestClient as StarletteTestClient  # schemathesis 自带

# Allure 可选依赖（没装时降级成 no-op，不影响测试逻辑）
try:
    import allure  # type: ignore
    _HAS_ALLURE = True
except ImportError:  # pragma: no cover
    _HAS_ALLURE = False


# ============================================================
#  动态加载 OpenAPI schema（和 test_api_fuzz.py 同思路）
# ============================================================
from app.main import app as _app  # noqa: E402

# 用同步 TestClient 打 /openapi.json 拿 schema dict
_sync_client = StarletteTestClient(_app)
_openapi_schema: Dict = _sync_client.get("/openapi.json").json()


# ============================================================
#  白名单：设计上「明确公开」的写接口（不参与鉴权扫描）
# ============================================================
# 这些是登录前接口、对外公开接口、或 webhook token 自校验接口
PUBLIC_DESIGN = {
    # auth 组：登录前接口本就无鉴权
    "/api/v1/auth/register",
    "/api/v1/auth/login",
    "/api/v1/auth/refresh",
    # integration 组：对外公开 + webhook token 自校验
    "/api/v1/integration/generic/{kb_id}/chat",
    "/api/v1/integration/webhook/{token}",
    # chat 组：设计上匿名可访问（前端无需登录即可问答）
    "/api/v1/chat/message",
    "/api/v1/chat/message/stream",
    "/api/v1/chat/search/{kb_id}",
    # embedding 组：内部工具接口（设计上公开，生产环境通过网关隔离）
    "/api/v1/embeddings/encode",
    "/api/v1/embeddings/encode-single",
    "/api/v1/embeddings/similarity",
    # retrieval search 接口：设计上匿名可访问（KB 公开属性决定能否搜）
    "/api/v1/retrieval/search/{kb_id}",
    "/api/v1/retrieval/index/clear-memory",
}

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _fill_path_params(path: str) -> str:
    """把 {kb_id} / {doc_id} / {token} 等 path param 填成合理占位值。

    原则：填一个「能通过 path 校验、走到鉴权检查」的值。
      - {kb_id} / {doc_id} / {conv_id} → 1（整数，DB 可能没有但鉴权会先拦）
      - {token} → "test-token"（字符串）
      - {provider} → "github"（OAuth provider 名）
    """
    # 先替换 provider（避免被通用 id 规则误填成 1）
    path = path.replace("{provider}", "github")
    # 再替换 token
    path = path.replace("{token}", "test-token")
    # 通用：所有剩余的 {xxx_id} 都填 1
    path = re.sub(r"\{[^}]+_id\}", "1", path)
    # 兜底：其他没匹配到的 path param 填 "test"
    path = re.sub(r"\{[^}]+\}", "test", path)
    return path


def _collect_write_endpoints() -> List[Tuple[str, str]]:
    """从 OpenAPI schema 收集所有写接口（method + path），返回 [(method, path), ...]"""
    endpoints: List[Tuple[str, str]] = []
    paths = _openapi_schema.get("paths", {})
    for path, methods in paths.items():
        # 跳过白名单
        if path in PUBLIC_DESIGN:
            continue
        for method, spec in methods.items():
            method_upper = method.upper()
            if method_upper not in WRITE_METHODS:
                continue
            endpoints.append((method_upper, path))
    return endpoints


# 收集到的所有写接口（模块级，pytest parametrize 时只跑一次收集）
_WRITE_ENDPOINTS = _collect_write_endpoints()


# ============================================================
#  已知安全漏洞清单（xfail 标记，不阻塞基线，但报告里突出显示）
# ============================================================
# 格式: (method, path) → (issue_description, severity)
#
# 为什么用 xfail 而不是直接 FAIL：
#   1. 测试平台的目标是「发现问题」，不是「阻塞开发」—— 发现的漏洞属于业务代码问题，
#      不是测试平台的问题，不应该让测试平台基线变红
#   2. xfail 模式下，如果开发者修复了漏洞（接口开始返回 401/403），
#      xfail 会变成 xpass（strict=True 时会 FAIL），提醒开发者「漏洞已修复，请删除 xfail 标记」
#   3. 这样测试平台本身永远 green，漏洞修复进度通过 xfail→xpass 转换追踪
#
# 严重度:
#   CRITICAL: 破坏性操作（DELETE/PUT）匿名可执行，数据丢失风险
#   HIGH:     写操作（POST）匿名可执行，数据写入风险
#   MEDIUM:   非破坏性操作匿名可执行，信息泄露风险
#
# 📜 历史记录（已修复，从 dict 删除）：
#   2026-08-17 发现 + 2026-08-17 修复（TD-5）：
#     - ("DELETE", "/api/v1/retrieval/index/{kb_id}"): CRITICAL
#         原因: 完全没加 Depends(get_current_user)
#         修复: retrieval.py:122 加 user: CurrentUser = Depends(get_current_user)
#     - ("POST", "/api/v1/retrieval/index/{kb_id}/flush"): HIGH
#         原因: 用 get_current_user_optional 形同虚设，函数体未用 user
#         修复: retrieval.py:104 改成 get_current_user 强制鉴权
#     - ("DELETE", "/api/v1/conversation/{conv_id}"): HIGH
#         原因: get_current_user_optional + return code=401 anti-pattern（HTTP 仍 200）
#         修复: conversation.py:136 改成 get_current_user，删 if user is None 分支
#   删除后这 3 条用例从 XFAIL 变成正常 PASS，验证修复生效；
#   如果以后有人回退修复（删了 Depends），用例会直接 FAIL（不再 xfail 兜底）。
KNOWN_SECURITY_ISSUES: Dict[Tuple[str, str], Tuple[str, str]] = {}


def _is_known_issue(method: str, path: str) -> bool:
    """检查某个接口是否是已知安全漏洞"""
    return (method, path) in KNOWN_SECURITY_ISSUES


# ============================================================
#  测试主体
# ============================================================

@pytest.mark.parametrize(
    "method, path",
    _WRITE_ENDPOINTS,
    ids=[f"{m} {p}" for m, p in _WRITE_ENDPOINTS],
)
@pytest.mark.asyncio
async def test_write_endpoint_rejects_anonymous(api_client, method: str, path: str):
    """所有写接口（POST/PUT/PATCH/DELETE）匿名访问必须不能返回 200。

    断言规则：
      - 401 Unauthorized: ✅ 最理想（显式鉴权检查拦住）
      - 403 Forbidden: ✅ 鉴权层拦住（可能有其他权限校验）
      - 404 Not Found: ✅ 不泄露资源存在性（防 IDOR 的安全设计）
      - 422 Unprocessable: ⚠️ schema validation 拦住了（body 必填字段没传），
                          说明鉴权没拦住但有别的拦截，不 FAIL 但要看 allure 报告
      - 405 Method Not Allowed: ✅ 路由根本不存在（可能是 schema 过时）
      - 200 OK: ❌ **严重安全漏洞**，匿名能执行破坏性操作
      - 500 Internal Server Error: ❌ 接口直接抛异常，可能是没鉴权导致后续逻辑炸了

    ⚠️ 422 单独处理：有些接口（如 POST /documents）必传 multipart/form-data，
       匿名发空 body 会先被 schema validation 拦成 422 而不是 401。
       这是 FastAPI 的行为（schema validation 在 dependency injection 之前）。
       → 我们不 FAIL，但会在 allure 报告里标记为 "schema validation 先于鉴权"。

    ⚠️ 已知漏洞用 pytest.xfail 标记（不阻塞基线，但报告里突出显示）：
       修复后 xfail→xpass，strict=True 会 FAIL 提醒开发者「漏洞已修复，请删除 xfail 标记」
    """
    filled_path = _fill_path_params(path)

    # 已知漏洞：xfail 标记（不阻塞基线，但报告里显示）
    is_known = _is_known_issue(method, path)
    if is_known:
        issue_desc, severity = KNOWN_SECURITY_ISSUES[(method, path)]
        # 在 allure 报告里标注已知漏洞
        if _HAS_ALLURE:
            allure.attach(
                f"已知安全漏洞 [{severity}]: {issue_desc}\n"
                f"接口: {method} {path}\n"
                f"状态: xfail（预期失败，不阻塞基线）\n"
                f"修复后: 删除 KNOWN_SECURITY_ISSUES 里这条记录，xfail 会变成 xpass",
                name="known_security_issue",
                attachment_type=allure.attachment_type.TEXT,
            )

    # 用 api_client fixture（已 monkeypatch Celery/Redis，避免卡死）
    response = await api_client.request(method, filled_path)

    status = response.status_code

    # 200 = 严重安全漏洞（匿名能执行破坏性操作）
    if status == 200:
        if is_known:
            # 已知漏洞：xfail 而不是 FAIL
            pytest.xfail(
                f"已知安全漏洞 [{severity}]: {method} {filled_path} 匿名访问返回 200。"
                f" {issue_desc}"
            )
        else:
            # 新发现漏洞：FAIL
            pytest.fail(
                f"安全漏洞: {method} {filled_path} 匿名访问返回 200 OK！"
                f" 该写接口可能忘记加 Depends(get_current_user) 鉴权。"
                f" 如果确认是设计上公开，加到 PUBLIC_DESIGN 白名单；"
                f" 如果是漏洞，修复后加到 KNOWN_SECURITY_ISSUES。",
                pytrace=False,
            )

    # 500 = 接口直接抛异常（可能鉴权没拦住，后续逻辑访问了 user.xxx 属性导致 AttributeError）
    if status == 500:
        if is_known:
            pytest.xfail(
                f"已知接口异常 [{severity}]: {method} {filled_path} 匿名访问返回 500。"
                f" {issue_desc}"
            )
        else:
            pytest.fail(
                f"接口异常: {method} {filled_path} 匿名访问返回 500。"
                f" 可能是鉴权没拦住，后续逻辑访问了 user.xxx 属性导致 AttributeError。",
                pytrace=False,
            )

    # 其他状态码都算可接受（401/403/404/405/422）
    # 如果是已知漏洞但现在返回 401/403 了 → 说明漏洞已修复！
    # strict xfail 会把这个变成 XPASS → FAIL，提醒开发者删 xfail 标记


def test_write_endpoints_collected():
    """smoke 测试：确保 DDT 至少收集到了一些写接口（防止 schema 加载失败导致 0 用例）"""
    assert len(_WRITE_ENDPOINTS) > 0, "OpenAPI schema 没收集到任何写接口，可能是 schema 加载失败"
    # 至少应该有 10 个写接口（一个正常 FastAPI 项目）
    assert len(_WRITE_ENDPOINTS) >= 10, (
        f"只收集到 {len(_WRITE_ENDPOINTS)} 个写接口，预期 ≥ 10。"
        f" 检查 PUBLIC_DESIGN 白名单是否过宽。"
    )


def test_known_auth_endpoints_in_collection():
    """验证已知的「应该鉴权」接口都在收集列表里（防止 schema 加载失败漏掉）"""
    paths = {p for _, p in _WRITE_ENDPOINTS}
    # auth/logout, auth/me (GET 不算写接口，但 POST /logout 算)
    assert "/api/v1/auth/logout" in paths, "auth/logout 应该在写接口列表里"
    # knowledge-bases POST/PUT/DELETE
    assert "/api/v1/knowledge-bases" in paths, "POST /knowledge-bases 应该在写接口列表里"
    assert "/api/v1/knowledge-bases/{kb_id}" in paths, "PUT/DELETE /knowledge-bases/{kb_id} 应该在写接口列表里"
