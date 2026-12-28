"""ORM 实体模块包。

必须显式 import 各子模块，以便 SQLAlchemy 正确扫描 relationship 中
以字符串引用的类名（如 relationship("KnowledgeBase")）。
"""

from .auth import AuditLog, IntegrationChannel, Permission, RefreshToken, Role, role_permissions, user_roles
from .conversation import ChatMessageRecord, Conversation
from .document import Document, DocumentChunk
from .knowledge_base import KnowledgeBase
from .oauth import OAuthAccount, OAuthAuthCode
from .tenant import Tenant
from .user import User


__all__ = [
    "Tenant",
    "User",
    "KnowledgeBase",
    "Document",
    "DocumentChunk",
    "Conversation",
    "ChatMessageRecord",
    "RefreshToken",
    "Role",
    "Permission",
    "AuditLog",
    "IntegrationChannel",
    "OAuthAccount",
    "OAuthAuthCode",
    "role_permissions",
    "user_roles",
]
