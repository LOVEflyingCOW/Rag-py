"""Factory Boy 数据工厂单元测试

工厂是所有 API / 集成用例的数据来源, 这里验证的不是「对象造出来了」, 而是「默认值真的能插进库、再读出来,
并且和应用当前的实体模型 / 字典数据对得上」:
  1. 每个工厂的默认行都能 INSERT 并按主键读回 (以前 flush 失败会被吞掉, 用例拿着 id=None 的对象照样通过)
  2. 级联链路 chunk → document → knowledge base → owner 的外键都是真实的行
  3. 角色 / 权限是字典数据: 工厂按名字查已有的行, 不自己发明角色名; 不传角色的用户就是「没有任何权限」
  4. 批量创建 (abatch 10 条, Faker 多样性)
  5. Conversation → ChatMessage 对话链路
  6. UserFactory 密码自动 hash (verify_password 真能过)
  7. RefreshToken / AuditLog 独立实体

读回一律用 Core 查询 (select(表)) 而不是再看一遍 ORM 对象: 同一个主键在 ORM 的 identity map 里就是同一个对象,
再读一次属性什么也证明不了。
"""

from __future__ import annotations

import hashlib

import pytest

from factories.ragpy_factories import (
    AuditLogFactory,
    ChatMessageRecordFactory,
    ConversationFactory,
    DocumentChunkFactory,
    DocumentFactory,
    KnowledgeBaseFactory,
    PermissionFactory,
    RefreshTokenFactory,
    RoleFactory,
    TenantFactory,
    UserFactory,
)
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import user_has_permission
from app.models.entities import (
    AuditLog,
    ChatMessageRecord,
    Conversation,
    Document,
    DocumentChunk,
    KnowledgeBase,
    Permission,
    RefreshToken,
    Role,
    Tenant,
    User,
)
from app.models.reference_data import DEFAULT_PERMISSIONS, DEFAULT_ROLES, ROLE_PERMISSIONS
from app.services.ingestion import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_PROCESSED,
    STATUS_PROCESSING,
    STATUS_SKIPPED,
)


pytestmark = pytest.mark.asyncio

DOCUMENT_STATUSES = (STATUS_PENDING, STATUS_PROCESSING, STATUS_PROCESSED, STATUS_SKIPPED, STATUS_FAILED)


async def _row(db_session, model, row_id) -> dict:
    """按主键读一行 (Core 查询, 不经过 ORM identity map); 不存在返回 {}"""
    table = model.__table__
    row = (await db_session.execute(select(table).where(table.c.id == row_id))).mappings().first()
    return dict(row) if row is not None else {}


async def _user_role_names(db_session, user_id: int) -> set:
    rows = (
        await db_session.execute(
            text("SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id WHERE ur.user_id = :uid"),
            {"uid": user_id},
        )
    ).all()
    return {row[0] for row in rows}


async def _role_permission_pairs(db_session, role_id: int) -> set:
    rows = (
        await db_session.execute(
            text(
                "SELECT p.resource, p.action FROM role_permissions rp "
                "JOIN permissions p ON p.id = rp.permission_id WHERE rp.role_id = :rid"
            ),
            {"rid": role_id},
        )
    ).all()
    return {(row[0], row[1]) for row in rows}


class TestTenantAndUserFactories:
    """最顶层实体：Tenant + User"""

    async def test_tenant_acreate_defaults(self, db_session, tenant_factory):
        """Tenant 单条创建：id 生成、name 唯一、默认 plan 命中三选一, 并且能按主键读回"""
        t = await tenant_factory.acreate(db_session)
        assert t.id is not None
        assert len(t.name) > 0 and "_" in t.name  # 有 uuid 后缀避免重复
        assert t.plan in ("free", "pro", "enterprise")
        assert t.is_active is True

        row = await _row(db_session, Tenant, t.id)
        assert row["name"] == t.name
        assert row["plan"] == t.plan
        assert row["is_active"] is True

    async def test_tenant_override_fields(self, db_session, tenant_factory):
        """手动覆盖字段，确认工厂不乱改"""
        t = await tenant_factory.acreate(
            db_session,
            name="专属租户_测试",
            plan="enterprise",
            max_knowledge_bases=10,
            max_storage_mb=2048,
        )
        assert t.name == "专属租户_测试"
        assert t.plan == "enterprise"
        assert t.max_knowledge_bases == 10
        assert t.max_storage_mb == 2048

        row = await _row(db_session, Tenant, t.id)
        assert (row["name"], row["plan"], row["max_knowledge_bases"], row["max_storage_mb"]) == (
            "专属租户_测试",
            "enterprise",
            10,
            2048,
        )

    async def test_user_acreate_default_password_hashed(self, db_session, user_factory):
        """⭐ 核心：password 虚拟字段 → password_hash 自动 Argon2id hash，且 verify_password 能过"""
        from app.core.security import verify_password

        user = await user_factory.acreate(db_session, username="alice_test", password="MySecret@2025")
        assert user.id is not None
        assert user.username == "alice_test"
        # 不应该存明文！
        assert user.password_hash != "MySecret@2025"
        assert user.password_hash.startswith("$argon2id$")
        # 真的能验证
        assert verify_password("MySecret@2025", user.password_hash) is True
        assert verify_password("WrongPass", user.password_hash) is False

        # 库里存的就是这个 hash (不是明文, 也不是某个占位值)
        row = await _row(db_session, User, user.id)
        assert row["username"] == "alice_test"
        assert row["password_hash"] == user.password_hash
        assert verify_password("MySecret@2025", row["password_hash"]) is True

    async def test_user_with_tenant_cascade(self, db_session, user_factory, tenant_factory):
        """手动分配 tenant：User.tenant_id 应该有值"""
        tenant = await tenant_factory.acreate(db_session)
        user = await user_factory.acreate(db_session, tenant=tenant)
        assert user.tenant_id == tenant.id
        assert (await _row(db_session, User, user.id))["tenant_id"] == tenant.id

    async def test_user_abatch_10_unique(self, db_session, user_factory, faker_seed):
        """批量创建 10 个用户：id、username、email 都唯一, 10 行都在库里"""
        users = await user_factory.abatch(db_session, size=10)
        ids = [u.id for u in users]
        usernames = [u.username for u in users]
        emails = [u.email for u in users]
        assert len(users) == 10
        assert None not in ids
        assert len(set(ids)) == 10, f"id 有重复: {ids}"
        assert len(set(usernames)) == 10, f"username 有重复: {usernames}"
        # users.email 是 unique 列: 重复的话 INSERT 自己就会失败
        assert len(set(emails)) == 10, f"email 有重复: {emails}"

        stored = (await db_session.execute(select(User.id).where(User.id.in_(ids)))).scalars().all()
        assert sorted(stored) == sorted(ids)

    async def test_user_default_has_no_roles_and_no_permissions(self, db_session, user_factory):
        """不传 roles = 没有任何角色。权限默认拒绝: 这样的用户连 kb:read 都没有 (以前会回退成 editor)"""
        user = await user_factory.acreate(db_session)
        assert await _user_role_names(db_session, user.id) == set()
        assert await user_has_permission(db_session, user.id, False, "kb", "read") is False
        assert await user_has_permission(db_session, user.id, False, "chat", "use") is False

    async def test_user_with_role_names_writes_user_roles(self, db_session, user_factory):
        """roles=["editor", "viewer"]: 按名字查 roles 表, 写 user_roles; 权限检查按这些行放行"""
        user = await user_factory.acreate(db_session, roles=["editor", "viewer"])

        assert await _user_role_names(db_session, user.id) == {"editor", "viewer"}
        assert await user_has_permission(db_session, user.id, False, "kb", "create") is True  # editor 可以建库
        assert await user_has_permission(db_session, user.id, False, "kb", "read") is True
        assert await user_has_permission(db_session, user.id, False, "user", "manage") is False

    async def test_user_with_role_objects_writes_user_roles(self, db_session, user_factory, role_factory):
        """roles 也可以直接传 roles 表里的对象"""
        editor = await role_factory.acreate(db_session, name="editor")
        user = await user_factory.acreate(db_session, roles=[editor])
        assert await _user_role_names(db_session, user.id) == {"editor"}

    async def test_user_with_unknown_role_raises_and_inserts_nothing(self, db_session, user_factory):
        """角色名写错不能悄悄建一个没有权限的新角色"""
        with pytest.raises(ValueError, match="nope"):
            await user_factory.acreate(db_session, username="bad_role_user", roles=["nope"])

        rows = (await db_session.execute(text("SELECT COUNT(*) FROM users WHERE username = 'bad_role_user'"))).scalar()
        assert rows == 0


class TestKnowledgeBaseAndDocumentFactories:
    """知识库 + 文档 + 分块级联链"""

    async def test_kb_auto_creates_owner(self, db_session, knowledge_base_factory):
        """⭐ SubFactory 级联：直接建 KB，owner 是自动建的用户, 库里 knowledge_bases.user_id 指向那一行"""
        kb = await knowledge_base_factory.acreate(db_session, name="级联测试知识库")
        assert kb.id is not None
        assert kb.name == "级联测试知识库"
        assert kb.owner is not None
        assert kb.owner.id is not None
        assert kb.user_id == kb.owner.id

        kb_row = await _row(db_session, KnowledgeBase, kb.id)
        owner_row = await _row(db_session, User, kb.owner.id)
        assert kb_row["name"] == "级联测试知识库"
        assert kb_row["user_id"] == owner_row["id"]

    async def test_kb_owner_can_be_overridden(self, db_session, knowledge_base_factory, user_factory):
        """owner=<User> / user_id=...: 知识库属于指定的用户, 不会再自动建一个新 owner"""
        owner = await user_factory.acreate(db_session)
        kb = await knowledge_base_factory.acreate(db_session, owner=owner, user_id=owner.id)
        assert (await _row(db_session, KnowledgeBase, kb.id))["user_id"] == owner.id
        owner_rows = (await db_session.execute(select(User.id))).scalars().all()
        assert owner_rows == [owner.id]

    @pytest.mark.parametrize("status", DOCUMENT_STATUSES)
    async def test_document_status_values(self, db_session, document_factory, status):
        """显式状态能落库"""
        doc = await document_factory.acreate(db_session, status=status)
        assert (await _row(db_session, Document, doc.id))["status"] == status

    async def test_document_default_status_is_in_state_machine(self, db_session, document_factory):
        """默认状态只能是 pending / processing / processed / skipped / failed 之一 (以前会造出并不存在的 ready)"""
        doc = await document_factory.acreate(db_session)
        assert doc.status in DOCUMENT_STATUSES
        row = await _row(db_session, Document, doc.id)
        assert row["status"] == doc.status
        assert (row["knowledge_base_id"], row["filename"], row["file_type"]) == (
            doc.knowledge_base_id,
            doc.filename,
            doc.file_type,
        )

    async def test_document_and_chunk_full_chain(self, db_session, document_factory, document_chunk_factory):
        """完整链路：Document(级联 KB + User) → 3 个 DocumentChunk, 每一层的行都读回来对外键"""
        doc = await document_factory.acreate(
            db_session, filename="工厂测试_doc.md", content_text="# Hello\n这是一段内容。"
        )
        assert doc.id is not None
        assert doc.knowledge_base_id is not None  # SubFactory 自动建的 KB

        # 手动建 3 个 chunk，关联到同一个 document 和 kb
        chunks = []
        for i in range(3):
            ch = await document_chunk_factory.acreate(
                db_session,
                document=doc,
                document_id=doc.id,
                knowledge_base_id=doc.knowledge_base_id,
                chunk_index=i,
                content=f"段落 {i}: 这是文档分块的内容。",
            )
            chunks.append(ch)

        # 验证外键
        for c in chunks:
            assert c.id is not None
            assert c.document_id == doc.id
            assert c.knowledge_base_id == doc.knowledge_base_id
        chunk_ids = {c.id for c in chunks}
        assert len(chunk_ids) == 3
        chunk_indices = sorted([c.chunk_index for c in chunks])
        assert chunk_indices == [0, 1, 2]

        # chunk → document → knowledge base → owner: 逐行读回, 外键必须首尾相接
        doc_row = await _row(db_session, Document, doc.id)
        kb_row = await _row(db_session, KnowledgeBase, doc_row["knowledge_base_id"])
        owner_row = await _row(db_session, User, kb_row["user_id"])
        assert doc_row["filename"] == "工厂测试_doc.md"
        assert doc_row["content_text"] == "# Hello\n这是一段内容。"
        assert owner_row["id"] == kb_row["user_id"]

        stored = (
            (
                await db_session.execute(
                    select(DocumentChunk).where(DocumentChunk.document_id == doc.id).order_by(DocumentChunk.chunk_index)
                )
            )
            .scalars()
            .all()
        )
        assert [(c.id, c.document_id, c.knowledge_base_id, c.chunk_index, c.content) for c in stored] == [
            (c.id, doc.id, kb_row["id"], i, f"段落 {i}: 这是文档分块的内容。") for i, c in enumerate(chunks)
        ]

    async def test_chunk_default_cascades_whole_chain(self, db_session, document_chunk_factory):
        """chunk 工厂默认值: 一次 acreate 级联建出 user / kb / document / chunk 四行, 外键都是真实的
        (以前子对象构造时父对象还没 flush, knowledge_base_id 被插成 NULL, 错误又被吞掉)"""
        chunk = await document_chunk_factory.acreate(db_session)
        chunk_row = await _row(db_session, DocumentChunk, chunk.id)
        assert chunk_row["id"] == chunk.id
        assert chunk_row["knowledge_base_id"] is not None

        doc_row = await _row(db_session, Document, chunk_row["document_id"])
        kb_row = await _row(db_session, KnowledgeBase, doc_row["knowledge_base_id"])
        owner_row = await _row(db_session, User, kb_row["user_id"])
        assert doc_row["id"] == chunk_row["document_id"]
        assert kb_row["id"] == doc_row["knowledge_base_id"]
        assert owner_row["id"] == kb_row["user_id"]
        assert chunk_row["content"] == chunk.content

    @pytest.mark.parametrize("with_embedding", [False, True])
    async def test_chunk_embedding_null_or_list(self, db_session, document_chunk_factory, with_embedding):
        """embedding 列: 允许 NULL (检索时按需补算), 也可以是 list[float]。

        PostgreSQL 上它是固定维度的 pgvector 列, 所以向量必须和 EMBEDDING_DEFAULT_DIM 一样长;
        取小整数是为了在 float32 里也精确可表示。
        """
        from app.core.config import settings

        expected = [float(i % 7) for i in range(settings.EMBEDDING_DEFAULT_DIM)] if with_embedding else None
        chunk = await document_chunk_factory.acreate(db_session, embedding=expected)
        row = await _row(db_session, DocumentChunk, chunk.id)
        stored = row["embedding"]
        assert (None if stored is None else [float(value) for value in stored]) == expected

    async def test_chunk_same_document_and_index_is_rejected(self, db_session, document_chunk_factory):
        """(document_id, chunk_index) 唯一约束是数据库在管: 违反了工厂要把 IntegrityError 抛出来, 不能吞掉"""
        first = await document_chunk_factory.acreate(db_session, commit=True)
        document_id, chunk_index, first_id = first.document_id, first.chunk_index, first.id
        with pytest.raises(IntegrityError):
            await document_chunk_factory.acreate(
                db_session, document=first.document, document_id=document_id, chunk_index=chunk_index
            )
        # 只有第一次那一行, 第二次没有进库 (失败后的回滚不影响已经提交的那一行)
        count = (
            (
                await db_session.execute(
                    select(DocumentChunk.id).where(
                        DocumentChunk.document_id == document_id, DocumentChunk.chunk_index == chunk_index
                    )
                )
            )
            .scalars()
            .all()
        )
        assert count == [first_id]


class TestConversationAndMessageFactories:
    async def test_conversation_with_owner_and_kb(self, db_session, conversation_factory):
        """默认 ConversationFactory 会级联创建 owner + knowledge_base, 并且知识库属于会话的所有者
        (会话服务要求发起人对目标知识库有读权限)"""
        conv = await conversation_factory.acreate(db_session)
        assert conv.id is not None
        assert conv.owner is not None and conv.owner.id is not None
        assert conv.knowledge_base is not None and conv.knowledge_base.id is not None
        assert conv.user_id == conv.owner.id
        assert conv.knowledge_base_id == conv.knowledge_base.id

        conv_row = await _row(db_session, Conversation, conv.id)
        kb_row = await _row(db_session, KnowledgeBase, conv_row["knowledge_base_id"])
        assert conv_row["user_id"] == kb_row["user_id"]

    async def test_chat_messages_in_conversation(self, db_session, conversation_factory, chat_message_record_factory):
        conv = await conversation_factory.acreate(db_session)
        # user + assistant + user 三轮对话
        roles = ["user", "assistant", "user"]
        contents = ["你好", "你好呀，有什么可以帮你？", "帮我总结一下文档"]
        for role, content in zip(roles, contents):
            await chat_message_record_factory.acreate(
                db_session,
                conversation=conv,
                conversation_id=conv.id,
                role=role,
                content=content,
            )

        stored = (
            (
                await db_session.execute(
                    select(ChatMessageRecord)
                    .where(ChatMessageRecord.conversation_id == conv.id)
                    .order_by(ChatMessageRecord.id)
                )
            )
            .scalars()
            .all()
        )
        assert [(m.role, m.content) for m in stored] == list(zip(roles, contents))

    async def test_chat_message_default_roles_are_user_or_assistant(self, db_session, chat_message_record_factory):
        """服务端只会写 user / assistant 两种角色, 工厂默认值也应该只有这两种"""
        messages = await chat_message_record_factory.abatch(db_session, size=6)
        assert {m.role for m in messages} <= {"user", "assistant"}
        assert all(m.id is not None for m in messages)


class TestAuthAndAuditFactories:
    """角色 / 权限 (字典数据) + RefreshToken / AuditLog"""

    @staticmethod
    def _seed_description(resource: str, action: str) -> str:
        return next(description for res, act, description in DEFAULT_PERMISSIONS if (res, act) == (resource, action))

    async def test_permission_factory_returns_seeded_row(self, db_session, permission_factory):
        """(kb, create) 是字典数据里的一条: 工厂返回的就是已经种下的那一行, 不会再插一条"""
        before = (
            (
                await db_session.execute(
                    select(Permission.id).where(Permission.resource == "kb", Permission.action == "create")
                )
            )
            .scalars()
            .all()
        )
        assert len(before) == 1
        permission = await permission_factory.acreate(db_session, resource="kb", action="create")
        assert permission.id in before
        assert await _row(db_session, Permission, permission.id) == {
            "id": permission.id,
            "resource": "kb",
            "action": "create",
            "description": self._seed_description("kb", "create"),
        }

    async def test_permission_factory_default_is_a_seeded_pair(self, db_session, permission_factory):
        """不给参数: 随机取一条字典里真实存在的权限 (resource / action 是配套的), 返回的也是种下的那一行"""
        permission = await permission_factory.acreate(db_session)
        assert (permission.resource, permission.action) in {(r, a) for r, a, _ in DEFAULT_PERMISSIONS}
        assert await _row(db_session, Permission, permission.id) == {
            "id": permission.id,
            "resource": permission.resource,
            "action": permission.action,
            "description": self._seed_description(permission.resource, permission.action),
        }

    async def test_permission_factory_new_pair_is_created_once(self, db_session, permission_factory):
        """字典里没有的权限: 第一次新建, 第二次按 (resource, action) 找回同一行"""
        first = await permission_factory.acreate(db_session, resource="factory_test_report", action="export")
        second = await permission_factory.acreate(db_session, resource="factory_test_report", action="export")
        assert first.id == second.id
        rows = (
            (await db_session.execute(select(Permission.id).where(Permission.resource == "factory_test_report")))
            .scalars()
            .all()
        )
        assert rows == [first.id]

    async def test_permission_factory_rejects_half_given_unknown(self, db_session, permission_factory):
        """只给一半且字典里没有匹配项: 报错, 而不是拼出一个不存在的组合"""
        with pytest.raises(ValueError, match="no-such-resource"):
            await permission_factory.acreate(db_session, resource="no-such-resource")

    async def test_role_factory_returns_seeded_role_with_permissions(self, db_session, role_factory):
        """name="viewer": 返回字典里种下的 viewer, role_permissions 正好是字典里给 viewer 的那 5 条"""
        role = await role_factory.acreate(db_session, name="viewer")
        assert role.id is not None
        assert role.name == "viewer"
        assert await _row(db_session, Role, role.id) == {
            "id": role.id,
            "name": "viewer",
            "description": "观察者 — 只读权限，可提问",
            "created_at": role.created_at,
        }
        assert await _role_permission_pairs(db_session, role.id) == set(ROLE_PERMISSIONS["viewer"])

    async def test_role_factory_default_is_a_real_role(self, db_session, role_factory):
        """不给名字: 只会取 admin / editor / viewer 之一 (以前还会造出 custom_xxx 这种没有任何权限的角色)"""
        role = await role_factory.acreate(db_session)
        assert role.name in DEFAULT_ROLES
        assert await _role_permission_pairs(db_session, role.id) == set(ROLE_PERMISSIONS[role.name])

    async def test_role_factory_new_role_links_permissions(self, db_session, role_factory):
        """显式给一个新名字才会新建角色; permissions 可以用 'res:action' 或 (res, action), 重复的关联不会插两次"""
        role = await role_factory.acreate(
            db_session, name="factory_test_auditor", permissions=["kb:read", ("document", "delete")]
        )
        assert await _role_permission_pairs(db_session, role.id) == {("kb", "read"), ("document", "delete")}

        again = await role_factory.acreate(
            db_session, name="factory_test_auditor", permissions=["kb:read", "document:create"]
        )
        assert again.id == role.id
        assert await _role_permission_pairs(db_session, role.id) == {
            ("kb", "read"),
            ("document", "delete"),
            ("document", "create"),
        }

    async def test_refresh_token_factory(self, db_session, refresh_token_factory, user_factory):
        # RefreshToken 必须绑定已存在用户（工厂不自动级联建 user）
        user = await user_factory.acreate(db_session, username="rt_user")
        rt = await refresh_token_factory.acreate(
            db_session, user_id=user.id, device_info="Pytest UA", raw_token="raw-token-for-test"
        )
        assert rt.id is not None, "RefreshToken 没 flush 成功，id=None"
        assert rt.user_id == user.id
        assert rt.token_hash and len(rt.token_hash) == 64  # SHA-256 = 64 hex chars
        assert rt.token_hash == hashlib.sha256(b"raw-token-for-test").hexdigest()
        assert rt.revoked_at is None  # 默认未撤销
        assert rt.is_active is True

        row = await _row(db_session, RefreshToken, rt.id)
        assert (row["user_id"], row["token_hash"], row["revoked_at"], row["device_info"]) == (
            user.id,
            rt.token_hash,
            None,
            "Pytest UA",
        )

    async def test_refresh_token_factory_requires_user(self, db_session, refresh_token_factory):
        """不传 user_id: NOT NULL 约束要抛给用例 (以前被吞掉, 返回一个没进库的对象)"""
        with pytest.raises(IntegrityError):
            await refresh_token_factory.acreate(db_session)

    async def test_audit_log_factory(self, db_session, audit_log_factory):
        logs = await audit_log_factory.abatch(db_session, size=5)
        assert len(logs) == 5
        # 每个 log 的 method、status_code 应该是枚举值之一
        for log in logs:
            assert log.method in ("GET", "POST", "PUT", "DELETE", "PATCH")
            assert log.status_code in (200, 201, 204, 400, 401, 403, 404, 500)
            assert log.path.startswith("/")
        for log in logs:
            row = await _row(db_session, AuditLog, log.id)
            assert (row["method"], row["path"], row["status_code"]) == (log.method, log.path, log.status_code)


# 每个工厂: (工厂类, 实体类, 默认创建时必须由用例提供的参数)
_DEFAULT_ROW_CASES = [
    (TenantFactory, Tenant, {}),
    (UserFactory, User, {}),
    (KnowledgeBaseFactory, KnowledgeBase, {}),
    (DocumentFactory, Document, {}),
    (DocumentChunkFactory, DocumentChunk, {}),
    (ConversationFactory, Conversation, {}),
    (ChatMessageRecordFactory, ChatMessageRecord, {}),
    (RefreshTokenFactory, RefreshToken, {"user_id": "owner"}),
    (RoleFactory, Role, {}),
    (PermissionFactory, Permission, {}),
    (AuditLogFactory, AuditLog, {}),
]


class TestFactoryDefaultsPersist:
    """所有工厂的默认行: 用默认值创建 → 主键已生成 → 按主键读回同一行"""

    @pytest.mark.parametrize(
        "factory_cls, model, required",
        _DEFAULT_ROW_CASES,
        ids=[factory.__name__ for factory, _, _ in _DEFAULT_ROW_CASES],
    )
    async def test_default_row_is_inserted_and_readable(self, db_session, user_factory, factory_cls, model, required):
        kwargs = dict(required)
        if kwargs.get("user_id") == "owner":
            owner = await user_factory.acreate(db_session)
            kwargs["user_id"] = owner.id

        obj = await factory_cls.acreate(db_session, **kwargs)
        assert obj.id is not None, f"{factory_cls.__name__} 默认行没有进库 (id=None)"

        row = await _row(db_session, model, obj.id)
        assert row, f"{model.__name__} id={obj.id} 读不回来"
        assert row["id"] == obj.id
