"""phase3 ext: RBAC seed data

Revision ID: f1a2c3d4e5f6
Revises: d83ae09cb032
Create Date: 2026-08-15 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op


revision: str = "f1a2c3d4e5f6"
down_revision: Union[str, None] = "d83ae09cb032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 默认角色与权限配置 —— 首次迁移时写入
DEFAULT_ROLES = ["admin", "editor", "viewer"]

# 权限 = (resource, action, description)
DEFAULT_PERMISSIONS = [
    # knowledge base
    ("kb", "create", "创建知识库"),
    ("kb", "read", "查看知识库"),
    ("kb", "update", "更新知识库"),
    ("kb", "delete", "删除知识库"),
    # document
    ("document", "create", "上传文档"),
    ("document", "read", "查看文档"),
    ("document", "update", "更新文档"),
    ("document", "delete", "删除文档"),
    # conversation
    ("conversation", "create", "创建会话"),
    ("conversation", "read", "查看会话"),
    ("conversation", "delete", "删除会话"),
    # chat / retrieval
    ("chat", "use", "使用聊天问答"),
    ("retrieval", "use", "使用检索接口"),
    # user / admin
    ("user", "manage", "管理用户"),
    ("system", "admin", "系统管理员权限"),
]

# 角色 -> 权限映射
ROLE_PERMISSIONS = {
    "admin": [  # 管理员 — 全部 15 个权限
        ("kb", "create"),
        ("kb", "read"),
        ("kb", "update"),
        ("kb", "delete"),
        ("document", "create"),
        ("document", "read"),
        ("document", "update"),
        ("document", "delete"),
        ("conversation", "create"),
        ("conversation", "read"),
        ("conversation", "delete"),
        ("chat", "use"),
        ("retrieval", "use"),
        ("user", "manage"),
        ("system", "admin"),
    ],
    "editor": [  # 编辑者 — 业务全权限，不含系统管理
        ("kb", "create"),
        ("kb", "read"),
        ("kb", "update"),
        ("kb", "delete"),
        ("document", "create"),
        ("document", "read"),
        ("document", "update"),
        ("document", "delete"),
        ("conversation", "create"),
        ("conversation", "read"),
        ("conversation", "delete"),
        ("chat", "use"),
        ("retrieval", "use"),
    ],
    "viewer": [  # 观察者 — 只读 + 问答
        ("kb", "read"),
        ("document", "read"),
        ("conversation", "read"),
        ("chat", "use"),
        ("retrieval", "use"),
    ],
}


def upgrade() -> None:
    conn = op.get_bind()

    # ---- 1. 角色（幂等，跨 PG / SQLite，且兼容 offline --sql）----
    for role_name in DEFAULT_ROLES:
        conn.execute(
            sa.text(
                "INSERT INTO roles (name, description) "
                "SELECT :name, :desc "
                "WHERE NOT EXISTS (SELECT 1 FROM roles WHERE name = :name)"
            ),
            {"name": role_name, "desc": _role_desc(role_name)},
        )

    # ---- 2. 权限 ----
    for res, act, desc in DEFAULT_PERMISSIONS:
        conn.execute(
            sa.text(
                "INSERT INTO permissions (resource, action, description) "
                "SELECT :r, :a, :d "
                "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = :r AND action = :a)"
            ),
            {"r": res, "a": act, "d": desc},
        )

    # ---- 3. 角色 <-> 权限 关联 ----
    for role_name, perms in ROLE_PERMISSIONS.items():
        for res, act in perms:
            conn.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_id) "
                    "SELECT r.id, p.id "
                    "FROM roles r, permissions p "
                    "WHERE r.name = :role AND p.resource = :res AND p.action = :act "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM role_permissions rp "
                    "  WHERE rp.role_id = r.id AND rp.permission_id = p.id"
                    ")"
                ),
                {"role": role_name, "res": res, "act": act},
            )


def downgrade() -> None:
    # 种子数据不回滚（数据层面）
    pass


def _role_desc(name: str) -> str:
    return {
        "admin": "系统管理员 — 拥有全部权限",
        "editor": "编辑者 — 可创建/修改知识库和文档",
        "viewer": "观察者 — 只读权限，可提问",
    }.get(name, "")
