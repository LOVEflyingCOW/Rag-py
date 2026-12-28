"""integrity constraints, vector index, integration / oauth tables

Revision ID: b7c2e4f6a8d0
Revises: f1a2c3d4e5f6
Create Date: 2026-12-25 10:00:00.000000

这一版迁移做的事:
  1. permissions 加 (resource, action) 唯一约束, 清理历史重复行和没有接口在用的权限
  2. 去掉主键列上多余的索引 (主键本身就有索引)
  3. documents 加 error_message (处理失败的原因)
  4. chunks 加 (document_id, chunk_index) 唯一约束
  5. 向量列改用 HNSW 索引; 删掉从未被写入过的全文检索列 search_vector
  6. 新表: integration_channels (webhook 令牌), oauth_accounts / oauth_auth_codes (三方登录)
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b7c2e4f6a8d0"
down_revision: Union[str, None] = "f1a2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 没有任何接口检查的权限 (见 app/models/reference_data.py)
_UNUSED_PERMISSIONS = [("user", "manage"), ("system", "admin")]

# 主键列上由 `index=True` 多建出来的索引
_REDUNDANT_PK_INDEXES = [
    ("ix_users_id", "users"),
    ("ix_knowledge_bases_id", "knowledge_bases"),
    ("ix_documents_id", "documents"),
    ("ix_chunks_id", "chunks"),
    ("ix_conversations_id", "conversations"),
    ("ix_messages_id", "messages"),
]


def _inspector():
    return sa.inspect(op.get_bind())


def _index_names(table_name: str) -> set:
    return {ix["name"] for ix in _inspector().get_indexes(table_name)}


def _drop_index_if_exists(name: str, table_name: str) -> None:
    if name in _index_names(table_name):
        op.drop_index(name, table_name=table_name)


def _has_column(table_name: str, column_name: str) -> bool:
    return column_name in {c["name"] for c in _inspector().get_columns(table_name)}


def _delete_duplicate_permissions() -> None:
    """同一 (resource, action) 只保留 id 最小的那一行; 顺带删掉没有接口在用的权限。

    SQLite 默认不强制外键, 所以关联表 role_permissions 要先手动清。
    """
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE permission_id IN ("
            "  SELECT id FROM permissions"
            "  WHERE id NOT IN (SELECT MIN(id) FROM permissions GROUP BY resource, action)"
            ")"
        )
    )
    bind.execute(
        sa.text("DELETE FROM permissions WHERE id NOT IN (SELECT MIN(id) FROM permissions GROUP BY resource, action)")
    )
    for resource, action in _UNUSED_PERMISSIONS:
        bind.execute(
            sa.text(
                "DELETE FROM role_permissions WHERE permission_id IN ("
                "  SELECT id FROM permissions WHERE resource = :r AND action = :a)"
            ),
            {"r": resource, "a": action},
        )
        bind.execute(
            sa.text("DELETE FROM permissions WHERE resource = :r AND action = :a"), {"r": resource, "a": action}
        )


def _delete_duplicate_chunks() -> None:
    """同一文档的同一个位置只保留 id 最小的 chunk (唯一约束要求没有重复)"""
    op.get_bind().execute(
        sa.text("DELETE FROM chunks WHERE id NOT IN (SELECT MIN(id) FROM chunks GROUP BY document_id, chunk_index)")
    )


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    # ---- 1. permissions ----
    _delete_duplicate_permissions()
    with op.batch_alter_table("permissions") as batch:
        batch.create_unique_constraint("uq_permissions_resource_action", ["resource", "action"])

    # ---- 1b. 没有任何角色的用户: 分配 viewer ----
    # 权限检查改成了默认拒绝 (没有角色 = 没有权限)。老数据里没有角色的用户原本是「放行一切」的;
    # 给他们最小的只读角色, 既不会突然什么都做不了, 也不会继续拥有不该有的写权限。
    bind.execute(
        sa.text(
            "INSERT INTO user_roles (user_id, role_id) "
            "SELECT u.id, (SELECT id FROM roles WHERE name = 'viewer') "
            "FROM users u "
            "WHERE NOT EXISTS (SELECT 1 FROM user_roles r WHERE r.user_id = u.id)"
        )
    )

    # ---- 2. 主键上的多余索引 ----
    for index_name, table_name in _REDUNDANT_PK_INDEXES:
        _drop_index_if_exists(index_name, table_name)

    # ---- 3. documents.error_message ----
    if not _has_column("documents", "error_message"):
        op.add_column("documents", sa.Column("error_message", sa.Text(), nullable=True))

    # ---- 4 + 5. chunks ----
    if is_pg:
        _drop_index_if_exists("ix_chunks_embedding_cosine", "chunks")
    _drop_index_if_exists("ix_chunks_search_vector", "chunks")
    _delete_duplicate_chunks()
    with op.batch_alter_table("chunks") as batch:
        batch.create_unique_constraint("uq_chunks_document_chunk_index", ["document_id", "chunk_index"])
        if _has_column("chunks", "search_vector"):
            batch.drop_column("search_vector")
    if is_pg:
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_chunks_embedding_hnsw "
            "ON chunks USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
        )

    # ---- 6. 新表 ----
    op.create_table(
        "integration_channels",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("knowledge_base_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("token_hint", sa.String(length=12), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["knowledge_base_id"], ["knowledge_bases.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_integration_channels_knowledge_base_id", "integration_channels", ["knowledge_base_id"], unique=False
    )
    op.create_index("ix_integration_channels_token_hash", "integration_channels", ["token_hash"], unique=True)

    op.create_table(
        "oauth_accounts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("provider_uid", sa.String(length=191), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "provider_uid", name="uq_oauth_accounts_provider_uid"),
    )
    op.create_index("ix_oauth_accounts_user_id", "oauth_accounts", ["user_id"], unique=False)

    op.create_table(
        "oauth_auth_codes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("redirect_uri", sa.String(length=500), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_oauth_auth_codes_code_hash", "oauth_auth_codes", ["code_hash"], unique=True)


def downgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"

    op.drop_index("ix_oauth_auth_codes_code_hash", table_name="oauth_auth_codes")
    op.drop_table("oauth_auth_codes")
    op.drop_index("ix_oauth_accounts_user_id", table_name="oauth_accounts")
    op.drop_table("oauth_accounts")
    op.drop_index("ix_integration_channels_token_hash", table_name="integration_channels")
    op.drop_index("ix_integration_channels_knowledge_base_id", table_name="integration_channels")
    op.drop_table("integration_channels")

    # chunks: 恢复全文检索列和旧的向量索引, 去掉唯一约束
    with op.batch_alter_table("chunks") as batch:
        batch.drop_constraint("uq_chunks_document_chunk_index", type_="unique")
        batch.add_column(
            sa.Column("search_vector", sa.dialects.postgresql.TSVECTOR() if is_pg else sa.Text(), nullable=True)
        )
    if is_pg:
        op.execute("CREATE INDEX IF NOT EXISTS ix_chunks_search_vector ON chunks USING gin (search_vector)")
        _drop_index_if_exists("ix_chunks_embedding_hnsw", "chunks")
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_chunks_embedding_cosine "
            "ON chunks USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100)"
        )

    with op.batch_alter_table("documents") as batch:
        batch.drop_column("error_message")

    for index_name, table_name in _REDUNDANT_PK_INDEXES:
        op.create_index(index_name, table_name, ["id"], unique=False)

    with op.batch_alter_table("permissions") as batch:
        batch.drop_constraint("uq_permissions_resource_action", type_="unique")
    # 被删掉的权限和重复行不恢复 (数据层面)
