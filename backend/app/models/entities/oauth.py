"""OAuth 三方登录相关实体

- OAuthAccount: 三方账号 (provider + 该平台上的用户 ID) 与本地用户的绑定
- OAuthAuthCode: 回调成功后签发的一次性授权码, 前端用它换取令牌
"""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import relationship

from app.core.clock import utcnow
from app.models.database import Base


class OAuthAccount(Base):
    """三方账号绑定

    以前是「用用户名 github_<id> 找本地用户」, 而注册接口又允许注册这种用户名,
    于是有人可以先抢注某个 GitHub 用户的用户名, 等对方用 GitHub 登录时就登进了抢注者的账号。
    改成独立的绑定表后, 三方身份和本地用户名不再有任何关系。
    """

    __tablename__ = "oauth_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(20), nullable=False)  # github / google
    provider_uid = Column(String(191), nullable=False)  # 三方平台上的用户 ID
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=utcnow, server_default=func.now())

    user = relationship("User")

    __table_args__ = (UniqueConstraint("provider", "provider_uid", name="uq_oauth_accounts_provider_uid"),)


class OAuthAuthCode(Base):
    """一次性授权码 (有效期 60 秒, 只能用一次)

    回调接口不再把 access_token / refresh_token 放在重定向 URL 上 (会进浏览器历史、代理日志、
    Referer), 而是只带一个短效授权码跳回前端; 前端再用它调用 POST /oauth/token 换取令牌。
    库里只存授权码的 SHA-256。
    """

    __tablename__ = "oauth_auth_codes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code_hash = Column(String(64), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # 发起登录时带来的前端地址 (经过白名单校验), 换令牌时校验一致
    redirect_uri = Column(String(500), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow, server_default=func.now())


__all__ = ["OAuthAccount", "OAuthAuthCode"]
