"""认证接口: 注册 / 登录 / 刷新 / 登出 / 当前用户

安全要点:
  - 登录失败按「用户名 + 客户端 IP」计数, 连续失败达到 LOGIN_MAX_FAILURES 次后锁定一段时间
  - 用户名不存在、密码错误、账户停用, 对外提示一致, 不让人据此判断某个用户名是否存在
  - 旧算法 (PBKDF2) 的密码哈希在登录成功时自动升级为 Argon2id
  - 注册时不接受 github_ / google_ 前缀的用户名 (三方登录创建的用户用这种前缀)
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_current_user, get_current_user_from_db, get_db_dep
from app.core.client_ip import get_client_ip
from app.core.clock import utcnow
from app.core.config import settings
from app.core.logging import logger
from app.core.security import (
    clear_login_failures,
    create_access_token,
    create_refresh_token,
    extract_user_from_refresh_token_async,
    hash_password,
    hash_token,
    is_login_blocked,
    login_failure_key,
    needs_rehash,
    record_login_failure,
    revoke_token_async,
    verify_password,
)
from app.models.entities.auth import RefreshToken
from app.models.entities.user import User
from app.models.response import ApiResponse
from app.models.schemas import LogoutRequest, RefreshTokenRequest, TokenData, UserInfo, UserLogin, UserRegister


router = APIRouter(prefix="/auth", tags=["认证"])

# 三方登录自动创建的用户使用的用户名前缀, 普通注册不能用
RESERVED_USERNAME_PREFIXES = ("github_", "google_")

# 用户不存在时也做一次哈希校验, 让「用户名不存在」和「密码错误」的响应时间接近
_DUMMY_HASH = hash_password("not-a-real-password-for-timing-equalization")

_INVALID_CREDENTIALS = "用户名或密码错误"


def _invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_INVALID_CREDENTIALS,
        headers={"WWW-Authenticate": "Bearer"},
    )


# ============================================================
#  辅助函数
# ============================================================


async def _save_refresh_token(db: AsyncSession, user_id: int, token: str, request: Request) -> None:
    """将 Refresh Token 哈希后存入数据库"""
    rt = RefreshToken(
        user_id=user_id,
        token_hash=hash_token(token),
        device_info=request.headers.get("User-Agent", "")[:500] if request else None,
        ip_address=get_client_ip(request)[:45] if request else None,
        expires_at=utcnow() + timedelta(days=settings.JWT_REFRESH_EXPIRE_DAYS),
    )
    db.add(rt)
    await db.commit()


async def _revoke_refresh_token(db: AsyncSession, token: str) -> bool:
    """撤销 Refresh Token"""
    token_h = hash_token(token)
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_h))
    rt = result.scalars().first()
    if rt and rt.revoked_at is None:
        rt.revoked_at = utcnow()
        await db.commit()
        return True
    return False


async def _is_refresh_token_valid(db: AsyncSession, token: str) -> bool:
    """检查 Refresh Token 是否在数据库中且未撤销"""
    token_h = hash_token(token)
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_h))
    rt = result.scalars().first()
    if rt is None:
        return False
    return rt.revoked_at is None and rt.expires_at > utcnow()


def _get_user_roles(user: User) -> list:
    """用户实际拥有的角色名 (来自 user_roles); 管理员额外带上 admin。

    没有角色的用户就是空列表 —— 以前会回退成 ["editor"], 让没有任何角色的用户在令牌里看起来像编辑者。
    """
    role_names = []
    for role in getattr(user, "roles", None) or []:
        name = getattr(role, "name", None)
        if name:
            role_names.append(name)
    if user.is_admin and "admin" not in role_names:
        role_names.append("admin")
    return role_names


async def _assign_default_role(db: AsyncSession, user: User, role_name: str = "editor") -> None:
    """为新注册用户分配默认角色（写入 user_roles 关联表）

    幂等：如果用户已拥有任意角色，则跳过。
    """
    from sqlalchemy import text

    has = (await db.execute(text("SELECT 1 FROM user_roles WHERE user_id = :uid LIMIT 1"), {"uid": user.id})).fetchone()
    if has:
        return

    role_row = (await db.execute(text("SELECT id FROM roles WHERE name = :n LIMIT 1"), {"n": role_name})).fetchone()
    if not role_row:
        logger.warning("default role %r not found; user %d has no role", role_name, user.id)
        return
    await db.execute(
        text("INSERT INTO user_roles (user_id, role_id) VALUES (:uid, :rid)"), {"uid": user.id, "rid": role_row[0]}
    )
    await db.commit()


def _issue_tokens(db: AsyncSession, user: User, request: Request) -> TokenData:
    """为用户签发一对新令牌"""
    roles = _get_user_roles(user)
    return TokenData(
        access_token=create_access_token(user.id, user.username, roles),
        refresh_token=create_refresh_token(user.id),
        expires_in=settings.JWT_ACCESS_EXPIRE_MINUTES * 60,
        user=UserInfo.from_orm(user),
    )


# ============================================================
#  注册
# ============================================================


@router.post("/register", response_model=ApiResponse[TokenData])
async def register(payload: UserRegister, request: Request, db: AsyncSession = Depends(get_db_dep)):
    """用户注册 — 注册成功后直接返回双 Token (自动登录)"""
    username = payload.username.strip().lower()
    if username.startswith(RESERVED_USERNAME_PREFIXES):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="用户名不能以 %s 开头（这些前缀留给第三方登录）" % " / ".join(RESERVED_USERNAME_PREFIXES),
        )

    existing_user = (await db.execute(select(User).where(User.username == payload.username))).scalars().first()
    if existing_user is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="用户名已被占用")

    if payload.email:
        existing_email = (await db.execute(select(User).where(User.email == payload.email))).scalars().first()
        if existing_email is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邮箱已被注册")

    user = User(
        username=payload.username,
        email=payload.email,
        password_hash=hash_password(payload.password),
        is_active=True,
        is_admin=False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    # 新用户分配 editor 默认角色 (没有角色的用户在权限检查里是默认拒绝的)
    await _assign_default_role(db, user, "editor")
    await db.refresh(user)

    token_data = _issue_tokens(db, user, request)
    await _save_refresh_token(db, user.id, token_data.refresh_token, request)
    return ApiResponse[TokenData](data=token_data)


# ============================================================
#  登录
# ============================================================


@router.post("/login", response_model=ApiResponse[TokenData])
async def login(payload: UserLogin, request: Request, db: AsyncSession = Depends(get_db_dep)):
    """用户登录 — 返回双 Token (Access + Refresh)

    同一个「用户名 + IP」连续失败太多次会被暂时锁定 (HTTP 429, Retry-After 给出剩余秒数)。
    """
    failure_key = login_failure_key(payload.username, get_client_ip(request))
    blocked, retry_after = await is_login_blocked(failure_key)
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="登录失败次数过多，请 %d 秒后再试" % retry_after,
            headers={"Retry-After": str(retry_after)},
        )

    user = (await db.execute(select(User).where(User.username == payload.username))).scalars().first()
    if user is None:
        # 用户不存在: 也做一次哈希校验, 避免从响应时间判断用户名是否存在
        verify_password(payload.password, _DUMMY_HASH)
        await record_login_failure(failure_key)
        raise _invalid_credentials()

    if not verify_password(payload.password, user.password_hash):
        await record_login_failure(failure_key)
        logger.warning("login failed for user %d from %s", user.id, get_client_ip(request))
        raise _invalid_credentials()

    # 密码正确之后才告诉调用者账户已停用 (否则可以借此判断哪些用户名存在)
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账户已停用，请联系管理员")

    await clear_login_failures(failure_key)

    # 旧算法 (PBKDF2) 的哈希: 密码是对的, 升级成 Argon2id
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(payload.password)
        await db.commit()
        logger.info("upgraded password hash for user %d", user.id)

    token_data = _issue_tokens(db, user, request)
    await _save_refresh_token(db, user.id, token_data.refresh_token, request)
    return ApiResponse[TokenData](data=token_data)


# ============================================================
#  刷新 Token
# ============================================================


@router.post("/refresh", response_model=ApiResponse[TokenData])
async def refresh_token_endpoint(
    payload: RefreshTokenRequest, request: Request, db: AsyncSession = Depends(get_db_dep)
):
    """用 Refresh Token 换取新的双 Token (轮换: 旧的 Refresh Token 失效)"""
    rt_info = await extract_user_from_refresh_token_async(payload.refresh_token)
    if rt_info is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh Token 无效或已过期")

    if not await _is_refresh_token_valid(db, payload.refresh_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh Token 已被撤销")

    user = (await db.execute(select(User).where(User.id == rt_info["user_id"]))).scalars().first()
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或已停用")

    # 轮换: 撤销旧的 Refresh Token (数据库 + Redis 黑名单)
    await _revoke_refresh_token(db, payload.refresh_token)
    await revoke_token_async(payload.refresh_token, ttl=settings.JWT_REFRESH_EXPIRE_DAYS * 86400)

    token_data = _issue_tokens(db, user, request)
    await _save_refresh_token(db, user.id, token_data.refresh_token, request)
    return ApiResponse[TokenData](data=token_data)


# ============================================================
#  登出
# ============================================================


@router.post("/logout", response_model=ApiResponse)
async def logout(
    payload: LogoutRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """登出 — 撤销当前 Access Token; 带了 refresh_token 时一并撤销"""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        await revoke_token_async(auth_header[7:], ttl=settings.JWT_ACCESS_EXPIRE_MINUTES * 60)

    if payload.refresh_token:
        await _revoke_refresh_token(db, payload.refresh_token)
        await revoke_token_async(payload.refresh_token, ttl=settings.JWT_REFRESH_EXPIRE_DAYS * 86400)

    return ApiResponse(message="登出成功")


# ============================================================
#  获取当前用户
# ============================================================


@router.get("/me", response_model=ApiResponse[UserInfo])
async def get_me(current_user: User = Depends(get_current_user_from_db)):
    """获取当前登录用户信息 — 需要从数据库读取完整用户对象"""
    return ApiResponse[UserInfo](data=UserInfo.from_orm(current_user))


__all__ = ["router", "_assign_default_role", "_get_user_roles", "_save_refresh_token", "RESERVED_USERNAME_PREFIXES"]
