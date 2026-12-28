from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from app.core.security import contains_blocked_input, is_weak_password
from app.models.schemas._compat import PYDANTIC_V2, ORMBaseModel, field_validator


class UserRegister(BaseModel):
    """用户注册请求"""

    username: str = Field(..., min_length=3, max_length=100, description="用户名 (3-100 字符)")
    email: Optional[str] = Field(None, max_length=255, description="邮箱")
    password: str = Field(..., min_length=6, max_length=128, description="密码 (6-128 字符)")
    confirm_password: str = Field(..., description="确认密码")

    @field_validator("password")
    @classmethod
    def password_not_weak(cls, v):
        if is_weak_password(v):
            raise ValueError("密码过于简单，请使用更强的密码")
        return v

    @field_validator("username")
    @classmethod
    def username_no_blocked_input(cls, v):
        if contains_blocked_input(v):
            raise ValueError("用户名包含非法字符")
        return v

    if PYDANTIC_V2:

        @field_validator("confirm_password")
        @classmethod
        def passwords_match(cls, v, info):
            password = info.data.get("password") if info else None
            if password is not None and v != password:
                raise ValueError("两次输入的密码不一致")
            return v

    else:

        @field_validator("confirm_password")
        @classmethod
        def passwords_match(cls, v, values):
            password = values.get("password") if isinstance(values, dict) else None
            if password is not None and v != password:
                raise ValueError("两次输入的密码不一致")
            return v


class UserLogin(BaseModel):
    """用户登录请求"""

    username: str = Field(..., description="用户名")
    password: str = Field(..., description="密码")


class UserInfo(ORMBaseModel):
    """用户信息响应"""

    id: int
    username: str
    email: Optional[str] = None
    is_active: bool
    is_admin: bool
    created_at: datetime
    updated_at: Optional[datetime] = None


class TokenData(BaseModel):
    """Token 响应数据"""

    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    expires_in: int = 900
    user: UserInfo


class UserCreateResponse(BaseModel):
    """注册成功响应"""

    user: UserInfo


class RefreshTokenRequest(BaseModel):
    """Refresh Token 请求"""

    refresh_token: str = Field(..., description="Refresh Token")


class LogoutRequest(BaseModel):
    """登出请求"""

    refresh_token: Optional[str] = Field(None, description="Refresh Token (可选, 同时撤销)")
