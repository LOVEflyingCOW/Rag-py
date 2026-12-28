"""鉴权相关实体模型

包含:
- RefreshToken: Refresh Token 存储 (支持轮换和撤销)
- Role / Permission / role_permissions / user_roles: RBAC
- AuditLog: 审计日志表
"""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship

from app.core.clock import utcnow
from app.models.database import Base


# ============================================================
#  关联表
# ============================================================

role_permissions = Table(
    "role_permissions",
    Base.metadata,
    Column("role_id", Integer, ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
    Column("permission_id", Integer, ForeignKey("permissions.id", ondelete="CASCADE"), primary_key=True),
)

user_roles = Table(
    "user_roles",
    Base.metadata,
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("role_id", Integer, ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
)


# ============================================================
#  RefreshToken
# ============================================================


class RefreshToken(Base):
    """Refresh Token — 支持轮换和撤销"""

    __tablename__ = "refresh_tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(128), unique=True, nullable=False, index=True)  # SHA-256 摘要
    device_info = Column(String(500), nullable=True)
    ip_address = Column(String(45), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)  # 非空 = 已撤销
    created_at = Column(DateTime, server_default=func.now())

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None and self.expires_at > utcnow()


# ============================================================
#  Role
# ============================================================


class Role(Base):
    """角色表"""

    __tablename__ = "roles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), unique=True, nullable=False)  # admin / editor / viewer
    description = Column(String(200), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    permissions = relationship("Permission", secondary=role_permissions, lazy="selectin")


# ============================================================
#  Permission
# ============================================================


class Permission(Base):
    """权限表 — 资源 + 操作的细粒度权限"""

    __tablename__ = "permissions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    resource = Column(String(50), nullable=False)  # kb / document / conversation / user
    action = Column(String(50), nullable=False)  # create / read / update / delete / use
    description = Column(String(200), nullable=True)

    __table_args__ = (
        # (resource, action) 唯一。以前这里是 Django 风格的 `class Config: unique_together`,
        # SQLAlchemy 不认识, 所以表上一直没有约束, 并发启动时会插出重复的权限行。
        UniqueConstraint("resource", "action", name="uq_permissions_resource_action"),
    )


# ============================================================
#  AuditLog
# ============================================================


class AuditLog(Base):
    """审计日志表 — 记录所有 API 调用"""

    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=True, index=True)
    username = Column(String(100), nullable=True)
    method = Column(String(10), nullable=False)  # GET/POST/PUT/DELETE
    path = Column(String(500), nullable=False, index=True)
    status_code = Column(Integer, nullable=False)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(500), nullable=True)
    request_body = Column(Text, nullable=True)  # 脱敏后的请求体摘要
    response_time_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), index=True)


# ============================================================
#  IntegrationChannel — 外部集成渠道的访问令牌 (webhook)
# ============================================================


class IntegrationChannel(Base):
    """一条渠道配置 = 一个随机令牌。库里只存令牌的 SHA-256, 明文只在创建时返回一次。

    令牌是随机生成的 (不是从 SECRET_KEY 和日期算出来的), 所以:
      - 拿不到数据库就伪造不出令牌
      - 每个渠道一个令牌, 可以单独吊销
      - 默认不过期; 要过期就设 expires_at
    """

    __tablename__ = "integration_channels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    knowledge_base_id = Column(
        Integer, ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    channel = Column(String(32), nullable=False, default="generic_http")  # generic_http / shopify / ...
    label = Column(String(100), nullable=True)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)  # sha256(明文令牌)
    token_hint = Column(String(12), nullable=False)  # 明文令牌的前几位, 仅用于在列表里辨认
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    expires_at = Column(DateTime, nullable=True)  # NULL = 不过期
    last_used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow, server_default=func.now())


__all__ = [
    "RefreshToken",
    "Role",
    "Permission",
    "AuditLog",
    "IntegrationChannel",
    "role_permissions",
    "user_roles",
]
