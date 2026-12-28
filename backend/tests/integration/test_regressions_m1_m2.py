"""M1 / M2 修复的回归测试: 这里守着的每一项, 修复之前都是坏的

- 会话历史取最近的 N 条, 而不是最早的 N 条 (M1-4)
- 处理中断的文档: 对账任务能把它们找出来并重新处理 (M1-6)
- 可信反向代理: 只有配置了才会读转发头, 而且只信任指定代理 (M2-10)
- 审计脱敏: 嵌套字段、非 JSON 请求体、路径里的 webhook 令牌 (M2-8)
- 上传大小上限 413 (M1-7); 租户隔离
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from sqlalchemy import text

from app.core.clock import utcnow
from app.core.config import settings
from app.services.access import kb_readable


# ============================================================
#  M1-4 会话历史
# ============================================================
class TestConversationHistory:
    async def _conversation_with(self, db_session, user_id: int, count: int) -> int:
        from app.models.entities.conversation import ChatMessageRecord as Message
        from app.models.entities.conversation import Conversation

        conversation = Conversation(user_id=user_id, title="历史")
        db_session.add(conversation)
        await db_session.flush()
        for index in range(count):
            db_session.add(
                Message(
                    conversation_id=conversation.id,
                    role="user" if index % 2 == 0 else "assistant",
                    content="m%02d" % index,
                )
            )
        await db_session.commit()
        return conversation.id

    async def test_api_returns_the_latest_messages_in_chronological_order(self, api_client, db_session, test_user):
        conversation_id = await self._conversation_with(db_session, test_user.id, 30)

        r = await api_client.get("/api/v1/conversation/%d?limit=5" % conversation_id, headers=test_user.auth_headers)
        assert r.status_code == 200, r.text
        assert [m["content"] for m in r.json()["data"]] == ["m25", "m26", "m27", "m28", "m29"]

        r = await api_client.get("/api/v1/conversation/%d?limit=200" % conversation_id, headers=test_user.auth_headers)
        assert len(r.json()["data"]) == 30  # 要得再多也不会越界

    async def test_llm_context_holds_the_last_six_turns_and_only_dialogue_roles(self, db_session, test_user):
        from app.models.entities.conversation import ChatMessageRecord as Message
        from app.services.conversation_service import ConversationService

        conversation_id = await self._conversation_with(db_session, test_user.id, 30)
        # 系统类消息不进模型上下文
        db_session.add(Message(conversation_id=conversation_id, role="system", content="inject me"))
        await db_session.commit()

        context = await ConversationService(db_session).get_llm_context(conversation_id, test_user.id, max_turns=6)
        # 最近 6 轮 = 12 条 (m18..m29), 按时间顺序, 没有 system
        assert [(m.role, m.content) for m in context] == [
            ("user" if index % 2 == 0 else "assistant", "m%02d" % index) for index in range(18, 30)
        ]


# ============================================================
#  M1-6 处理中断的文档
# ============================================================
class TestStuckDocuments:
    def _document(self, db, kb_id: int, filename: str, status: str, age_seconds: float):
        from app.models.entities.document import Document

        document = Document(
            knowledge_base_id=kb_id,
            filename=filename,
            file_type="txt",
            content_text="Stuck document note: the release checklist is reviewed every Friday afternoon.",
            status=status,
            total_chunks=0,
            updated_at=utcnow() - timedelta(seconds=age_seconds),
        )
        db.add(document)
        db.flush()
        # flush 会触发 onupdate 把 updated_at 刷成「现在」, 这里要的是指定的时间
        db.execute(
            text("UPDATE documents SET updated_at = :ts WHERE id = :id"),
            {"ts": utcnow() - timedelta(seconds=age_seconds), "id": document.id},
        )
        db.flush()
        return document

    def test_only_old_documents_still_in_processing_count_as_stuck(self, db_session_sync, test_kb):
        from app.models.entities.document import Document
        from app.services.ingestion import find_stuck_documents

        db = db_session_sync
        limit = settings.DOCUMENT_STUCK_SECONDS
        stuck = self._document(db, test_kb.id, "stuck.txt", "processing", limit + 60)
        fresh = self._document(db, test_kb.id, "fresh.txt", "processing", 5)
        finished = self._document(db, test_kb.id, "finished.txt", "processed", limit + 60)
        failed = self._document(db, test_kb.id, "failed.txt", "failed", limit + 60)
        db.commit()

        assert [d.id for d in find_stuck_documents(db)] == [stuck.id]
        assert {d.id for d in db.query(Document).filter(Document.id.in_([fresh.id, finished.id, failed.id]))} == {
            fresh.id,
            finished.id,
            failed.id,
        }

    def test_threshold_is_configurable(self, db_session_sync, test_kb, monkeypatch):
        from app.services.ingestion import find_stuck_documents

        db = db_session_sync
        document = self._document(db, test_kb.id, "just-abandoned.txt", "processing", 120)
        db.commit()
        assert find_stuck_documents(db) == []  # 默认 900 秒: 两分钟的文档还不算卡住
        assert [d.id for d in find_stuck_documents(db, older_than_seconds=60)] == [document.id]

    def test_requeue_task_reprocesses_stuck_documents(self, db_session_sync, test_kb):
        from app.models.entities.document import Document
        from app.tasks.document_tasks import requeue_stuck_documents

        db = db_session_sync
        document = self._document(db, test_kb.id, "stuck.txt", "processing", settings.DOCUMENT_STUCK_SECONDS + 60)
        db.commit()

        result = requeue_stuck_documents()  # 直接调用任务函数 (不经过 broker)
        assert result == {"success": True, "count": 1, "doc_ids": [document.id]}

        db.expire_all()
        fixed = db.get(Document, document.id)
        assert fixed.status == "processed" and fixed.total_chunks == 1 and fixed.error_message is None

        # 再跑一次: 已经没有卡住的文档了
        assert requeue_stuck_documents()["count"] == 0


# ============================================================
#  M2-10 可信反向代理
# ============================================================
def _request(peer, headers):
    return SimpleNamespace(
        client=SimpleNamespace(host=peer) if peer else None, headers={k.lower(): v for k, v in headers.items()}
    )


class TestClientIpBehindProxy:
    def test_forwarding_headers_are_ignored_unless_enabled(self, monkeypatch):
        from app.core.client_ip import get_client_ip

        monkeypatch.setattr(settings, "TRUSTED_PROXY_ENABLED", False)
        request = _request("10.0.0.5", {"X-Forwarded-For": "1.2.3.4"})
        assert get_client_ip(request) == "10.0.0.5"

    def test_first_forwarded_for_from_a_trusted_proxy_is_the_client(self, monkeypatch):
        from app.core.client_ip import get_client_ip

        monkeypatch.setattr(settings, "TRUSTED_PROXY_ENABLED", True)
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.5, 10.0.0.6")
        request = _request("10.0.0.5", {"X-Forwarded-For": "1.2.3.4, 10.0.0.9"})
        assert get_client_ip(request) == "1.2.3.4"

    def test_headers_from_an_untrusted_peer_do_not_change_the_ip(self, monkeypatch):
        """客户端自己填 X-Forwarded-For 换不了限流桶: 它的直连地址不是受信任的代理"""
        from app.core.client_ip import get_client_ip

        monkeypatch.setattr(settings, "TRUSTED_PROXY_ENABLED", True)
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.5")
        assert get_client_ip(_request("203.0.113.9", {"X-Forwarded-For": "1.2.3.4"})) == "203.0.113.9"

    @pytest.mark.parametrize(
        "headers, expected",
        [({"X-Real-IP": "1.2.3.4"}, "1.2.3.4"), ({}, "10.0.0.5"), ({"X-Forwarded-For": "  ,"}, "10.0.0.5")],
    )
    def test_x_real_ip_and_fallbacks(self, monkeypatch, headers, expected):
        from app.core.client_ip import get_client_ip

        monkeypatch.setattr(settings, "TRUSTED_PROXY_ENABLED", True)
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.5")
        assert get_client_ip(_request("10.0.0.5", headers)) == expected

    def test_no_peer_is_unknown(self):
        from app.core.client_ip import UNKNOWN_IP, get_client_ip

        assert get_client_ip(_request(None, {})) == UNKNOWN_IP


# ============================================================
#  M2-8 审计脱敏
# ============================================================
class TestAuditRedaction:
    def test_sensitive_fields_are_masked_at_any_depth(self):
        import json

        from app.core.middleware.audit import _MASK, _sanitize_body

        body = json.dumps(
            {
                "username": "alice",
                "password": "Str0ng-Passw0rd!",
                "refresh_token": "eyJhbGciOiJI.abc.def",
                "nested": {
                    "access_token": "eyJhbGciOiJI.ghi.jkl",
                    "Authorization": "Bearer something",
                    "note": "keep me",
                },
            }
        )
        sanitized = json.loads(_sanitize_body(body))
        assert sanitized["username"] == "alice"
        assert sanitized["password"] == sanitized["refresh_token"] == _MASK
        assert sanitized["nested"] == {"access_token": _MASK, "Authorization": _MASK, "note": "keep me"}
        assert "Str0ng-Passw0rd" not in _sanitize_body(body) and "eyJhbGciOiJI" not in _sanitize_body(body)

    def test_token_like_strings_in_non_json_bodies_are_masked(self):
        from app.core.middleware.audit import _sanitize_body

        text_body = (
            "grant_type=password&client_secret=s3cr3t-value&refresh_token=eyJhbGciOiJIUzI1NiJ9.payload.signature"
            "&api_key=sk-0123456789abcdefghij&nonce=abcdefghijklmnop&username=alice"
        )
        sanitized = _sanitize_body(text_body)
        for secret in ("s3cr3t-value", "eyJhbGciOiJIUzI1NiJ9", "sk-0123456789abcdefghij"):
            assert secret not in sanitized, sanitized
        assert "alice" in sanitized and "nonce=abcdefghijklmnop" in sanitized  # 不敏感的字段原样保留

    def test_empty_body_stays_empty(self):
        from app.core.middleware.audit import _sanitize_body

        assert _sanitize_body("") == ""

    @pytest.mark.parametrize(
        "path, expected",
        [
            ("/api/v1/integration/webhook/whk_abcdefghijklmnop", "/api/v1/integration/webhook/***"),
            ("/api/v1/oauth/token/abc", "/api/v1/oauth/token/***"),
            ("/api/v1/oauth/token", "/api/v1/oauth/token"),
            ("/api/v1/knowledge-bases/12/documents", "/api/v1/knowledge-bases/12/documents"),
        ],
    )
    def test_secrets_in_the_path_are_masked(self, path, expected):
        from app.core.middleware.audit import redact_path

        assert redact_path(path) == expected

    @pytest.mark.parametrize(
        "path, exempt",
        [
            ("/health/liveness", True),
            ("/health/readiness", True),
            ("/docs", True),
            ("/api/v1/auth/login", False),
            ("/api/v1/integration/webhook/whk_abc", False),
        ],
    )
    def test_probes_are_not_audited_but_business_calls_are(self, path, exempt):
        from app.core.middleware.audit import is_exempt

        assert is_exempt(path) is exempt


# ============================================================
#  M1-7 上传大小上限, 租户隔离
# ============================================================
class TestUploadSizeLimit:
    async def test_oversized_upload_is_rejected_with_413_and_stores_nothing(
        self, api_client, db_session, test_kb, test_user, monkeypatch
    ):
        from sqlalchemy import func, select

        from app.models.entities.document import Document

        monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE", 64)
        r = await api_client.post(
            "/api/v1/knowledge-bases/%d/documents" % test_kb.id,
            files={"file": ("big.txt", b"x" * 65, "text/plain")},
            headers=test_user.auth_headers,
        )
        assert r.status_code == 413, r.text
        assert (
            await db_session.execute(
                select(func.count()).select_from(Document).where(Document.knowledge_base_id == test_kb.id)
            )
        ).scalar() == 0


class TestTenantIsolation:
    async def test_a_kb_bound_to_a_tenant_is_only_visible_inside_that_tenant(self, db_session, test_user):
        from app.models.entities.knowledge_base import KnowledgeBase
        from app.models.entities.tenant import Tenant
        from app.models.entities.user import User

        # PostgreSQL 会检查外键: 租户得真的存在
        db_session.add_all([Tenant(id=7, name="tenant-seven"), Tenant(id=8, name="tenant-eight")])
        await db_session.flush()
        kb = KnowledgeBase(name="tenant-bound", user_id=test_user.id, tenant_id=7, is_public=False)
        public_kb = KnowledgeBase(name="tenant-public", user_id=test_user.id, tenant_id=7, is_public=True)
        db_session.add_all([kb, public_kb])
        await db_session.commit()

        async def put_user_in_tenant(tenant_id):
            await db_session.execute(
                text("UPDATE users SET tenant_id = :t WHERE id = :id"), {"t": tenant_id, "id": test_user.id}
            )

        # 用户不在任何租户里: 看不到绑定了租户的库 (即便是自己的)
        assert await kb_readable(db_session, kb.id, test_user.id) is None
        assert await kb_readable(db_session, public_kb.id, test_user.id) is None

        await put_user_in_tenant(8)
        assert await kb_readable(db_session, kb.id, test_user.id) is None  # 别的租户: 所有者也不行
        assert await kb_readable(db_session, public_kb.id, test_user.id) is None  # 公开也只在租户内公开

        await put_user_in_tenant(7)
        assert (await kb_readable(db_session, kb.id, test_user.id)) is not None
        assert (await kb_readable(db_session, public_kb.id, test_user.id)) is not None

        # 匿名: 同样进不来
        assert await kb_readable(db_session, public_kb.id, None) is None
        db_session.expire_all()
        assert (await db_session.get(User, test_user.id)).tenant_id == 7


# ============================================================
#  M3-6 向量列维度和配置不一致时, 就绪检查要报出来
# ============================================================
class TestVectorDimensionCheck:
    def test_embedding_column_dimension(self):
        from app.migrate import embedding_column_dimension
        from app.models.database import sync_engine

        with sync_engine.connect() as conn:
            dimension = embedding_column_dimension(conn)
        if settings.is_sqlite:
            assert dimension is None  # SQLite 上是 JSON 列, 没有固定维度
        else:
            assert dimension == settings.EMBEDDING_DEFAULT_DIM

    def test_mismatched_dimension_makes_the_schema_not_ready_with_the_fix_in_the_message(self, monkeypatch):
        """换了一个维度的 embedding 模型却没改列: 每篇文档都会入库失败。就绪检查要在这里就拦住"""
        from app.migrate import schema_status
        from app.models.database import sync_engine

        with sync_engine.connect() as conn:
            from app.migrate import embedding_column_dimension

            real = embedding_column_dimension(conn)
        if real is None:
            monkeypatch.setattr(settings, "EMBEDDING_DEFAULT_DIM", 1024)
            # 没有固定维度的库不会因为维度被判为未就绪 (SQLite 测试库是否「就绪」取决于有没有迁移版本表, 和这里无关)
            assert "向量列" not in schema_status()["detail"]
            return

        monkeypatch.setattr(settings, "EMBEDDING_DEFAULT_DIM", real + 1)
        status = schema_status()
        assert status["ready"] is False
        assert "向量列 chunks.embedding 是 %d 维" % real in status["detail"]
        assert "reindex --dim %d" % (real + 1) in status["detail"]

        monkeypatch.setattr(settings, "EMBEDDING_DEFAULT_DIM", real)
        assert schema_status()["ready"] is True
