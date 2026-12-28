"""P1-O-1.3 · DDT 鉴权扫描 — 每个接口 × 每类调用方, 断言「准确的」状态码

## 作用
  从 OpenAPI schema (app.openapi()) 拿到全部接口, 逐个用几类调用方去打, 断言状态码和期望表 EXPECTED 完全一致:
    - anon      匿名
    - roleless  登录了、但一个角色都没有的用户 (权限默认拒绝): 受权限保护的接口必须是 403
    - editor    普通 (非管理员) 登录用户: 只有管理员接口会探测它, 必须是 403

  以前这个扫描只看写接口的匿名调用, 并且 401 / 403 / 404 / 405 / 422 都算「通过」—— 接口漏了鉴权依赖、
  或者鉴权之后才炸, 都发现不了。现在每个格子都是确定的数字:
    - 匿名被拒的接口就是 401 (没给令牌); 「匿名可用、登录了要权限」的接口, 匿名拿到的是业务层的状态 (403 / 404)
    - 期望表和 schema 必须一一对应: 新增接口没登记、或者登记了已经不存在的接口, 用例直接失败

## 探测时用的资源
  路径参数指向「没有角色的那个用户自己的」知识库 / 文档 / 会话 / 集成渠道:
    - 如果接口只校验了归属、没校验权限, 这个用户就会拿到 2xx —— 不会被「资源不存在」的 404 掩盖
    - 匿名探测拿到的是「访问别人的私有资源」时的状态

## 运行方式
  cd backend && python -m pytest tests/integration/test_ddt_auth_scan.py -v
"""

from __future__ import annotations

import uuid

from types import SimpleNamespace

import pytest

from sqlalchemy import select

from app.core.security import create_access_token
from app.main import app
from app.models.entities import Conversation, Document, KnowledgeBase
from app.services.webhook_tokens import create_channel


HTTP_METHODS = ("get", "post", "put", "patch", "delete")
AUTH = "/api/v1/auth"
API = "/api/v1"

# 每个接口 → 每类调用方的准确状态码。没有写的调用方不探测。
#   anon:      匿名
#   roleless:  没有任何角色的登录用户
#   editor:    普通登录用户 (非管理员), 只在管理员接口上探测
EXPECTED = {
    ("GET", "/"): {"anon": 200},
    ("GET", "/api/v1/agent/"): {"anon": 401, "roleless": 403},
    ("POST", "/api/v1/agent/run"): {"anon": 401, "roleless": 403},
    ("GET", "/api/v1/agent/tools"): {"anon": 401, "roleless": 403},
    ("POST", f"{AUTH}/login"): {"anon": 401},  # 公开接口: 错误的账号密码
    ("POST", f"{AUTH}/logout"): {"anon": 401, "roleless": 200},  # 只要求登录 (注销自己的令牌)
    ("GET", f"{AUTH}/me"): {"anon": 401, "roleless": 200},  # 只要求登录 (看自己的资料)
    ("POST", f"{AUTH}/refresh"): {"anon": 401},  # 公开接口: 无效的 refresh token
    ("POST", f"{AUTH}/register"): {"anon": 200},  # 公开接口: 合法的注册请求
    ("GET", f"{API}/chat/"): {"anon": 200},
    # 匿名可以问公开知识库; 私有知识库 → 业务层 403。登录了就必须有 chat:use
    ("POST", f"{API}/chat/message"): {"anon": 403, "roleless": 403},
    ("POST", f"{API}/chat/message/stream"): {"anon": 403, "roleless": 403},
    ("GET", f"{API}/chat/provider"): {"anon": 200},
    ("POST", f"{API}/chat/search/{{kb_id}}"): {"anon": 403, "roleless": 403},
    ("GET", f"{API}/conversation"): {"anon": 401, "roleless": 403},
    ("POST", f"{API}/conversation"): {"anon": 401, "roleless": 403},
    ("GET", f"{API}/conversation/{{conv_id}}"): {"anon": 401, "roleless": 403},
    ("DELETE", f"{API}/conversation/{{conv_id}}"): {"anon": 401, "roleless": 403},
    # D13: embeddings 以前是匿名可调的; 现在只要登录 (M2-6 的验收标准就是匿名 401)
    ("POST", f"{API}/embeddings/encode"): {"anon": 401, "roleless": 200},
    ("POST", f"{API}/embeddings/encode-single"): {"anon": 401, "roleless": 200},
    ("POST", f"{API}/embeddings/similarity"): {"anon": 401, "roleless": 200},
    ("GET", f"{API}/embeddings/status"): {"anon": 401, "roleless": 200},
    ("GET", f"{API}/integration/"): {"anon": 200},
    # 令牌管理是对知识库的管理操作: 没有角色的用户不该能给自己的库签发 / 查看 / 吊销 webhook 令牌
    ("GET", f"{API}/integration/channels/{{kb_id}}"): {"anon": 401, "roleless": 403},
    ("DELETE", f"{API}/integration/channels/{{kb_id}}/{{channel_id}}"): {"anon": 401, "roleless": 403},
    ("GET", f"{API}/integration/generate-token/{{kb_id}}"): {"anon": 401, "roleless": 403},
    # 和 /chat/message 同类: 匿名只能问公开库; 登录了就必须有 chat:use
    ("POST", f"{API}/integration/generic/{{kb_id}}/chat"): {"anon": 403, "roleless": 403},
    ("POST", f"{API}/integration/webhook/{{token}}"): {"anon": 401},  # 令牌自校验: 无效令牌
    # 匿名只能看到公开的知识库
    ("GET", f"{API}/knowledge-bases"): {"anon": 200, "roleless": 403},
    ("POST", f"{API}/knowledge-bases"): {"anon": 401, "roleless": 403},
    ("GET", f"{API}/knowledge-bases/{{kb_id}}"): {"anon": 404, "roleless": 403},
    ("PUT", f"{API}/knowledge-bases/{{kb_id}}"): {"anon": 401, "roleless": 403},
    ("DELETE", f"{API}/knowledge-bases/{{kb_id}}"): {"anon": 401, "roleless": 403},
    ("GET", f"{API}/knowledge-bases/{{kb_id}}/documents"): {"anon": 403, "roleless": 403},
    ("POST", f"{API}/knowledge-bases/{{kb_id}}/documents"): {"anon": 401, "roleless": 403},
    ("POST", f"{API}/knowledge-bases/{{kb_id}}/documents/search"): {"anon": 403, "roleless": 403},
    ("GET", f"{API}/knowledge-bases/{{kb_id}}/documents/{{doc_id}}"): {"anon": 404, "roleless": 403},
    ("DELETE", f"{API}/knowledge-bases/{{kb_id}}/documents/{{doc_id}}"): {"anon": 401, "roleless": 403},
    ("GET", f"{API}/knowledge-bases/{{kb_id}}/documents/{{doc_id}}/chunks"): {"anon": 404, "roleless": 403},
    ("GET", f"{API}/oauth/status"): {"anon": 200},
    ("POST", f"{API}/oauth/token"): {"anon": 400},  # 公开接口: 无效的授权码
    ("GET", f"{API}/oauth/{{provider}}/callback"): {"anon": 400},  # 公开接口: 无效的 state
    ("GET", f"{API}/oauth/{{provider}}/login"): {"anon": 400},  # provider 没配置 client id
    ("POST", f"{API}/retrieval/index/clear-memory"): {"anon": 401, "roleless": 403, "editor": 403},  # 管理员
    # 索引管理是对知识库的管理操作, 不只是「登录 + 归属」
    ("GET", f"{API}/retrieval/index/{{kb_id}}"): {"anon": 401, "roleless": 403},
    ("DELETE", f"{API}/retrieval/index/{{kb_id}}"): {"anon": 401, "roleless": 403},
    ("POST", f"{API}/retrieval/index/{{kb_id}}/flush"): {"anon": 401, "roleless": 403},
    ("POST", f"{API}/retrieval/index/{{kb_id}}/rebuild"): {"anon": 401, "roleless": 403},
    ("POST", f"{API}/retrieval/search/{{kb_id}}"): {"anon": 403, "roleless": 403},
    ("GET", f"{API}/retrieval/stats/{{kb_id}}"): {"anon": 403, "roleless": 403},
    ("GET", f"{API}/retrieval/status"): {"anon": 401, "roleless": 403, "editor": 403},  # 管理员
    # 探针不限流、不需要登录; readiness 在 Redis 不可达时是 503 (见 app.api.health.readiness)
    ("GET", "/health"): {"anon": 200},
    ("GET", "/health/liveness"): {"anon": 200},
    ("GET", "/health/ping"): {"anon": 200},
    ("GET", "/health/readiness"): {"anon": 503},
}


# ============================================================
#  fixture
# ============================================================


@pytest.fixture(autouse=True)
def _oauth_unconfigured(monkeypatch):
    """没配 client id 的 provider: /oauth/{provider}/login 是 400 (不依赖运行环境里有没有配 OAuth)"""
    from app.api.v1.oauth import PROVIDERS

    for config in PROVIDERS.values():
        monkeypatch.setitem(config, "client_id", "")


@pytest.fixture
async def roleless_resources(db_session, roleless_user):
    """没有角色的用户「自己的」资源: 私有知识库 + 一篇文档 + 一个会话 + 一条集成渠道"""
    kb = KnowledgeBase(name="scan roleless kb", user_id=roleless_user.id, is_public=False, status="active")
    db_session.add(kb)
    await db_session.flush()
    doc = Document(knowledge_base_id=kb.id, filename="scan.txt", file_type="txt", file_size=10, status="processed")
    conversation = Conversation(user_id=roleless_user.id, knowledge_base_id=kb.id, title="scan")
    db_session.add_all([doc, conversation])
    await db_session.flush()
    channel, _raw_token = await create_channel(db_session, kb.id, "generic_http", created_by=roleless_user.id)
    await db_session.commit()
    return SimpleNamespace(user=roleless_user, kb=kb, doc=doc, conversation=conversation, channel=channel)


# ============================================================
#  请求构造
# ============================================================


def _url(path: str, r) -> str:
    """把路径参数换成 roleless_resources 里的资源 id"""
    return path.format(
        kb_id=r.kb.id,
        doc_id=r.doc.id,
        conv_id=r.conversation.id,
        channel_id=r.channel.id,
        provider="github",
        token="invalid-token",
    )


def _request_kwargs(method: str, path: str, r) -> dict:
    """让请求「能通过参数校验、走到鉴权 / 业务逻辑」: 需要请求体 / 查询参数的接口在这里给全"""
    kb_id = r.kb.id
    json_body = {
        ("POST", f"{AUTH}/register"): {
            "username": "scan_%s" % uuid.uuid4().hex[:12],
            "password": "Test123456",
            "confirm_password": "Test123456",
        },
        ("POST", f"{AUTH}/login"): {"username": "no-such-user", "password": "WrongPassword!1"},
        ("POST", f"{AUTH}/refresh"): {"refresh_token": "x" * 40},
        ("POST", f"{AUTH}/logout"): {},
        ("POST", f"{API}/oauth/token"): {"code": "x" * 43},
        ("POST", f"{API}/chat/message"): {"knowledge_base_id": kb_id, "message": "你好"},
        ("POST", f"{API}/chat/message/stream"): {"knowledge_base_id": kb_id, "message": "你好"},
        ("POST", f"{API}/chat/search/{{kb_id}}"): {"query_text": "你好"},
        ("POST", f"{API}/retrieval/search/{{kb_id}}"): {"query_text": "你好"},
        ("POST", f"{API}/retrieval/index/clear-memory"): {},
        ("POST", f"{API}/retrieval/index/{{kb_id}}/flush"): {},
        ("POST", f"{API}/retrieval/index/{{kb_id}}/rebuild"): {},
        ("POST", f"{API}/knowledge-bases"): {"name": "scan kb"},
        ("PUT", f"{API}/knowledge-bases/{{kb_id}}"): {"name": "renamed"},
        ("POST", f"{API}/embeddings/encode"): {"texts": ["你好"]},
        ("POST", f"{API}/embeddings/encode-single"): {"text": "你好"},
        ("POST", f"{API}/embeddings/similarity"): {"text_a": "你好", "text_b": "世界"},
        ("POST", f"{API}/agent/run"): {"query": "你好", "knowledge_base_id": kb_id},
        ("POST", f"{API}/conversation"): {"title": "scan"},
        ("POST", f"{API}/integration/generic/{{kb_id}}/chat"): {"query": "你好"},
    }.get((method, path))
    params = {
        f"{API}/knowledge-bases/{{kb_id}}/documents/search": {"query": "你好", "top_k": 5},
        f"{API}/oauth/{{provider}}/callback": {"code": "provider-code", "state": "some-state"},
        f"{API}/integration/generate-token/{{kb_id}}": {"channel": "generic_http"},
    }.get(path)
    kwargs = {"params": params}
    if (method, path) == ("POST", f"{API}/knowledge-bases/{{kb_id}}/documents"):
        kwargs["files"] = {"file": ("scan.txt", b"hello world", "text/plain")}
    else:
        kwargs["json"] = json_body
    return kwargs


def _schema_operations() -> list:
    return sorted(
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        if method.lower() in HTTP_METHODS
    )


_CASES = sorted((method, path, caller) for (method, path), expectations in EXPECTED.items() for caller in expectations)


# ============================================================
#  期望表本身
# ============================================================

# 设计上「不需要登录」的接口 (匿名可以到达业务逻辑); 其余接口都必须写明「没有角色的用户」拿到什么
PUBLIC_OPERATIONS = {
    ("GET", "/"),
    ("GET", "/health"),
    ("GET", "/health/liveness"),
    ("GET", "/health/ping"),
    ("GET", "/health/readiness"),
    ("GET", f"{API}/chat/"),
    ("GET", f"{API}/chat/provider"),
    ("GET", f"{API}/integration/"),
    ("GET", f"{API}/oauth/status"),
    ("GET", f"{API}/oauth/{{provider}}/callback"),
    ("GET", f"{API}/oauth/{{provider}}/login"),
    ("POST", f"{API}/oauth/token"),
    ("POST", f"{API}/integration/webhook/{{token}}"),
    ("POST", f"{AUTH}/login"),
    ("POST", f"{AUTH}/refresh"),
    ("POST", f"{AUTH}/register"),
}


def test_expectation_table_matches_the_schema_exactly():
    """期望表和 OpenAPI schema 一一对应: 新接口必须登记它的鉴权预期, 删掉的接口要一并从表里删"""
    assert _schema_operations() == sorted(EXPECTED)
    assert len(EXPECTED) >= 50
    # 匿名调用覆盖全部接口 (以前只看写接口)
    assert all("anon" in expectations for expectations in EXPECTED.values())
    assert PUBLIC_OPERATIONS.issubset(EXPECTED)


def test_every_non_public_operation_declares_the_roleless_caller():
    """公开接口之外, 每个接口都要写明「没有角色的用户」会拿到什么 —— 少写一个都会在这里失败"""
    undeclared = sorted(key for key in EXPECTED if key not in PUBLIC_OPERATIONS and "roleless" not in EXPECTED[key])
    assert undeclared == []
    # 公开接口不要求登录, 所以也不会对「没有角色的用户」有什么特殊的拒绝
    assert all("roleless" not in EXPECTED[key] for key in PUBLIC_OPERATIONS)


# ============================================================
#  扫描主体
# ============================================================


@pytest.mark.parametrize("method, path, caller", _CASES, ids=[f"{m} {p} [{c}]" for m, p, c in _CASES])
async def test_caller_gets_exactly_the_expected_status(api_client, roleless_resources, test_user, method, path, caller):
    expected = EXPECTED[(method, path)][caller]
    if caller == "anon":
        headers = None
    elif caller == "roleless":
        headers = roleless_resources.user.auth_headers
    else:
        headers = test_user.auth_headers

    resp = await api_client.request(
        method, _url(path, roleless_resources), headers=headers, **_request_kwargs(method, path, roleless_resources)
    )

    assert resp.status_code == expected, "%s %s: %s 应该是 %d, 实际 %d %s" % (
        method,
        path,
        caller,
        expected,
        resp.status_code,
        resp.text[:300],
    )


# ============================================================
#  扫描之外的行为断言 (状态码对了还不够的几处)
# ============================================================


async def test_anonymous_kb_list_hides_private_knowledge_bases(api_client, roleless_resources):
    """匿名列表是 200, 但里面不能有私有知识库"""
    resp = await api_client.get(f"{API}/knowledge-bases")

    assert resp.status_code == 200
    assert resp.json()["data"] == {"items": [], "total": 0, "page": 1, "page_size": 20}


async def test_roleless_user_me_returns_their_own_profile(api_client, roleless_resources):
    resp = await api_client.get(f"{AUTH}/me", headers=roleless_resources.user.auth_headers)

    assert resp.status_code == 200
    assert resp.json()["data"]["username"] == roleless_resources.user.username


async def test_admin_claim_in_a_token_does_not_grant_admin(
    api_client, db_session, roleless_resources, test_user, test_kb
):
    """JWT 里的 roles 只是展示用, 权限以数据库为准 (user_roles / users.is_admin)。

    一个既没有 admin 角色、也不是管理员的用户, 即使拿着一个 roles=["admin"] 的令牌
    (比如被撤权之前签发的、还没过期的令牌), 也不能通过管理员接口和权限检查, 更删不掉别人的知识库。
    """
    forged = {
        "Authorization": "Bearer "
        + create_access_token(roleless_resources.user.id, roleless_resources.user.username, ["admin"])
    }

    admin_only = await api_client.get(f"{API}/retrieval/status", headers=forged)
    create_kb = await api_client.post(f"{API}/knowledge-bases", json={"name": "forged admin"}, headers=forged)
    delete_others_kb = await api_client.delete(f"{API}/knowledge-bases/{test_kb.id}", headers=forged)

    assert admin_only.status_code == 403, admin_only.text
    assert create_kb.status_code == 403, create_kb.text
    assert delete_others_kb.status_code == 403, delete_others_kb.text
    assert (
        await db_session.execute(select(KnowledgeBase.id).where(KnowledgeBase.id == test_kb.id))
    ).first() is not None


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("POST", f"{API}/knowledge-bases", {"name": "forged editor"}),
        ("POST", f"{API}/knowledge-bases/{{kb_id}}/documents", None),
        ("GET", f"{API}/conversation", None),
        ("POST", f"{API}/agent/run", {"query": "你好", "knowledge_base_id": "{kb_id}"}),
        ("POST", f"{API}/chat/message", {"knowledge_base_id": "{kb_id}", "message": "你好"}),
    ],
)
async def test_role_claim_in_a_token_does_not_grant_permissions(api_client, roleless_resources, method, path, body):
    """没有角色的用户拿着 roles=["editor"] 的令牌: 权限检查看的是 user_roles, 一律 403"""
    forged = {
        "Authorization": "Bearer "
        + create_access_token(roleless_resources.user.id, roleless_resources.user.username, ["editor"])
    }
    url = path.format(kb_id=roleless_resources.kb.id)
    json_body = body
    if isinstance(body, dict):
        json_body = {
            key: value.format(kb_id=roleless_resources.kb.id) if isinstance(value, str) else value
            for key, value in body.items()
        }
    kwargs = {"files": {"file": ("scan.txt", b"hello world", "text/plain")}} if body is None else {"json": json_body}

    resp = await api_client.request(method, url, headers=forged, **kwargs)

    assert resp.status_code == 403, resp.text
