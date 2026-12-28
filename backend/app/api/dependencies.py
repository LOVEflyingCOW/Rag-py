"""FastAPI 依赖注入 — 鉴权 / 当前用户获取

设计原则 (高并发优化):
1. get_current_user 解析 JWT, 并查一次用户表: 账户停用 / 删除 / 降权要立刻生效, 所以
   is_active / is_admin / roles 以数据库为准 (User.roles 是 selectin 加载, 不额外发查询)
2. 权限 (resource:action) 按需查 user_roles: 只有受保护的接口才付这一次查询
3. Token 黑名单检查走 Redis (异步, 精确)
"""

from __future__ import annotations

from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    extract_user_from_token_async,
    is_token_revoked_async,
)
from app.models.database import get_db_dep
from app.models.entities.user import User


security = HTTPBearer(auto_error=False)


class CurrentUser:
    """当前用户对象

    先由 JWT 构造 (user_id / username / jti), 再由 get_current_user 用数据库里的实时状态覆盖
    is_active / is_admin / roles —— 后三者不能信 JWT: 令牌签发之后账户可能被停用、降权,
    而且 roles / admin 声明任何拿着 SECRET_KEY 的人都能随便写。
    """

    __slots__ = ("user_id", "username", "roles", "jti", "is_admin", "is_active")

    def __init__(self, user_id: int, username: str, roles: list, jti: str = ""):
        self.user_id = user_id
        self.username = username
        self.roles = roles or []
        self.jti = jti
        # 未经数据库核对的初值; 只表示「令牌里自称管理员」, 不能用来做权限判断
        self.is_admin = False
        self.is_active = False

    def apply_db_state(self, user: User) -> None:
        """用数据库里的账户状态覆盖 (每个请求都会调用一次)"""
        self.is_active = bool(user.is_active)
        self.is_admin = bool(user.is_admin)
        roles = [role.name for role in (getattr(user, "roles", None) or []) if getattr(role, "name", None)]
        if self.is_admin and "admin" not in roles:
            roles.append("admin")
        self.roles = roles


async def _extract_from_credentials(
    credentials: Optional[HTTPAuthorizationCredentials],
) -> CurrentUser:
    """从 Bearer Token 提取用户信息 (异步, 精确检查 Redis 黑名单)"""
    if credentials is None or not credentials.scheme.lower() == "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未提供有效的认证令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials

    # 异步检查 Redis 黑名单 (精确)
    if await is_token_revoked_async(token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="认证令牌已被撤销",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 异步提取用户信息 (内部也会检查黑名单, 但上面已检查过, 这里主要做 JWT 解码)
    user_info = await extract_user_from_token_async(token)
    if user_info is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="认证令牌无效或已过期",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return CurrentUser(
        user_id=user_info["user_id"],
        username=user_info["username"],
        roles=user_info["roles"],
        jti=user_info.get("jti", ""),
    )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db_dep),
) -> CurrentUser:
    """必须登录 — 解析 JWT 并校验账户实时状态。

    H3 修复：原来只看 JWT，导致用户被停用/删除后，access token 到期前仍可通过接口。
    现在每次都会校验 users.is_active，账户被停用或删除立即返回 401。
    """
    current_user = await _extract_from_credentials(credentials)

    result = await db.execute(select(User).where(User.id == current_user.user_id))
    user = result.scalars().first()
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户不存在或账户已停用",
            headers={"WWW-Authenticate": "Bearer"},
        )

    current_user.apply_db_state(user)
    return current_user


async def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db_dep),
) -> Optional[CurrentUser]:
    """可选登录 — 未登录或账户失效时返回 None。"""
    if credentials is None or credentials.scheme.lower() != "bearer":
        return None
    try:
        token_user = await _extract_from_credentials(credentials)
    except HTTPException:
        return None

    result = await db.execute(select(User).where(User.id == token_user.user_id))
    user = result.scalars().first()
    if user is None or not user.is_active:
        return None

    token_user.apply_db_state(user)
    return token_user


async def get_current_user_from_db(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db_dep),
) -> User:
    """需要实时数据库状态的场景 (管理员校验/账户冻结检查等)

    注意: 此依赖会查询 users 表, 仅在必须时使用.
    """
    token_user = await _extract_from_credentials(credentials)

    result = await db.execute(select(User).where(User.id == token_user.user_id))
    user = result.scalars().first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户不存在",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户账户已停用",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """当前用户必须是管理员 (users.is_admin, 来自数据库)"""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要管理员权限",
        )
    return current_user


# ============================================================
#  RBAC 细粒度权限依赖 (Require Permission)
# ============================================================
# 设计原则 (默认拒绝):
# 1. Admin (users.is_admin) 无条件通过
# 2. 用户的角色 (user_roles) 里有一个拥有 resource:action 权限 → 通过
# 3. 其它一律 403 —— 包括「一个角色都没有」的用户
#
# 以前第 3 条是反过来的: 没有任何角色的用户直接放行所有权限检查。结果是
# 把一个用户的角色删光, 他的权限反而变大了 (比 viewer 还大)。
#
# 权限以数据库里的 user_roles 为准, 不看 JWT 里的 roles 声明 (令牌签发之后角色可能被改过)。
# ============================================================


async def user_has_permission(db: AsyncSession, user_id: int, is_admin: bool, resource: str, action: str) -> bool:
    """用户是否拥有 resource:action 权限"""
    if is_admin:
        return True
    row = (
        await db.execute(
            text(
                "SELECT 1 FROM user_roles ur "
                "JOIN role_permissions rp ON rp.role_id = ur.role_id "
                "JOIN permissions p ON p.id = rp.permission_id "
                "WHERE ur.user_id = :uid AND p.resource = :res AND p.action = :act LIMIT 1"
            ),
            {"uid": user_id, "res": resource, "act": action},
        )
    ).fetchone()
    return row is not None


def _permission_denied(resource: str, action: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="缺少 %s:%s 权限，请联系管理员" % (resource, action),
    )


def require_permission(resource: str, action: str):
    """必须登录，且拥有 resource:action 权限。使用方法:

    @router.post("")
    async def create_kb(
        user: CurrentUser = Depends(require_permission("kb", "create")),
        ...
    ):
        ...
    """

    async def checker(
        current_user: CurrentUser = Depends(get_current_user),
        db: AsyncSession = Depends(get_db_dep),
    ) -> CurrentUser:
        if await user_has_permission(db, current_user.user_id, current_user.is_admin, resource, action):
            return current_user
        raise _permission_denied(resource, action)

    return checker


def optional_permission(resource: str, action: str):
    """允许匿名 (返回 None); 登录了就必须有 resource:action 权限。

    用于「公开知识库匿名可用、登录用户按权限」的接口 (问答、检索)。
    没登录的请求在业务层按公开 / 私有判断能不能访问。
    """

    async def checker(
        current_user: Optional[CurrentUser] = Depends(get_current_user_optional),
        db: AsyncSession = Depends(get_db_dep),
    ) -> Optional[CurrentUser]:
        if current_user is None:
            return None
        if await user_has_permission(db, current_user.user_id, current_user.is_admin, resource, action):
            return current_user
        raise _permission_denied(resource, action)

    return checker


def require_any_role(*roles: str):
    """要求用户拥有任一指定角色 (以数据库里的 user_roles 为准)。

    例: require_any_role("admin", "editor") → 管理员或编辑者可访问
    """

    async def checker(
        current_user: CurrentUser = Depends(get_current_user),
        db: AsyncSession = Depends(get_db_dep),
    ) -> CurrentUser:
        if current_user.is_admin and "admin" in roles:
            return current_user
        placeholders = ",".join([f":r{i}" for i in range(len(roles))])
        params: dict = {f"r{i}": role for i, role in enumerate(roles)}
        params["uid"] = current_user.user_id
        row = (
            await db.execute(
                text(
                    f"SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id "
                    f"WHERE ur.user_id = :uid AND r.name IN ({placeholders}) LIMIT 1"
                ),
                params,
            )
        ).fetchone()
        if row:
            return current_user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要以下角色之一: %s" % ", ".join(roles),
        )

    return checker
