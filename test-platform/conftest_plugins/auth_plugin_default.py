"""默认 Auth 插件：用户 + JWT fixture (test_user / viewer_user / admin_user / roleless_user / grant_role)

fixture 一览 (每个用例拿到的都是新建的用户, 用例之间不串数据):
    test_user      编辑者, 带 editor 角色: 能建知识库、上传、检索、对话、删自己的数据
    viewer_user    观察者, 带 viewer 角色: 只读 + 问答 / 检索, 不能建库 / 上传 / 删除
    admin_user     管理员: is_admin=True + admin 角色
    roleless_user  没有任何角色的用户: 权限默认拒绝, 受保护的接口一律 403
    grant_role     await grant_role(db, user, "viewer") 给任意用户追加角色

RAG-PY 的权限来自数据库里的 user_roles / role_permissions (默认拒绝), JWT 里的 roles 只是展示用。
所以「给用户配角色」要往 user_roles 里写行; 只往 token 里塞 roles 字符串是不会生效的。
角色名必须是字典数据里已经有的 (admin / editor / viewer) —— 写错直接报错, 不悄悄建一个没有权限的新角色。
"""

from __future__ import annotations

import time

from typing import Any, Iterable, List

from conftest_plugins import import_attr


def _get_proj(cfg: dict, key: str, default: Any) -> Any:
    return (((cfg or {}).get("project") or {}).get(key)) or default


def _field_mapping(cfg: dict) -> dict:
    return _get_proj(
        cfg,
        "user_fields",
        {
            "username": "username",
            "email": "email",
            "password_hash": "password_hash",
            "is_active": "is_active",
            "is_admin": "is_admin",
        },
    )


class TestUser:
    """通用用户包装：.id / .username / .roles / .password / .auth_headers 直接取"""

    def __init__(self, user: Any, access_token: str, refresh_token: str, roles: List[str], password: str):
        self.user = user
        self.id = user.id
        self.username = getattr(user, "username", None)
        self.roles = roles
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.password = password

    @property
    def auth_headers(self):
        return {"Authorization": "Bearer %s" % self.access_token}

    def __repr__(self) -> str:  # pytest 出错时能直接看出是哪个用户
        return "<TestUser id=%s username=%s roles=%s>" % (self.id, self.username, self.roles)


def register_fixtures(registry, cfg: dict) -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    # ---- 读取配置 ----
    user_model_path = _get_proj(cfg, "user_model_path", "app.models.entities:User")
    role_model_path = _get_proj(cfg, "role_model_path", "app.models.entities:Role")
    user_roles_path = _get_proj(cfg, "user_roles_table_path", "app.models.entities:user_roles")
    security_mod = _get_proj(cfg, "security_module", "app.core.security")
    fn_hash_name = _get_proj(cfg, "fn_hash_password", "hash_password")
    fn_acc_name = _get_proj(cfg, "fn_create_access_token", "create_access_token")
    fn_ref_name = _get_proj(cfg, "fn_create_refresh_token", "create_refresh_token")
    default_pw = _get_proj(cfg, "user_default_password", "Test123456")
    editor_role = _get_proj(cfg, "test_user_role", "editor")
    viewer_role = _get_proj(cfg, "viewer_user_role", "viewer")
    admin_role = _get_proj(cfg, "admin_role", "admin")
    fields = _field_mapping(cfg)

    sec = __import__(security_mod, fromlist=["*"])
    hash_password = getattr(sec, fn_hash_name)
    create_access_token = getattr(sec, fn_acc_name)
    create_refresh_token = getattr(sec, fn_ref_name)
    UserModel = import_attr(user_model_path)
    RoleModel = import_attr(role_model_path)
    user_roles = import_attr(user_roles_path)

    def _ts() -> str:
        # 纳秒时间戳: 同一个用例里连着建几个用户也不会重名
        return str(time.time_ns())

    async def _grant(db: AsyncSession, user: Any, role_name: str) -> None:
        """把角色写到 user_roles (权限检查查的就是这张表)"""
        user_id = user.id if hasattr(user, "id") else int(user)
        role = (await db.execute(select(RoleModel.id).where(RoleModel.name == role_name))).scalar_one_or_none()
        if role is None:
            raise RuntimeError(
                "角色 %r 不存在。可用角色见 app/models/reference_data.py; 字典数据由 init_db_sync() 写入" % role_name
            )
        await db.execute(user_roles.insert().values(user_id=user_id, role_id=role))

    async def _create_user(
        db: AsyncSession,
        prefix: str,
        roles: Iterable[str],
        *,
        is_admin: bool = False,
    ) -> TestUser:
        username = "%s_%s" % (prefix, _ts())
        user = UserModel(
            **{
                fields["username"]: username,
                fields["email"]: "%s@test.local" % username,
                fields["password_hash"]: hash_password(default_pw),
                fields["is_active"]: True,
                fields["is_admin"]: is_admin,
            }
        )
        db.add(user)
        await db.flush()
        role_names = list(roles)
        for role_name in role_names:
            await _grant(db, user, role_name)
        await db.commit()
        await db.refresh(user)
        return _make_testuser(user, role_names)

    def _make_testuser(user: Any, roles: List[str]) -> TestUser:
        access_token = create_access_token(user.id, getattr(user, fields["username"], None), roles)
        refresh_token = create_refresh_token(user.id)
        return TestUser(user, access_token, refresh_token, roles, default_pw)

    # ---- fixtures ----
    async def test_user(db_session: AsyncSession, mock_redis_module) -> TestUser:
        return await _create_user(db_session, "pytest_user", [editor_role])

    async def viewer_user(db_session: AsyncSession, mock_redis_module) -> TestUser:
        return await _create_user(db_session, "pytest_viewer", [viewer_role])

    async def admin_user(db_session: AsyncSession, mock_redis_module) -> TestUser:
        return await _create_user(db_session, "pytest_admin", [admin_role], is_admin=True)

    async def roleless_user(db_session: AsyncSession, mock_redis_module) -> TestUser:
        return await _create_user(db_session, "pytest_roleless", [])

    def grant_role():
        return _grant

    registry.register("test_user", test_user, scope="function")
    registry.register("viewer_user", viewer_user, scope="function")
    registry.register("admin_user", admin_user, scope="function")
    registry.register("roleless_user", roleless_user, scope="function")
    registry.register("grant_role", grant_role, scope="function")
    registry._g["TestUser"] = TestUser
