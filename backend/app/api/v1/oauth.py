"""OAuth2 三方登录 — GitHub / Google

流程 (授权码模式, 令牌不出现在 URL 里):
  1. GET  /oauth/{provider}/login      生成 state (防 CSRF) + nonce, 写入 HttpOnly Cookie, 重定向到三方授权页
  2. 三方回调 GET /oauth/{provider}/callback?code=...&state=...
       - 校验 state (一次性, 5 分钟有效) 并要求和 Cookie 里的值一致 → 绑定到发起登录的那个浏览器
       - 用 code 换 access_token, 取用户信息
       - 按 (provider, 三方用户 ID) 查 oauth_accounts 绑定; 没有就建本地用户并绑定
       - 签发一个 60 秒有效、只能用一次的授权码, 重定向回前端: {frontend}/oauth/callback?code=...
  3. POST /oauth/token {code}          前端用授权码换取 access_token / refresh_token

对比旧实现修掉的问题:
  - 以前按用户名 (github_<id>) 查找本地用户, 而注册接口又允许注册这种用户名 → 可以抢注
  - 以前 access_token / refresh_token 直接放在重定向 URL 上 → 进浏览器历史、代理日志、Referer
  - 以前 state 没有绑定浏览器
"""

from __future__ import annotations

import base64
import json
import secrets
import time
import uuid

from datetime import timedelta
from typing import Dict, Optional, Tuple

import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db_dep
from app.api.v1.auth import _assign_default_role, _get_user_roles, _save_refresh_token
from app.core.clock import utcnow
from app.core.config import settings
from app.core.logging import logger
from app.core.redis import get_redis_client, is_redis_available
from app.core.security import create_access_token, create_refresh_token, hash_password, hash_token
from app.models.entities.oauth import OAuthAccount, OAuthAuthCode
from app.models.entities.user import User
from app.models.response import ApiResponse
from app.models.schemas import TokenData, UserInfo


router = APIRouter(prefix="/oauth", tags=["OAuth2"])

# state 的有效期 (秒)
_STATE_TTL = 300
# 一次性授权码的有效期 (秒)
_AUTH_CODE_TTL = 60
# state 写在这个 Cookie 里; 回调时必须和 URL 上的 state 一致
_STATE_COOKIE = "oauth_state"
_STATE_COOKIE_PATH = "/api/v1/oauth"


class OAuthTokenRequest(BaseModel):
    """用授权码换令牌"""

    code: str = Field(..., min_length=20, max_length=200)


# ============================================================
#  state 存储 (Redis; 不可用时用进程内存)
# ============================================================

# state -> (provider, 过期时间戳, nonce)
_auth_state: Dict[str, Tuple[str, float, str]] = {}


def _prune_state() -> None:
    now = time.time()
    expired = [state for state, entry in _auth_state.items() if entry[1] <= now]
    for state in expired:
        _auth_state.pop(state, None)


async def _store_state(state: str, provider: str, nonce: str) -> None:
    _prune_state()
    _auth_state[state] = (provider, time.time() + _STATE_TTL, nonce)
    if is_redis_available():
        redis = get_redis_client()
        if redis:
            await redis.setex(f"oauth:state:{state}", _STATE_TTL, f"{provider}:{nonce}")


async def _consume_state(state: str, provider: str, cookie_state: Optional[str]) -> Optional[str]:
    """校验并消费 state, 返回绑定的 nonce; 无效返回 None。

    要求: 和浏览器 Cookie 里的值一致、未过期、provider 一致。用过即删 (一次性)。
    """
    if not cookie_state or cookie_state != state:
        return None

    nonce: Optional[str] = None
    found = False

    if is_redis_available():
        redis = get_redis_client()
        if redis:
            saved = await redis.get(f"oauth:state:{state}")
            if saved is not None:
                saved_text = saved.decode() if isinstance(saved, bytes) else saved
                saved_provider, _, saved_nonce = saved_text.partition(":")
                if saved_provider == provider:
                    found, nonce = True, (saved_nonce or None)
            await redis.delete(f"oauth:state:{state}")

    _prune_state()
    entry = _auth_state.pop(state, None)
    if entry is not None and entry[0] == provider:
        found = True
        nonce = nonce or entry[2]

    return nonce if found else None


def _extract_id_token_nonce(id_token: str) -> Optional[str]:
    """解码 id_token (JWT) 的 payload 并返回 nonce claim (只用于和本地保存的 nonce 比对)"""
    try:
        parts = id_token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8", errors="ignore"))
        return decoded.get("nonce")
    except Exception:
        return None


def _frontend_callback_url() -> str:
    return (settings.OAUTH_FRONTEND_CALLBACK_URL or "http://localhost:5173/oauth/callback").rstrip("/")


# ============================================================
#  Provider 配置
# ============================================================

PROVIDERS = {
    "github": {
        "auth_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "user_url": "https://api.github.com/user",
        "client_id": settings.OAUTH_GITHUB_CLIENT_ID,
        "client_secret": settings.OAUTH_GITHUB_CLIENT_SECRET,
        "scopes": "read:user user:email",
    },
    "google": {
        "auth_url": "https://accounts.google.com/o/oauth2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "user_url": "https://www.googleapis.com/oauth2/v2/userinfo",
        "client_id": settings.OAUTH_GOOGLE_CLIENT_ID,
        "client_secret": settings.OAUTH_GOOGLE_CLIENT_SECRET,
        "scopes": "openid email profile",
    },
}


def _provider_or_400(provider: str) -> dict:
    if provider not in PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")
    config = PROVIDERS[provider]
    if not config["client_id"]:
        raise HTTPException(
            status_code=400, detail=f"OAuth2 {provider} 未配置 (设置 OAUTH_{provider.upper()}_CLIENT_ID)"
        )
    return config


def _callback_url(provider: str) -> str:
    return f"{settings.OAUTH_REDIRECT_BASE.rstrip('/')}/{provider}/callback"


def _redirect_with_state_cookie(auth_url: str, state: str) -> RedirectResponse:
    response = RedirectResponse(url=auth_url, status_code=302)
    response.set_cookie(
        key=_STATE_COOKIE,
        value=state,
        max_age=_STATE_TTL,
        httponly=True,
        samesite="lax",
        secure=not settings.is_development,
        path=_STATE_COOKIE_PATH,
    )
    return response


# ============================================================
#  登录入口
# ============================================================


@router.get("/{provider}/login")
async def oauth_login(provider: str):
    """重定向到三方授权页"""
    config = _provider_or_400(provider)

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(16)
    await _store_state(state, provider, nonce)

    redirect_uri = _callback_url(provider)
    auth_url = (
        f"{config['auth_url']}"
        f"?client_id={config['client_id']}"
        f"&redirect_uri={redirect_uri}"
        f"&scope={config['scopes']}"
        f"&state={state}"
        f"&response_type=code"
    )
    # OIDC provider (Google) 支持 nonce 参数，在 id_token 中回传校验
    if provider == "google":
        auth_url += f"&nonce={nonce}"

    logger.info("OAuth2 login redirect: provider=%s", provider)
    return _redirect_with_state_cookie(auth_url, state)


# ============================================================
#  回调
# ============================================================


@router.get("/{provider}/callback")
async def oauth_callback(
    provider: str,
    code: str,
    state: str,
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
):
    """三方登录回调: 校验 state → 换 token → 取用户信息 → 绑定本地用户 → 带一次性授权码跳回前端"""
    config = _provider_or_400(provider)

    # 1. 校验 state (防 CSRF; 绑定到发起登录的浏览器)
    nonce = await _consume_state(state, provider, request.cookies.get(_STATE_COOKIE))
    if nonce is None:
        raise HTTPException(status_code=400, detail="Invalid or expired state")

    # 2. 换取 access_token; 3. 获取用户信息
    token_data = {
        "client_id": config["client_id"],
        "client_secret": config["client_secret"],
        "code": code,
        "redirect_uri": _callback_url(provider),
        "grant_type": "authorization_code",
    }
    async with httpx.AsyncClient(timeout=15) as client:
        token_resp = await client.post(config["token_url"], data=token_data, headers={"Accept": "application/json"})
        if token_resp.status_code != 200:
            logger.error("OAuth token exchange failed: HTTP %d", token_resp.status_code)
            raise HTTPException(status_code=400, detail="Token exchange failed")
        token_json = token_resp.json()
        oauth_access_token = token_json.get("access_token")
        if not oauth_access_token:
            raise HTTPException(status_code=400, detail="No access_token in response")

        # OIDC nonce 校验: Google 必须回传 id_token, 且其中的 nonce 要和我们发起登录时生成的一致
        # (以前没有 id_token 时直接跳过校验 —— 回传内容是可以被构造的, 跳过等于没校验)
        id_token = token_json.get("id_token")
        if provider == "google" and (not id_token or _extract_id_token_nonce(id_token) != nonce):
            raise HTTPException(status_code=400, detail="Invalid OIDC nonce")

        user_resp = await client.get(config["user_url"], headers={"Authorization": f"Bearer {oauth_access_token}"})
        if user_resp.status_code != 200:
            logger.error("OAuth user info failed: HTTP %d", user_resp.status_code)
            raise HTTPException(status_code=400, detail="Failed to get user info")
        user_info = user_resp.json()

    # 4. 提取三方身份
    if provider == "github":
        oauth_id = str(user_info.get("id") or "")
    else:
        oauth_id = str(user_info.get("id") or user_info.get("sub") or "")
    email = (user_info.get("email") or "").strip() or None
    if not oauth_id:
        raise HTTPException(status_code=400, detail="Failed to extract user ID")

    # 5. 查找绑定; 没有就创建本地用户并绑定
    user = await _resolve_user(db, provider, oauth_id, email)

    # 6. 签发一次性授权码 (令牌本身不进 URL)
    raw_code = secrets.token_urlsafe(32)
    db.add(
        OAuthAuthCode(
            code_hash=hash_token(raw_code),
            user_id=user.id,
            expires_at=utcnow() + timedelta(seconds=_AUTH_CODE_TTL),
        )
    )
    await db.commit()

    response = RedirectResponse(url=f"{_frontend_callback_url()}?code={raw_code}", status_code=302)
    response.delete_cookie(_STATE_COOKIE, path=_STATE_COOKIE_PATH)
    return response


async def _resolve_user(db: AsyncSession, provider: str, oauth_id: str, email: Optional[str]) -> User:
    """按 (provider, 三方用户 ID) 找绑定的本地用户; 第一次登录时创建"""
    account = (
        (
            await db.execute(
                select(OAuthAccount).where(OAuthAccount.provider == provider, OAuthAccount.provider_uid == oauth_id)
            )
        )
        .scalars()
        .first()
    )

    if account is not None:
        user = await db.get(User, account.user_id)
        if user is not None:
            if not user.is_active:
                raise HTTPException(status_code=403, detail="账户已停用")
            return user
        # 绑定指向的用户已经不存在: 丢掉这条绑定, 重新建
        await db.delete(account)
        await db.flush()

    user = User(
        username=f"{provider}_{oauth_id}",
        email=email,
        password_hash=hash_password(uuid.uuid4().hex),  # 随机密码 (三方登录的用户不走密码登录)
        is_active=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        # 用户名被占用 (老版本允许手工注册 github_xxx / google_xxx 这种保留前缀的用户名)。
        # 不能悄悄复用那个本地账号 —— 那等于凭一个三方身份接管了别人的账号。
        await db.rollback()
        logger.error("OAuth username conflict for provider=%s: %s", provider, type(exc).__name__)
        raise HTTPException(status_code=409, detail="登录失败：用户名冲突，请联系管理员处理") from exc
    db.add(OAuthAccount(provider=provider, provider_uid=oauth_id, user_id=user.id))
    await db.commit()
    await db.refresh(user)

    # 和普通注册一样分配默认角色 (没有角色的用户在权限检查里是默认拒绝的)
    await _assign_default_role(db, user, "editor")
    await db.refresh(user)
    logger.info("OAuth2 user created: provider=%s user_id=%d", provider, user.id)
    return user


# ============================================================
#  用授权码换令牌
# ============================================================


@router.post("/token", response_model=ApiResponse[TokenData])
async def oauth_token(payload: OAuthTokenRequest, request: Request, db: AsyncSession = Depends(get_db_dep)):
    """前端在回调页调用: 用一次性授权码换取 access_token / refresh_token"""
    auth_code = (
        (await db.execute(select(OAuthAuthCode).where(OAuthAuthCode.code_hash == hash_token(payload.code))))
        .scalars()
        .first()
    )
    # 一次性: 用过或过期都不行
    if auth_code is None or auth_code.used_at is not None or auth_code.expires_at <= utcnow():
        raise HTTPException(status_code=400, detail="授权码无效或已过期")

    user = await db.get(User, auth_code.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=403, detail="用户不存在或账户已停用")

    auth_code.used_at = utcnow()
    await db.commit()

    token_data = TokenData(
        access_token=create_access_token(user.id, user.username, _get_user_roles(user)),
        refresh_token=create_refresh_token(user.id),
        expires_in=settings.JWT_ACCESS_EXPIRE_MINUTES * 60,
        user=UserInfo.from_orm(user),
    )
    await _save_refresh_token(db, user.id, token_data.refresh_token, request)
    return ApiResponse[TokenData](data=token_data)


# ============================================================
#  查询 OAuth 配置状态
# ============================================================


@router.get("/status")
async def oauth_status():
    """已配置的 OAuth provider 和前端回调地址"""
    available = [provider for provider, config in PROVIDERS.items() if config["client_id"]]
    return {
        "available_providers": available,
        "configured": len(available) > 0,
        "frontend_callback_url": _frontend_callback_url(),
        "token_endpoint": "/api/v1/oauth/token",
    }


__all__ = ["router"]
