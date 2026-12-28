"""B2 · 集成测试 — 鉴权完整流程: 注册 → 登录 → 刷新 → 登出 → 撤销

走真实的 HTTP 路由 (api_client: httpx.AsyncClient over ASGITransport, 数据库依赖换成本用例的会话), 不需要 uvicorn 进程。

除了主流程, 这里还放了几条 D 清单上的回归测试:
  - D5 / M2-4  默认拒绝: 没有任何角色的用户, 受权限保护的接口一律 403; 新注册的用户拿到默认角色 editor
  - D20 / M1-5 早期 PBKDF2 哈希的用户能登录, 登录成功后库里的哈希升级成 Argon2id
  - D14 / M2-7 注册不接受 github_ / google_ 前缀的用户名 (留给三方登录)
"""

from __future__ import annotations

import hashlib
import uuid

import pytest

from sqlalchemy import func, select, text

from app.core.security import is_legacy_password_hash, needs_rehash, verify_password
from app.models.entities import KnowledgeBase, RefreshToken, User


AUTH = "/api/v1/auth"
JSON = {"Content-Type": "application/json"}
PASSWORD = "Test123456"


def _unique_user(suffix: str = "") -> dict:
    tag = uuid.uuid4().hex[:12]
    return {
        "username": f"it_flow_{tag}{suffix}",
        "email": f"it_flow_{tag}{suffix}@example.com",
        "password": PASSWORD,
        "confirm_password": PASSWORD,
    }


def _bearer(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}"}


def _legacy_pbkdf2_hash(password: str, iterations: int = 260_000, salt: str = "legacy-salt") -> str:
    """早期版本的存法: pbkdf2_sha256$迭代次数$salt$哈希(十六进制)"""
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


async def _role_names(db_session, user_id: int) -> set:
    rows = (
        await db_session.execute(
            text("SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id WHERE ur.user_id = :uid"),
            {"uid": user_id},
        )
    ).all()
    return {row[0] for row in rows}


# ============================================================
#  Auth 流程
# ============================================================


class TestAuthFlow:
    async def test_register_ok_returns_dual_tokens(self, api_client):
        payload = _unique_user("a")
        r = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["access_token"] and data["refresh_token"]
        assert data["token_type"] == "bearer"
        assert data["user"]["username"] == payload["username"]
        assert (data["user"]["is_admin"], data["user"]["is_active"]) == (False, True)

    async def test_register_duplicate_username_409(self, api_client):
        """相同用户名二次注册返回 409 Conflict"""
        payload = _unique_user("dup")
        r1 = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        assert r1.status_code == 200, r1.text
        r2 = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        assert r2.status_code == 409
        assert r2.json() == {"detail": "用户名已被占用"}

    async def test_login_ok(self, api_client):
        payload = _unique_user("b")
        await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        r = await api_client.post(
            f"{AUTH}/login", json={"username": payload["username"], "password": payload["password"]}, headers=JSON
        )
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["access_token"] and data["refresh_token"]
        assert data["user"]["username"] == payload["username"]
        # 签出来的 access token 能用
        me = await api_client.get(f"{AUTH}/me", headers=_bearer(data["access_token"]))
        assert me.status_code == 200
        assert me.json()["data"]["username"] == payload["username"]

    async def test_login_wrong_password_401(self, api_client):
        payload = _unique_user("c")
        await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        r = await api_client.post(
            f"{AUTH}/login", json={"username": payload["username"], "password": "WrongPassword!@"}, headers=JSON
        )
        assert r.status_code == 401
        assert r.json() == {"detail": "用户名或密码错误"}

    async def test_login_unknown_user_401(self, api_client):
        """用户名不存在和密码错误给的是同一句话, 不能据此判断某个用户名是否存在"""
        r = await api_client.post(
            f"{AUTH}/login",
            json={"username": "no_such_user_%s" % uuid.uuid4().hex[:8], "password": PASSWORD},
            headers=JSON,
        )
        assert r.status_code == 401
        assert r.json() == {"detail": "用户名或密码错误"}

    async def test_refresh_token_rotation(self, api_client):
        """刷新 token 后旧 refresh 立即失效"""
        payload = _unique_user("rot")
        reg = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        refresh_old = reg.json()["data"]["refresh_token"]
        access_old = reg.json()["data"]["access_token"]

        # 第一次刷新 → 200 给新 token
        r2 = await api_client.post(f"{AUTH}/refresh", json={"refresh_token": refresh_old}, headers=JSON)
        assert r2.status_code == 200, r2.text
        new_tokens = r2.json()["data"]
        assert new_tokens["refresh_token"] and new_tokens["refresh_token"] != refresh_old
        assert new_tokens["access_token"] != access_old
        # 新的 access token 能用
        assert (await api_client.get(f"{AUTH}/me", headers=_bearer(new_tokens["access_token"]))).status_code == 200

        # 旧 refresh 重用 → 401 (轮换生效)
        # (轮换时旧 token 已经被撤销并加入黑名单, 所以它连「有效的 refresh token」都不算了)
        r3 = await api_client.post(f"{AUTH}/refresh", json={"refresh_token": refresh_old}, headers=JSON)
        assert r3.status_code == 401
        assert r3.json() == {"detail": "Refresh Token 无效或已过期"}

    async def test_logout_then_me_401(self, api_client):
        """登出后 access token 被加入黑名单 → GET /auth/me 返回 401"""
        payload = _unique_user("logout")
        reg = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        data = reg.json()["data"]
        access, refresh = data["access_token"], data["refresh_token"]
        headers = _bearer(access)

        # 登出之前 /auth/me 应该 200
        me = await api_client.get(f"{AUTH}/me", headers=headers)
        assert me.status_code == 200, me.text

        lo = await api_client.post(f"{AUTH}/logout", json={"refresh_token": refresh}, headers={**headers, **JSON})
        assert lo.status_code == 200, lo.text

        # 登出之后再访问 /auth/me → 401 (token 已撤销), refresh token 也一并撤销
        me2 = await api_client.get(f"{AUTH}/me", headers=headers)
        assert me2.status_code == 401
        assert me2.json() == {"detail": "认证令牌已被撤销"}
        reused = await api_client.post(f"{AUTH}/refresh", json={"refresh_token": refresh}, headers=JSON)
        assert reused.status_code == 401


# ============================================================
#  Auth 数据一致性: 直接访问 DB 验证
# ============================================================


class TestAuthDataConsistency:
    async def test_register_persists_exactly_one_refresh_token_row(self, db_session, api_client):
        """注册后 refresh_tokens 表里正好 1 行, 存的是哈希"""
        payload = _unique_user()
        r = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        assert r.status_code == 200, r.text
        refresh_token = r.json()["data"]["refresh_token"]

        rows = (await db_session.execute(select(RefreshToken.token_hash, RefreshToken.revoked_at))).all()
        assert rows == [(hashlib.sha256(refresh_token.encode("utf-8")).hexdigest(), None)]

    async def test_refresh_token_revoked_after_rotation(self, db_session, api_client):
        """刷新后: 旧 token 标记 revoked, 新 token 有效 —— 一共 2 行, 1 行 revoked"""
        payload = _unique_user()
        reg = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        refresh_old = reg.json()["data"]["refresh_token"]
        refreshed = await api_client.post(f"{AUTH}/refresh", json={"refresh_token": refresh_old}, headers=JSON)
        refresh_new = refreshed.json()["data"]["refresh_token"]

        revoked = (
            (
                await db_session.execute(
                    select(RefreshToken.token_hash)
                    .where(RefreshToken.revoked_at.is_not(None))
                    .order_by(RefreshToken.id)
                )
            )
            .scalars()
            .all()
        )
        active = (
            (
                await db_session.execute(
                    select(RefreshToken.token_hash).where(RefreshToken.revoked_at.is_(None)).order_by(RefreshToken.id)
                )
            )
            .scalars()
            .all()
        )
        assert revoked == [hashlib.sha256(refresh_old.encode("utf-8")).hexdigest()]
        assert active == [hashlib.sha256(refresh_new.encode("utf-8")).hexdigest()]

    async def test_register_assigns_the_default_editor_role(self, db_session, api_client):
        """新注册的用户在 user_roles 里有 editor (没有角色的用户在权限检查里是默认拒绝的)"""
        payload = _unique_user()
        r = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)
        assert r.status_code == 200, r.text

        user_id = r.json()["data"]["user"]["id"]
        assert await _role_names(db_session, user_id) == {"editor"}


# ============================================================
#  D5 / M2-4: 默认拒绝
# ============================================================


class TestDefaultDenyRbac:
    async def test_user_without_roles_is_denied_on_protected_endpoints(self, api_client, roleless_user):
        """一个角色都没有的用户: 受权限保护的接口一律 403 (以前这种用户能通过所有权限检查)"""
        headers = roleless_user.auth_headers

        create_kb = await api_client.post("/api/v1/knowledge-bases", json={"name": "roleless"}, headers=headers)
        list_kbs = await api_client.get("/api/v1/knowledge-bases", headers=headers)
        create_conversation = await api_client.post("/api/v1/conversation", json={"title": "roleless"}, headers=headers)
        chat = await api_client.post(
            "/api/v1/chat/message", json={"knowledge_base_id": 1, "message": "你好"}, headers=headers
        )

        assert create_kb.status_code == 403
        assert create_kb.json() == {"detail": "缺少 kb:create 权限，请联系管理员"}
        assert list_kbs.status_code == 403
        assert list_kbs.json() == {"detail": "缺少 kb:read 权限，请联系管理员"}
        assert create_conversation.status_code == 403
        assert create_conversation.json() == {"detail": "缺少 conversation:create 权限，请联系管理员"}
        assert chat.status_code == 403
        assert chat.json() == {"detail": "缺少 chat:use 权限，请联系管理员"}

    async def test_user_without_roles_still_sees_their_own_profile(self, api_client, roleless_user):
        """自助接口只要登录: 没有角色也能看自己的资料"""
        me = await api_client.get(f"{AUTH}/me", headers=roleless_user.auth_headers)

        assert me.status_code == 200
        assert me.json()["data"]["username"] == roleless_user.username

    async def test_registered_user_with_default_role_can_create_kb(self, api_client, db_session):
        """对照: 注册拿到的 editor 角色是真的写进了 user_roles, 建库返回 200"""
        payload = _unique_user()
        tokens = (await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)).json()["data"]

        created = await api_client.post(
            "/api/v1/knowledge-bases", json={"name": "mine"}, headers=_bearer(tokens["access_token"])
        )

        assert created.status_code == 200, created.text
        kb_id = created.json()["data"]["id"]
        row = (await db_session.execute(select(KnowledgeBase.user_id).where(KnowledgeBase.id == kb_id))).one()
        assert row[0] == tokens["user"]["id"]


# ============================================================
#  D20 / M1-5: 早期 PBKDF2 哈希的用户
# ============================================================


class TestLegacyPasswordHash:
    async def _legacy_user(self, db_session, grant_role) -> User:
        """库里还是早期 pbkdf2 哈希的用户 (换 Argon2 之前注册的)"""
        user = User(
            username="legacy_%s" % uuid.uuid4().hex[:8], email=None, password_hash=_legacy_pbkdf2_hash(PASSWORD)
        )
        db_session.add(user)
        await db_session.flush()
        await grant_role(db_session, user, "editor")
        await db_session.commit()
        return user

    async def test_login_upgrades_the_stored_hash_to_argon2id(self, api_client, db_session, grant_role):
        user = await self._legacy_user(db_session, grant_role)
        assert is_legacy_password_hash(user.password_hash)
        assert needs_rehash(user.password_hash)

        r = await api_client.post(f"{AUTH}/login", json={"username": user.username, "password": PASSWORD}, headers=JSON)

        assert r.status_code == 200, r.text
        assert r.json()["data"]["access_token"]
        stored = (await db_session.execute(select(User.password_hash).where(User.id == user.id))).scalar_one()
        assert stored.startswith("$argon2id$")
        assert not is_legacy_password_hash(stored)
        assert not needs_rehash(stored)
        assert verify_password(PASSWORD, stored) is True
        assert verify_password("WrongPassword!1", stored) is False

    async def test_second_login_works_and_leaves_the_hash_alone(self, api_client, db_session, grant_role):
        """升级之后再登录: 还是同一个密码, 哈希不会被反复重写"""
        user = await self._legacy_user(db_session, grant_role)
        await api_client.post(f"{AUTH}/login", json={"username": user.username, "password": PASSWORD}, headers=JSON)
        upgraded = (await db_session.execute(select(User.password_hash).where(User.id == user.id))).scalar_one()

        r = await api_client.post(f"{AUTH}/login", json={"username": user.username, "password": PASSWORD}, headers=JSON)

        assert r.status_code == 200, r.text
        assert (await db_session.execute(select(User.password_hash).where(User.id == user.id))).scalar_one() == upgraded

    async def test_wrong_password_does_not_upgrade(self, api_client, db_session, grant_role):
        user = await self._legacy_user(db_session, grant_role)

        r = await api_client.post(
            f"{AUTH}/login", json={"username": user.username, "password": "WrongPassword!1"}, headers=JSON
        )

        assert r.status_code == 401
        stored = (await db_session.execute(select(User.password_hash).where(User.id == user.id))).scalar_one()
        assert stored == user.password_hash  # 还是原来的 pbkdf2 哈希


# ============================================================
#  D14 / M2-7: 三方登录专用的用户名前缀
# ============================================================


class TestReservedUsernames:
    @pytest.mark.parametrize(
        "username", ["github_123", "GITHUB_123", "Github_123", "google_123", "Google_abc", "github_", "google_"]
    )
    async def test_register_rejects_oauth_prefixes(self, api_client, db_session, username):
        """三方登录创建的用户用 github_<id> / google_<id> 做用户名; 普通注册不能抢注这些名字"""
        payload = {"username": username, "password": PASSWORD, "confirm_password": PASSWORD}

        r = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)

        assert r.status_code == 400
        assert r.json() == {"detail": "用户名不能以 github_ / google_ 开头（这些前缀留给第三方登录）"}
        count = (
            await db_session.execute(select(func.count()).select_from(User).where(User.username == username.lower()))
        ).scalar()
        assert count == 0

    @pytest.mark.parametrize("username", ["githubber", "my_github_account", "googler", "user_github_1"])
    async def test_register_allows_lookalike_names(self, api_client, username):
        """只有「以此开头」才保留"""
        payload = {"username": username, "password": PASSWORD, "confirm_password": PASSWORD}

        r = await api_client.post(f"{AUTH}/register", json=payload, headers=JSON)

        assert r.status_code == 200, r.text
        assert r.json()["data"]["user"]["username"] == username
