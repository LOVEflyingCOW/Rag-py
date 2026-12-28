"""B3 · API 契约测试 — KnowledgeBase CRUD + 权限

实际路由 (由 knowledge_base.py 的 APIRouter(prefix="/knowledge-bases")):
    POST   /api/v1/knowledge-bases           创建      kb:create
    GET    /api/v1/knowledge-bases           列表      kb:read (匿名只看公开的)
    GET    /api/v1/knowledge-bases/{kb_id}   详情      kb:read (别人的私有库一律 404, 不暴露存在性)
    PUT    /api/v1/knowledge-bases/{kb_id}   更新      kb:update + 所有者 / 管理员
    DELETE /api/v1/knowledge-bases/{kb_id}   删除      kb:delete + 所有者 / 管理员
"""

from __future__ import annotations

import pytest


KB_PREFIX = "/api/v1/knowledge-bases"


async def _second_editor(api_client, db_session, viewer_user, grant_role) -> object:
    """第二个可供建库的用户: viewer 本身没有 kb:create, 补上 editor 角色"""
    await grant_role(db_session, viewer_user, "editor")
    return viewer_user


async def _create(api_client, user, **overrides):
    payload = {"name": "kb", **overrides}
    r = await api_client.post(KB_PREFIX, json=payload, headers=user.auth_headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


class TestKBCreate:
    async def test_create_requires_login(self, api_client):
        r = await api_client.post(KB_PREFIX, json={"name": "x"})
        assert r.status_code == 401, r.text

    async def test_roleless_user_cannot_create(self, api_client, roleless_user):
        r = await api_client.post(KB_PREFIX, json={"name": "x"}, headers=roleless_user.auth_headers)
        assert r.status_code == 403, r.text
        assert "kb:create" in r.json()["detail"]

    async def test_create_returns_the_stored_knowledge_base(self, api_client, test_user):
        r = await api_client.post(
            KB_PREFIX, json={"name": "it-api-kb-1", "description": "d"}, headers=test_user.auth_headers
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["success"] is True
        data = body["data"]
        assert data["name"] == "it-api-kb-1" and data["description"] == "d"
        assert data["user_id"] == test_user.id
        assert (data["is_public"], data["status"], data["total_documents"], data["total_chunks"]) == (
            False,
            "active",
            0,
            0,
        )
        assert (data["chunk_size"], data["chunk_overlap"]) == (500, 50)
        # embedding_model 是服务端记的「向量由哪个 embedding 算」指纹 (测试环境是 384 维字面哈希), 不再是客户端填的 "default"
        assert data["embedding_model"] == "hash/-/384"

    @pytest.mark.parametrize(
        "payload",
        [{"name": ""}, {"name": "x" * 201}, {"name": "ok", "chunk_size": 50}, {"name": "ok", "chunk_overlap": 900}, {}],
    )
    async def test_invalid_payload_is_a_validation_error(self, api_client, test_user, payload):
        r = await api_client.post(KB_PREFIX, json=payload, headers=test_user.auth_headers)
        assert r.status_code == 422, r.text
        assert r.json()["success"] is False


class TestKBListAndDetail:
    async def test_list_has_a_fixed_shape_and_shows_own_and_public_only(
        self, api_client, db_session, test_user, viewer_user, grant_role
    ):
        other = await _second_editor(api_client, db_session, viewer_user, grant_role)
        mine = await _create(api_client, test_user, name="mine-private")
        theirs = await _create(api_client, other, name="theirs-private")
        public = await _create(api_client, other, name="theirs-public", is_public=True)

        r = await api_client.get(KB_PREFIX, headers=test_user.auth_headers)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert set(data) == {"items", "total", "page", "page_size"}
        assert (data["page"], data["page_size"]) == (1, 20)
        listed = {item["id"]: item for item in data["items"]}
        assert mine["id"] in listed and public["id"] in listed
        assert theirs["id"] not in listed  # 别人的私有库不在列表里

        # 关键词过滤按名称匹配
        r = await api_client.get(KB_PREFIX, params={"keyword": "theirs-public"}, headers=test_user.auth_headers)
        assert [item["id"] for item in r.json()["data"]["items"]] == [public["id"]]

    async def test_anonymous_listing_contains_only_public_knowledge_bases(
        self, api_client, db_session, test_user, viewer_user, grant_role
    ):
        other = await _second_editor(api_client, db_session, viewer_user, grant_role)
        await _create(api_client, test_user, name="private-a")
        public = await _create(api_client, other, name="public-b", is_public=True)

        r = await api_client.get(KB_PREFIX)
        assert r.status_code == 200, r.text
        assert [item["id"] for item in r.json()["data"]["items"]] == [public["id"]]

    async def test_detail_of_an_unknown_knowledge_base_is_404(self, api_client, test_user):
        r = await api_client.get(f"{KB_PREFIX}/99999999", headers=test_user.auth_headers)
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == "知识库不存在或无权访问"

    async def test_other_users_private_knowledge_base_is_hidden(
        self, api_client, db_session, test_user, viewer_user, grant_role
    ):
        """别人的私有库: 详情一律 404 (不暴露存在性); 公开库可以看"""
        other = await _second_editor(api_client, db_session, viewer_user, grant_role)
        private = await _create(api_client, other, name="cross-detail")
        public = await _create(api_client, other, name="cross-detail-public", is_public=True)

        hidden = await api_client.get(f"{KB_PREFIX}/{private['id']}", headers=test_user.auth_headers)
        assert hidden.status_code == 404, hidden.text

        shown = await api_client.get(f"{KB_PREFIX}/{public['id']}", headers=test_user.auth_headers)
        assert shown.status_code == 200 and shown.json()["data"]["id"] == public["id"]

        anonymous = await api_client.get(f"{KB_PREFIX}/{private['id']}")
        assert anonymous.status_code == 404, anonymous.text


class TestKBUpdateAndDelete:
    async def test_owner_can_update_and_the_change_persists(self, api_client, test_user):
        kb = await _create(api_client, test_user, name="before-rename")
        r = await api_client.put(
            f"{KB_PREFIX}/{kb['id']}", json={"name": "after-rename", "is_public": True}, headers=test_user.auth_headers
        )
        assert r.status_code == 200, r.text
        assert (r.json()["data"]["name"], r.json()["data"]["is_public"]) == ("after-rename", True)
        again = await api_client.get(f"{KB_PREFIX}/{kb['id']}", headers=test_user.auth_headers)
        assert again.json()["data"]["name"] == "after-rename"

    async def test_viewer_has_no_update_or_delete_permission(self, api_client, test_user, viewer_user):
        kb = await _create(api_client, test_user, name="protected")
        r = await api_client.put(f"{KB_PREFIX}/{kb['id']}", json={"name": "hijacked"}, headers=viewer_user.auth_headers)
        assert r.status_code == 403, r.text
        assert "kb:update" in r.json()["detail"]

        r = await api_client.delete(f"{KB_PREFIX}/{kb['id']}", headers=viewer_user.auth_headers)
        assert r.status_code == 403, r.text
        assert "kb:delete" in r.json()["detail"]

    async def test_another_editor_cannot_update_or_delete_someone_elses_knowledge_base(
        self, api_client, db_session, test_user, viewer_user, grant_role
    ):
        await grant_role(db_session, viewer_user, "editor")  # 有 kb:update / kb:delete 权限, 但不是所有者
        kb = await _create(api_client, test_user, name="not-mine")

        r = await api_client.put(f"{KB_PREFIX}/{kb['id']}", json={"name": "hijacked"}, headers=viewer_user.auth_headers)
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == "知识库不存在或无权修改"

        r = await api_client.delete(f"{KB_PREFIX}/{kb['id']}", headers=viewer_user.auth_headers)
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == "知识库不存在或无权删除"

        assert (await api_client.get(f"{KB_PREFIX}/{kb['id']}", headers=test_user.auth_headers)).status_code == 200

    async def test_owner_delete_removes_the_knowledge_base(self, api_client, test_user):
        kb = await _create(api_client, test_user, name="to-delete")
        r = await api_client.delete(f"{KB_PREFIX}/{kb['id']}", headers=test_user.auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["data"] == {"message": "删除成功", "kb_id": kb["id"]}
        assert (await api_client.get(f"{KB_PREFIX}/{kb['id']}", headers=test_user.auth_headers)).status_code == 404

    async def test_admin_can_delete_any_knowledge_base(self, api_client, test_user, admin_user):
        kb = await _create(api_client, test_user, name="admin-deletes-this")
        r = await api_client.delete(f"{KB_PREFIX}/{kb['id']}", headers=admin_user.auth_headers)
        assert r.status_code == 200, r.text
        assert (await api_client.get(f"{KB_PREFIX}/{kb['id']}", headers=test_user.auth_headers)).status_code == 404
