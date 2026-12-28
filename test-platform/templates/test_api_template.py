"""HTTP API 契约测试模板

复制成 backend/tests/api/test_<资源>_api.py, 把 Xxx / xxx 换成真实名字。
    python test-platform/scripts/generate_case_template.py --module xxx_api --type api

约定:
- 用 api_client 发请求 (httpx.AsyncClient + ASGITransport): 走完整的中间件栈, 不开端口
- 路由前缀固定 /api/v1; 成功响应统一是 ApiResponse: {"success": True, "code": 200, "message": ..., "data": {...}};
  出错是 {"detail": "..."} (HTTPException) 或 {"success": False, "code": 422, "details": {"errors": [...]}} (参数校验)
- 每个接口至少覆盖: 匿名 401 / 没有角色 403 / 合法请求 200 + 响应体 / 非法输入 422 / 不是所有者 403 或 404
- 状态码一律写精确值 (== 403)。in (200, 201, 400, 404) 这种「哪个都行」的断言发现不了回归
"""

from __future__ import annotations

import pytest


URL = "/api/v1/xxx"  # TODO: 真实路由前缀


class TestXxxApi:
    """API 契约: /api/v1/xxx"""

    async def test_create_requires_login(self, api_client):
        r = await api_client.post(URL, json={"name": "x"})
        assert r.status_code == 401, r.text

    async def test_create_requires_a_role(self, api_client, roleless_user):
        """权限来自数据库里的角色 (默认拒绝): 登录了但没有任何角色也是 403"""
        r = await api_client.post(URL, json={"name": "x"}, headers=roleless_user.auth_headers)
        assert r.status_code == 403, r.text
        assert "xxx:create" in r.json()["detail"]

    async def test_create_returns_the_stored_object(self, api_client, test_user):
        r = await api_client.post(URL, json={"name": "合法名称"}, headers=test_user.auth_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["success"] is True
        assert body["data"]["name"] == "合法名称"
        assert body["data"]["user_id"] == test_user.id
        # 再查一次: 返回的和存下来的是同一份
        shown = await api_client.get("%s/%d" % (URL, body["data"]["id"]), headers=test_user.auth_headers)
        assert shown.status_code == 200 and shown.json()["data"] == body["data"]

    async def test_create_rejects_an_invalid_payload(self, api_client, test_user):
        r = await api_client.post(URL, json={"name": ""}, headers=test_user.auth_headers)
        assert r.status_code == 422, r.text
        assert r.json()["success"] is False
        assert r.json()["details"]["errors"][0]["loc"] == ["body", "name"]

    async def test_someone_elses_object_is_hidden(self, api_client, test_user, admin_user):
        """不是所有者: 403 (无权) 或 404 (不暴露存在性) —— 写清楚这个接口选的是哪一种"""
        created = await api_client.post(URL, json={"name": "belongs-to-admin"}, headers=admin_user.auth_headers)
        object_id = created.json()["data"]["id"]

        r = await api_client.delete("%s/%d" % (URL, object_id), headers=test_user.auth_headers)
        assert r.status_code == 404, r.text

        # 对象还在
        assert (await api_client.get("%s/%d" % (URL, object_id), headers=admin_user.auth_headers)).status_code == 200


@pytest.mark.parametrize("token", ["", "not-a-jwt", "eyJhbGciOiJIUzI1NiJ9.e30."])
async def test_malformed_bearer_is_treated_as_anonymous(api_client, token):
    """无效令牌不会被当成「已登录」: 和没带令牌一样"""
    r = await api_client.get(URL, headers={"Authorization": "Bearer %s" % token})
    assert r.status_code == 401, r.text
