"""🟨 RAG-PY 项目实体工厂（适配层）

级联关系图（默认 SubFactory 自动建，也可手动传覆盖）：
  Tenant (1)
    └── User (N)   [tenant_id nullable，兼容老用户]
          ├── KnowledgeBase (N)
          │     └── Document (N)
          │           └── DocumentChunk (N)
          └── Conversation (N)      (默认挂在「会话所有者自己的」知识库上)
                └── ChatMessageRecord (N)
  RefreshToken (N) → User (1)
  Role (N) ↔ Permission (N)  (多对多，role_permissions 关联表)
  User (N) ↔ Role (N)        (多对多，user_roles 关联表)
  AuditLog (独立，不级联，通常直接造)

### 为什么 UserFactory 要自动 hash 密码？
  实体类 User.password_hash 存的是 Argon2id hash，如果测试里直接写：
      await UserFactory.acreate(db_session, password_hash="123456")
  那 security.verify_password("123456", user.password_hash) 永远返回 False，
  所有需要登录的测试（API 层、鉴权层）都会莫名其妙挂。

  所以 UserFactory 增加一个「虚拟字段」 password：
    await UserFactory.acreate(db_session, password="Test@123")
  → 内部自动调用 hash_password("Test@123") 填到 password_hash。
  不传 password 时默认用 `FactoryDefaultPassword123!`（写死一个强密码）。

### 角色 / 权限是字典数据，不是工厂随便造的
  RBAC 默认拒绝：用户的权限来自 user_roles → role_permissions，而角色 (admin / editor / viewer)、
  权限和它们的对应关系由 init_db_sync() 从 app.models.reference_data 写进库，测试之间也不清空。
  所以：
    - 工厂默认不分配角色 —— 没有角色的用户没有任何权限 (受保护的接口一律 403)，这正是线上「被删光角色」的用户的样子；
      需要角色就显式传 roles=["editor"]，工厂按名字到 roles 表里查出那一行再写 user_roles
    - RoleFactory / PermissionFactory 按唯一键「查到就返回，查不到才建」，默认值只取字典数据里已有的，
      不再随手造出 "custom_xxx" 角色和 (tenant, list) 这种没有任何接口检查的权限
"""

from __future__ import annotations

import hashlib
import random

from datetime import timedelta
from typing import Any

import factory

from faker import Faker

from app.core.clock import utcnow
from app.models.reference_data import DEFAULT_PERMISSIONS, DEFAULT_ROLES, role_description

from .base_factory import BaseAsyncFactory


# ============================================================
#  Faker 实例（全模块共享，用户可以通过 pytest-randomly seed 固定复现）
# ============================================================
fake = Faker("zh_CN")  # 中文假数据更贴合真实场景（用户名、地址、标题等）


# 文档处理状态机的全部取值 (app.services.ingestion.STATUS_*)
DOCUMENT_STATUSES = ("pending", "processing", "processed", "skipped", "failed")


# ============================================================
#  1. Tenant 工厂（最顶层，无依赖）
# ============================================================
class TenantFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.tenant import Tenant as _Tenant

        model = _Tenant

    # name 要 unique，用 uuid4 后缀避免冲突（Faker.company() 可能重复）
    name = factory.LazyAttribute(lambda _: f"{fake.company()}_{fake.uuid4()[:8]}")
    plan = factory.LazyAttribute(lambda _: random.choice(["free", "pro", "enterprise"]))
    is_active = True

    # 配额：随机给点值，也可能是 NULL（0/NULL = 不限）
    max_knowledge_bases = factory.LazyAttribute(lambda _: random.choice([None, 5, 50, 500]))
    max_documents_per_kb = factory.LazyAttribute(lambda _: random.choice([None, 100, 1000]))
    max_storage_mb = factory.LazyAttribute(lambda _: random.choice([None, 1024, 10240]))
    max_requests_per_minute = factory.LazyAttribute(lambda _: random.choice([None, 60, 600, 6000]))


# ============================================================
#  2. User 工厂（依赖 Tenant，nullable）
# ============================================================
class UserFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.user import User as _User

        model = _User

    username = factory.LazyAttribute(lambda _: f"{fake.user_name()}_{fake.uuid4()[:6]}")
    email = factory.LazyAttribute(lambda _: f"{fake.uuid4()[:8]}@{fake.free_email_domain()}")
    is_active = True
    is_admin = False

    # 默认不自动建 Tenant（保持和历史兼容：nullable=True 老用户可以没有 tenant）。
    # 需要 tenant 时手动：await UserFactory.acreate(db_session, tenant=tenant_obj)
    tenant = None
    tenant_id = None

    # ---- 虚拟字段：password（不直接存，取出来 hash 后填 password_hash）----
    class Params:
        # 声明一个「工厂参数」，不会直接映射到数据库字段
        password = "FactoryDefaultPassword123!"

    password_hash = factory.LazyAttribute(lambda o: _hash_password(o.password))

    # ---- 多对多 Role 分配 ----
    # 用法：
    #     user = await user_factory.acreate(db_session, roles=["editor", "viewer"])
    # 角色可以用名字 (str) 或 roles 表里的对象；名字必须是字典数据里已有的 (admin / editor / viewer)，
    # 写错直接 ValueError —— 不悄悄建一个没有任何权限的新角色。
    # 不传 roles = 没有任何角色 = 没有任何权限 (权限检查默认拒绝)。
    @factory.post_generation
    def roles(self, create: bool, extracted: Any, **kwargs: Any):
        if create and extracted:
            # extracted 已经在 _resolve() 里换成了 roles 表里的真实对象
            self.roles.extend(extracted)

    @classmethod
    async def _resolve(cls, db_session, kwargs):
        from sqlalchemy import select

        from app.models.entities.auth import Role

        roles = kwargs.pop("roles", None)
        kwargs = await super()._resolve(db_session, kwargs)
        if roles is None:
            return kwargs
        if isinstance(roles, (str, Role)) or not isinstance(roles, (list, tuple, set)):
            roles = [roles]
        resolved = []
        for role in roles:
            if isinstance(role, Role):
                resolved.append(role)
                continue
            obj = (await db_session.execute(select(Role).where(Role.name == role))).scalar_one_or_none()
            if obj is None:
                raise ValueError(
                    "角色 %r 不存在。可用角色见 app/models/reference_data.py (字典数据由 init_db_sync() 写入)" % role
                )
            resolved.append(obj)
        kwargs["roles"] = resolved
        return kwargs


def _hash_password(raw: str) -> str:
    """密码 hash（和接口注册用的是同一个函数，这样工厂造的用户能真的登录）。"""
    from app.core.security import hash_password

    return hash_password(raw)


# ============================================================
#  3. KnowledgeBase 工厂（依赖 User 作为 owner）
# ============================================================
class KnowledgeBaseFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.knowledge_base import KnowledgeBase as _KB

        model = _KB

    name = factory.LazyAttribute(lambda _: f"{fake.bs()} 知识库 {fake.random_int(100, 9999)}")
    description = factory.LazyAttribute(lambda _: fake.text(max_nb_chars=200))
    embedding_model = factory.LazyAttribute(
        lambda _: random.choice(["default", "text-embedding-3-small", "bge-small-zh"])
    )
    chunk_size = factory.LazyAttribute(lambda _: random.choice([256, 500, 1024]))
    chunk_overlap = factory.LazyAttribute(
        lambda o: max(0, o.chunk_size // 10)  # 默认 overlap = chunk_size 的 10%
    )
    is_public = factory.LazyAttribute(lambda _: random.choice([True, False]))
    status = "active"
    total_documents = 0
    total_chunks = 0

    # 默认自动建 owner（一个没有角色的新用户；要指定就传 owner=<User> / user_id=...）
    owner = factory.SubFactory(UserFactory)
    user_id = factory.LazyAttribute(lambda o: o.owner.id if o.owner is not None else None)


# ============================================================
#  4. Document 工厂（依赖 KnowledgeBase）
# ============================================================
class DocumentFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.document import Document as _Doc

        model = _Doc

    filename = factory.LazyAttribute(
        lambda _: random.choice(
            [
                f"{fake.word()}.md",
                f"{fake.word()}.txt",
                f"{fake.word()}.pdf",
                f"{fake.word()}.docx",
            ]
        )
    )
    file_type = factory.LazyAttribute(lambda o: o.filename.rsplit(".", 1)[-1].lower() if "." in o.filename else "txt")
    mime_type = factory.LazyAttribute(
        lambda o: {
            "md": "text/markdown",
            "txt": "text/plain",
            "pdf": "application/pdf",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }.get(o.file_type, "application/octet-stream")
    )
    file_size = factory.LazyAttribute(lambda _: random.randint(1_000, 5_000_000))
    description = factory.LazyAttribute(lambda _: fake.sentence(nb_words=10))
    content_text = factory.LazyAttribute(lambda _: fake.text(max_nb_chars=3000))
    # 状态机的全部合法取值; 默认随机一个 (接口上传成功后是 processed / skipped / failed, 刚入库时是 pending / processing)
    status = factory.LazyAttribute(lambda _: random.choice(DOCUMENT_STATUSES))
    # 只有 failed 才带原因
    error_message = None
    total_chunks = 0

    # 级联：默认自动建所属 KB（含所属 User）
    knowledge_base = factory.SubFactory(KnowledgeBaseFactory)
    knowledge_base_id = factory.LazyAttribute(lambda o: o.knowledge_base.id)


# ============================================================
#  5. DocumentChunk 工厂（依赖 Document + KnowledgeBase）
# ============================================================
class DocumentChunkFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.document import DocumentChunk as _Chunk

        model = _Chunk

    content = factory.LazyAttribute(lambda _: fake.paragraph(nb_sentences=5))
    chunk_index = factory.Sequence(lambda n: n)  # 自增序号，每创建 1 个 +1
    metadata_ = None  # 可以传 JSON str，比如 '{"page": 1}'
    vector_index = factory.LazyAttribute(lambda o: o.chunk_index)
    # 向量列 (SQLite 上是 JSON): 默认 NULL —— 检索时会按需补算; 要控制向量就传一个 list[float]
    embedding = None

    # 级联：默认自动建 Document（连带建 KB + User）。
    # knowledge_base_id 是没有 relationship 的纯外键列, 取 Document 所属的 KB (父对象先 flush, 这里拿到的 id 是真实的)
    document = factory.SubFactory(DocumentFactory)
    document_id = factory.LazyAttribute(lambda o: o.document.id)
    knowledge_base_id = factory.LazyAttribute(lambda o: o.document.knowledge_base_id)


# ============================================================
#  6. Conversation + ChatMessageRecord 工厂
# ============================================================
class ConversationFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.conversation import Conversation as _Conv

        model = _Conv

    title = factory.LazyAttribute(
        lambda _: random.choice(
            [
                fake.sentence(nb_words=6),
                "New Conversation",
                f"关于 {fake.word()} 的讨论",
            ]
        )
    )
    is_active = True

    # 默认同时建 owner 和关联 KB，并且 KB 属于这个 owner —— 会话服务要求发起人对目标知识库有读权限，
    # 以前默认会另建一个「别人的」知识库，造出来的会话在接口上是不可用的
    owner = factory.SubFactory(UserFactory)
    user_id = factory.LazyAttribute(lambda o: o.owner.id if o.owner else None)
    knowledge_base = factory.SubFactory(KnowledgeBaseFactory, owner=factory.SelfAttribute("..owner"))
    knowledge_base_id = factory.LazyAttribute(lambda o: o.knowledge_base.id if o.knowledge_base else None)


class ChatMessageRecordFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.conversation import ChatMessageRecord as _Msg

        model = _Msg

    # 服务端只会写 user / assistant 两种角色 (system 提示词不落库)
    role = factory.LazyAttribute(lambda _: random.choice(["user", "assistant"]))
    content = factory.LazyAttribute(lambda _: fake.text(max_nb_chars=500) if random.random() > 0.3 else fake.word())
    retrieved_contexts = None

    conversation = factory.SubFactory(ConversationFactory)
    conversation_id = factory.LazyAttribute(lambda o: o.conversation.id)


# ============================================================
#  7. RefreshToken + Role + Permission + AuditLog 工厂
# ============================================================
class RefreshTokenFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.auth import RefreshToken as _RT

        model = _RT

    # 虚拟字段 raw_token：token_hash 是它的 SHA-256 (和 auth._save_refresh_token 的存法一致)
    class Params:
        raw_token = factory.LazyAttribute(lambda _: fake.sha256())

    token_hash = factory.LazyAttribute(lambda o: _sha256_hash(o.raw_token))
    device_info = factory.LazyAttribute(lambda _: f"{fake.user_agent()} ({fake.windows_platform_token()})")
    ip_address = factory.LazyAttribute(lambda _: fake.ipv4_public())
    expires_at = factory.LazyAttribute(lambda _: utcnow() + timedelta(days=random.randint(1, 30)))
    revoked_at = None  # 默认没撤销，测试撤销场景手动传

    # ⚠️ 语义约束：RefreshToken 必须绑定一个「已存在」的真实用户，
    #    不使用 SubFactory 自动级联（RefreshToken 没有 user relationship，SubFactory 级联保存失效）。
    #    调用方必须显式传 user_id=xxx，例如：
    #      user = await user_factory.acreate(db_session)
    #      rt = await refresh_token_factory.acreate(db_session, user_id=user.id)
    #    不传会在 INSERT 时撞上 NOT NULL 约束 —— 现在这个错误会直接抛给用例，不再被吞掉。
    user_id = None


# 「权限」参数的三种写法: Permission 对象 / "resource:action" / (resource, action)
def _permission_kwargs(permission) -> dict:
    """把 permissions=[...] 里的每一项统一成 PermissionFactory 的参数"""
    if isinstance(permission, str):
        resource, _, action = permission.partition(":")
        if not resource or not action:
            raise ValueError("权限要写成 'resource:action'，例如 'kb:create'，收到 %r" % permission)
        return {"resource": resource, "action": action}
    if isinstance(permission, (tuple, list)):
        if len(permission) != 2:
            raise ValueError("权限要写成 (resource, action)，收到 %r" % (permission,))
        return {"resource": permission[0], "action": permission[1]}
    return {"resource": permission.resource, "action": permission.action}


class PermissionFactory(BaseAsyncFactory):
    """权限：按 (resource, action) 查找，表里已有就返回那一行；默认只取字典数据里已有的权限"""

    class Meta:
        from app.models.entities.auth import Permission as _Perm

        model = _Perm

    class Params:
        # resource / action 必须是配套的一对, 所以先随机取一条真实权限, 再拆到两个字段上
        _seed_permission = factory.LazyAttribute(lambda _: random.choice(DEFAULT_PERMISSIONS))

    resource = factory.LazyAttribute(lambda o: o._seed_permission[0])
    action = factory.LazyAttribute(lambda o: o._seed_permission[1])
    description = factory.LazyAttribute(lambda o: f"允许对 {o.resource} 执行「{o.action}」操作")

    @classmethod
    async def _get_or_create(cls, db_session, kwargs):
        from sqlalchemy import select

        from app.models.entities.auth import Permission

        kwargs = dict(kwargs)
        if not (kwargs.get("resource") and kwargs.get("action")):
            # 没给全: 在字典数据里挑一条和已给的那一半对得上的权限, 不会拼出 (kb, list) 这种不存在的组合
            candidates = [
                (resource, action)
                for resource, action, _description in DEFAULT_PERMISSIONS
                if (not kwargs.get("resource") or resource == kwargs["resource"])
                and (not kwargs.get("action") or action == kwargs["action"])
            ]
            if not candidates:
                raise ValueError(
                    "字典数据里没有 resource=%r action=%r 的权限 (见 app/models/reference_data.py)"
                    % (kwargs.get("resource"), kwargs.get("action"))
                )
            resource, action = random.choice(candidates)
            kwargs.setdefault("resource", resource)
            kwargs.setdefault("action", action)
        existing = (
            (
                await db_session.execute(
                    select(Permission).where(
                        Permission.resource == kwargs["resource"], Permission.action == kwargs["action"]
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            return existing
        return await cls._new(db_session, kwargs)


class RoleFactory(BaseAsyncFactory):
    """角色：按名字查找，表里已有就返回那一行；默认只取 admin / editor / viewer 三个真实角色

    roles.name 唯一，并且角色、权限、角色-权限关系是字典数据 (测试之间不清空)。
    以前默认随机造 "custom_xxx" 这种字典里没有的角色：没有任何权限指向它，还会一直留在表里。
    显式传一个新名字时才会真的新建；permissions=[...] 只会追加这个角色还没有的权限。
    """

    class Meta:
        from app.models.entities.auth import Role as _Role

        model = _Role

    name = factory.LazyAttribute(lambda _: random.choice(DEFAULT_ROLES))
    description = factory.LazyAttribute(lambda o: role_description(o.name) or fake.sentence(nb_words=8))

    @factory.post_generation
    def permissions(self, create: bool, extracted: Any, **kwargs: Any):
        """新建角色时挂权限 (已有的角色在 _get_or_create 里直接补关联)"""
        if create and extracted:
            self.permissions.extend(extracted)

    @classmethod
    async def _get_or_create(cls, db_session, kwargs):
        from sqlalchemy import select

        from app.models.entities.auth import Role

        kwargs = dict(kwargs)
        name = kwargs.pop("name", None) or random.choice(DEFAULT_ROLES)
        wanted = [
            await PermissionFactory.acreate(db_session, **_permission_kwargs(permission))
            for permission in (kwargs.pop("permissions", None) or [])
        ]
        role = (await db_session.execute(select(Role).where(Role.name == name))).scalar_one_or_none()
        if role is None:
            kwargs.setdefault("description", role_description(name) or fake.sentence(nb_words=8))
            return await cls._new(db_session, {"name": name, "permissions": wanted, **kwargs})
        # 已有角色: Role.permissions 是 selectin 加载的, 集合已经在内存里, 直接比对再补
        linked = {permission.id for permission in role.permissions}
        for permission in wanted:
            if permission.id not in linked:
                role.permissions.append(permission)
        return role


class AuditLogFactory(BaseAsyncFactory):
    class Meta:
        from app.models.entities.auth import AuditLog as _Audit

        model = _Audit

    method = factory.LazyAttribute(lambda _: random.choice(["GET", "POST", "PUT", "DELETE", "PATCH"]))
    path = factory.LazyAttribute(
        lambda _: random.choice(
            [
                "/api/v1/knowledge-bases",
                f"/api/v1/knowledge-bases/{fake.random_int(1, 999)}",
                "/api/v1/auth/login",
                "/api/v1/documents",
                f"/api/v1/conversations/{fake.random_int(1, 999)}",
                "/health",
            ]
        )
    )
    status_code = factory.LazyAttribute(
        lambda _: random.choices(
            [200, 201, 204, 400, 401, 403, 404, 500],
            weights=[50, 10, 5, 8, 7, 5, 10, 5],  # 2xx 多，模拟真实分布
            k=1,
        )[0]
    )
    ip_address = factory.LazyAttribute(lambda _: fake.ipv4_public())
    user_agent = factory.LazyAttribute(lambda _: fake.user_agent())
    request_body = factory.LazyAttribute(
        # Faker 18.x 的 json() API 不稳定，手动构造一个脱敏的请求体摘要 JSON 字符串
        lambda _: (
            '{"query": "' + fake.word() + '", '
            '"page": ' + str(fake.random_int(min=1, max=100)) + ", "
            '"page_size": ' + str(fake.random_int(min=5, max=50)) + "}"
        )
    )
    response_time_ms = factory.LazyAttribute(lambda _: random.randint(5, 5000))

    # user_id / username 可能空（匿名请求），20% 概率匿名
    user_id = factory.LazyAttribute(lambda _: None if random.random() < 0.2 else fake.random_int(1, 1000))
    username = factory.LazyAttribute(lambda o: None if o.user_id is None else fake.user_name())


# ============================================================
#  工具函数
# ============================================================
def _sha256_hash(raw: str) -> str:
    """SHA-256 辅助（RefreshToken.token_hash 用）。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
