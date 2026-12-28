"""字典数据: 默认角色、权限、角色-权限对应关系

应用的启动种子 (app.models.database.seed_reference_data) 和 Alembic 迁移
(f1a2c3d4e5f6, 以及之后的调整迁移) 都以这里为准。

权限的写法是 "<resource>:<action>"，对应接口上的 require_permission(resource, action)。
每一条权限都必须有接口在检查它 —— 没有任何接口使用的权限只会让人误以为那里有保护。
"""

from __future__ import annotations

from typing import Dict, List, Tuple


DEFAULT_ROLES = ["admin", "editor", "viewer"]

# (resource, action, 说明)
DEFAULT_PERMISSIONS: List[Tuple[str, str, str]] = [
    ("kb", "create", "创建知识库"),
    ("kb", "read", "查看知识库"),
    ("kb", "update", "更新知识库"),
    ("kb", "delete", "删除知识库"),
    ("document", "create", "上传文档"),
    ("document", "read", "查看文档"),
    ("document", "update", "更新文档"),
    ("document", "delete", "删除文档"),
    ("conversation", "create", "创建会话"),
    ("conversation", "read", "查看会话"),
    ("conversation", "delete", "删除会话"),
    ("chat", "use", "使用聊天问答"),
    ("retrieval", "use", "使用检索接口"),
]

_ALL = [(res, act) for res, act, _ in DEFAULT_PERMISSIONS]

ROLE_PERMISSIONS: Dict[str, List[Tuple[str, str]]] = {
    # 管理员: 全部权限 (另外 users.is_admin 的用户在接口上直接按管理员放行)
    "admin": list(_ALL),
    # 编辑者: 建库、上传、问答、检索
    "editor": list(_ALL),
    # 观察者: 只读 + 问答 / 检索
    "viewer": [
        ("kb", "read"),
        ("document", "read"),
        ("conversation", "read"),
        ("chat", "use"),
        ("retrieval", "use"),
    ],
}

ROLE_DESCRIPTIONS = {
    "admin": "系统管理员 — 拥有全部权限",
    "editor": "编辑者 — 可创建/修改知识库和文档",
    "viewer": "观察者 — 只读权限，可提问",
}


def role_description(name: str) -> str:
    return ROLE_DESCRIPTIONS.get(name, "")
