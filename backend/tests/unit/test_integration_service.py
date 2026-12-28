"""B1 · 单元测试 — Shopify 订单/产品入库归一化 + Webhook 令牌

对应模块:
  - app.services.integration_service: 渠道解析 / 订单产品归一化 / 回复渲染 (纯函数, 无 DB / Redis 依赖)
  - app.services.webhook_tokens + app.api.v1.integration: 令牌的生成 / 校验 / 吊销 (走真实的测试库和 ASGI 路由)

令牌部分是 D3 的回归测试。旧实现的令牌是从「渠道 + 知识库 id + salt + 当天日期」算出来的签名,
校验时还接受一个写死在源码里的默认 salt: 任何人都能为任意知识库造出当天有效的令牌, 往里面写数据;
而且令牌绑定了日期, 一两天后就失效。现在是 secrets 生成的随机串, 库里只存 SHA-256, 可以单独吊销。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time

from datetime import timedelta

import pytest

from sqlalchemy import select, text

from app.core.clock import utcnow
from app.core.config import settings
from app.core.middleware.audit import wait_for_pending_audit_writes
from app.models.entities import AuditLog, Document, IntegrationChannel
from app.models.schemas.kb_schemas import KnowledgeBaseCreate
from app.services.document_service import DocumentService
from app.services.integration_service import IntegrationService
from app.services.kb_service import KnowledgeBaseService
from app.services.webhook_tokens import authenticate, channel_summary, create_channel, revoke_channel


API = "/api/v1/integration"

# 知识库里的一段事实; 问题只提到前半句, 回答里必须出现「只在知识库里才有」的后半句
KB_FACT = "飞鲸牌洗衣机的保修期是三年。整机免费维修，电机保修十年，上门服务免费。"
KB_ONLY_PART = "电机保修十年"
KB_QUESTION = "飞鲸牌洗衣机的保修期是三年"

_TOKEN_RE = re.compile(r"^whk_[A-Za-z0-9_-]{43}$")  # 4 字符前缀 + secrets.token_urlsafe(32) 的 43 个字符


# ---- 同步主题识别 ----


@pytest.mark.parametrize(
    "topic",
    [
        "orders/create",
        "orders/update",
        "orders/updated",
        "orders/cancelled",
        "orders/fulfilled",
        "orders/paid",
        "orders/partially_fulfilled",
    ],
)
def test_detect_order_topic(topic):
    assert IntegrationService.detect_shopify_sync_topic(topic) == "order"


@pytest.mark.parametrize(
    "topic",
    [
        "products/create",
        "products/update",
        "products/updated",
        "products/delete",
    ],
)
def test_detect_product_topic(topic):
    assert IntegrationService.detect_shopify_sync_topic(topic) == "product"


def test_detect_unknown_or_empty_topic():
    assert IntegrationService.detect_shopify_sync_topic("random/topic") is None
    assert IntegrationService.detect_shopify_sync_topic("") is None
    assert IntegrationService.detect_shopify_sync_topic(None) is None


# ---- 订单归一化 ----


def test_normalize_order_empty_input():
    assert IntegrationService.normalize_shopify_order(None) == ""
    assert IntegrationService.normalize_shopify_order("not-dict") == ""


def test_normalize_order_basic_fields():
    normalized = IntegrationService.normalize_shopify_order(
        {
            "id": 1001,
            "name": "#1001",
            "email": "buyer@example.com",
            "financial_status": "paid",
            "fulfillment_status": "fulfilled",
            "total_price": "199.00",
            "currency": "USD",
        }
    )
    assert normalized == (
        "[Shopify 订单] #1001\n"
        "订单ID: 1001\n"
        "邮箱: buyer@example.com\n"
        "状态: 财务=paid / 履约=fulfilled\n"
        "订单金额: 199.00 USD"
    )


def test_normalize_order_with_line_items_and_customer():
    normalized = IntegrationService.normalize_shopify_order(
        {
            "name": "#2002",
            "customer": {"first_name": "张", "last_name": "三", "email": "zs@example.com"},
            "line_items": [
                {"title": "T恤", "quantity": 2, "sku": "SKU-1", "price": "59.00"},
            ],
        }
    )
    assert normalized.splitlines() == [
        "[Shopify 订单] #2002",
        "客户: 张 三",
        "客户邮箱: zs@example.com",
        "商品明细:",
        "  - T恤 x 2 (SKU: SKU-1 / 单价: 59.00)",
    ]


def test_normalize_order_with_shipping_address():
    normalized = IntegrationService.normalize_shopify_order(
        {
            "name": "#3003",
            "shipping_address": {
                "name": "李四",
                "address1": "中关村大街 1 号",
                "city": "北京",
                "country": "中国",
                "zip": "100000",
            },
        }
    )
    assert normalized.splitlines() == ["[Shopify 订单] #3003", "收货地址: 李四 中关村大街 1 号 北京 中国 100000"]


# ---- 产品归一化 ----


def test_normalize_product_empty_input():
    assert IntegrationService.normalize_shopify_product(None) == ""
    assert IntegrationService.normalize_shopify_product([]) == ""


def test_normalize_product_basic_and_variants():
    normalized = IntegrationService.normalize_shopify_product(
        {
            "id": 777,
            "title": "无线耳机",
            "handle": "wireless-earbuds",
            "vendor": "Acme",
            "product_type": "Electronics",
            "body_html": "<p>降噪<b>耳机</b>&nbsp;介绍</p>",
            "variants": [
                {"title": "黑色", "sku": "WE-BLK", "price": "299.00", "inventory_quantity": 10},
            ],
        }
    )
    assert normalized.splitlines() == [
        "[Shopify 产品] 无线耳机",
        "产品ID: 777",
        "Handle: wireless-earbuds",
        "供应商: Acme",
        "类型: Electronics",
        "简介: 降噪 耳机 介绍",
        "变体:",
        "  - 黑色 (SKU: WE-BLK / 价格: 299.00 / 库存: 10)",
    ]
    # HTML 被剥离为纯文本
    assert "<p>" not in normalized and "<b>" not in normalized


# ---- 文件名生成 ----


def test_build_sync_filename_order():
    name = IntegrationService.build_sync_filename("order", {"name": "#1001"})
    assert name == "shopify_order__1001.txt"


def test_build_sync_filename_product_sanitizes():
    name = IntegrationService.build_sync_filename("product", {"title": "A/B 测试:产品"})
    assert name == "shopify_product_A_B_测试_产品.txt"


# ---- 入站解析 ----


def test_parse_generic_http_accepts_common_field_names():
    service = IntegrationService()
    for field in ("query", "message", "text", "content", "msg"):
        msg = service.parse_generic_http(
            {field: "  支持货到付款吗  ", "user_id": "cust_1", "conversation_id": "c-9"}, 12
        )
        assert msg is not None
        assert (msg.channel, msg.kb_id, msg.query_text, msg.external_user_id, msg.external_conversation_id) == (
            "generic_http",
            12,
            "支持货到付款吗",
            "cust_1",
            "c-9",
        )


@pytest.mark.parametrize("payload", [{}, {"query": "   "}, {"query": 42}, [], None, "text"])
def test_parse_generic_http_rejects_without_message(payload):
    assert IntegrationService().parse_generic_http(payload, 12) is None


# ---- 回复渲染 ----


def test_render_reply_for_channel():
    """通用渠道返回 answer / sources / debug; Shopify 渠道把回答转义后放进 message_html"""
    from app.services.integration_service import OutboundReply

    service = IntegrationService()
    source = {"document_filename": "faq.md", "content": "支持货到付款"}
    reply = OutboundReply(answer_text="支持<货到付款>", sources=[source], latency_ms=12.34, raw_context={"kb_id": 3})

    generic = service.render_reply_for_channel("generic_http", reply)
    assert generic == {
        "ok": True,
        "answer": "支持<货到付款>",
        "latency_ms": 12.3,
        "sources": [source],
        "debug": {"kb_id": 3},
    }

    shopify = service.render_reply_for_channel("shopify", reply)
    assert shopify["ok"] is True
    assert shopify["plain"] == "支持<货到付款>"
    assert shopify["sources"] == [source]
    # 回答里的 HTML 被转义; 引用来源只列文件名
    assert shopify["message_html"] == (
        "<div class='rag-customer-service-reply'>支持&lt;货到付款&gt;"
        "<p style='font-size:12px;color:#666;margin-top:12px'><b>参考来源：</b></p>"
        "<ul style='font-size:12px;color:#666'><li>faq.md</li></ul></div>"
    )


# ============================================================
#  Webhook 令牌 (app.services.webhook_tokens)
# ============================================================


def _sha256(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# 旧实现写死在源码里的默认 salt; 另一个 salt 是 SECRET_KEY
LEGACY_DEFAULT_SALT = "rag-demo-generic-secret-change-me"


def _forge_legacy_token(channel: str, kb_id: int, salt: str, day_key: int) -> str:
    """按旧实现的算法为「任意」知识库造一个令牌: {channel}_{kb_id}_{sha256(channel|kb_id|salt|当天日期)[:24]}"""
    raw = f"{channel}|{kb_id}|{salt}|{day_key}"
    return f"{channel}_{kb_id}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


def _legacy_forgeries(channel: str, kb_id: int) -> list:
    """拿到源码的攻击者能做的全部尝试: 两个 salt (默认 salt / SECRET_KEY) × 30 天前 / 昨天 / 今天 / 明天"""
    today = int(time.time() / 86400)
    return [
        _forge_legacy_token(channel, kb_id, salt, day)
        for salt in (LEGACY_DEFAULT_SALT, settings.SECRET_KEY)
        for day in (today - 30, today - 1, today, today + 1)
    ]


async def _channel_row(db_session, channel_id: int) -> dict:
    table = IntegrationChannel.__table__
    row = (await db_session.execute(select(table).where(table.c.id == channel_id))).mappings().one()
    return dict(row)


async def _kb_document_ids(db_session, kb_id: int) -> list:
    rows = (
        (await db_session.execute(select(Document.id).where(Document.knowledge_base_id == kb_id).order_by(Document.id)))
        .scalars()
        .all()
    )
    return list(rows)


@pytest.fixture
def token_ttl_never(monkeypatch):
    """令牌默认不过期 (WEBHOOK_TOKEN_TTL_DAYS=0), 不受运行环境影响"""
    monkeypatch.setattr(settings, "WEBHOOK_TOKEN_TTL_DAYS", 0)


# 需要「回答」的用例用 conftest 的 mock_llm_provider_provider (不联网)。它的回答规则: 从 system prompt 里解析出知识库片段,
# 取最相关片段的前 80 个字 + [来源 #N] —— 正好用来验证「回答取自知识库」。


class TestWebhookTokenService:
    """令牌的生成 / 校验 / 吊销: 走真实数据库, 库里只有哈希"""

    async def test_create_channel_returns_raw_token_and_stores_only_hash(
        self, db_session, test_user, test_kb, token_ttl_never
    ):
        record, raw = await create_channel(db_session, test_kb.id, "shopify", created_by=test_user.id, label="客服后台")

        assert _TOKEN_RE.match(raw), raw
        row = await _channel_row(db_session, record.id)
        assert (row["knowledge_base_id"], row["channel"], row["label"], row["created_by"], row["is_active"]) == (
            test_kb.id,
            "shopify",
            "客服后台",
            test_user.id,
            True,
        )
        assert row["expires_at"] is None
        assert row["last_used_at"] is None
        # 库里只有 SHA-256 和用于辨认的前几位; 明文不出现在任何一列
        assert row["token_hash"] == _sha256(raw)
        assert row["token_hint"] == raw[:10]
        assert all(raw not in str(value) for value in row.values())

    async def test_authenticate_returns_the_channel_of_the_token(self, db_session, test_user, test_kb):
        record, raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id)

        found = await authenticate(db_session, raw)

        assert found is not None
        assert found.id == record.id
        assert found.knowledge_base_id == test_kb.id
        assert found.channel == "generic_http"
        # 用过一次之后记下最近使用时间
        assert (await _channel_row(db_session, record.id))["last_used_at"] is not None

    @pytest.mark.parametrize(
        "tamper",
        [
            pytest.param(lambda token: token[:-1], id="drop-last-char"),
            pytest.param(lambda token: token + "x", id="extra-char"),
            pytest.param(lambda token: token.upper(), id="uppercased"),
            pytest.param(lambda token: token.replace("whk_", "tok_", 1), id="other-prefix"),
            pytest.param(lambda token: token[:-1] + ("A" if token[-1] != "A" else "B"), id="last-char-swapped"),
        ],
    )
    async def test_authenticate_rejects_a_modified_token(self, db_session, test_user, test_kb, tamper):
        _, raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id)
        assert await authenticate(db_session, tamper(raw)) is None
        # 原来的那个不受影响
        assert await authenticate(db_session, raw) is not None

    @pytest.mark.parametrize("bad", [None, "", "not-a-token", "whk_", "whk_" + "A" * 43, "x" * 200])
    async def test_authenticate_rejects_unknown_or_malformed_tokens(self, db_session, bad):
        assert await authenticate(db_session, bad) is None

    @pytest.mark.parametrize("salt_source", ["default_salt", "secret_key"])
    @pytest.mark.parametrize("day_offset", [-30, -1, 0, 1])
    async def test_token_cannot_be_forged_with_the_old_algorithm(
        self, db_session, test_user, test_kb, salt_source, day_offset
    ):
        """D3: 旧算法 + 源码里的默认 salt / SECRET_KEY, 为任意知识库算出来的令牌一律无效"""
        await create_channel(
            db_session, test_kb.id, "shopify", created_by=test_user.id
        )  # 库里有真实渠道, 伪造的也对不上它
        salt = LEGACY_DEFAULT_SALT if salt_source == "default_salt" else settings.SECRET_KEY
        forged = _forge_legacy_token("shopify", test_kb.id, salt, int(time.time() / 86400) + day_offset)

        assert await authenticate(db_session, forged) is None

    async def test_revoked_token_is_rejected(self, db_session, test_user, test_kb, viewer_user):
        record, raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id)
        other, other_raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id)

        # 不是所有者: 吊销不了, 令牌继续有效
        assert await revoke_channel(db_session, record.id, user_id=viewer_user.id) is False
        assert (await authenticate(db_session, raw)).id == record.id
        # 不存在的渠道
        assert await revoke_channel(db_session, 999999, user_id=test_user.id) is False

        # 所有者吊销 → 令牌立刻失效, 行还在 (留着审计), 对外显示 is_active=False
        assert await revoke_channel(db_session, record.id, user_id=test_user.id) is True
        assert await authenticate(db_session, raw) is None
        assert (await _channel_row(db_session, record.id))["is_active"] is False
        summary = channel_summary(record)
        assert set(summary) == {
            "id",
            "channel",
            "label",
            "knowledge_base_id",
            "token_hint",
            "is_active",
            "created_at",
            "expires_at",
            "last_used_at",
        }
        assert summary["is_active"] is False
        assert raw not in repr(summary)

        # 别的渠道不受影响; 管理员可以吊销任何人的
        assert (await authenticate(db_session, other_raw)).id == other.id
        assert await revoke_channel(db_session, other.id, user_id=viewer_user.id, is_admin=True) is True
        assert await authenticate(db_session, other_raw) is None

    async def test_expired_channel_is_rejected(self, db_session, test_user, test_kb):
        record, raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id, ttl_days=7)
        assert record.expires_at is not None
        assert timedelta(0) < record.expires_at - record.created_at <= timedelta(days=7)
        assert (await authenticate(db_session, raw)).id == record.id

        record.expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()

        assert await authenticate(db_session, raw) is None
        assert channel_summary(record)["is_active"] is False

    async def test_ttl_defaults_to_settings(self, db_session, test_user, test_kb, monkeypatch):
        monkeypatch.setattr(settings, "WEBHOOK_TOKEN_TTL_DAYS", 30)
        record, _ = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id)
        assert record.expires_at is not None
        # created_at 是 INSERT 时刻取的, 比 expires_at 的计算晚几微秒
        assert timedelta(days=7) < record.expires_at - record.created_at <= timedelta(days=30)
        assert abs(timedelta(days=30) - (record.expires_at - record.created_at)) < timedelta(seconds=5)

    async def test_two_tokens_for_the_same_kb_are_different(self, db_session, test_user, test_kb):
        """同样的输入 (知识库 / 渠道 / 创建人 / 同一秒) 每次签发的都是新的随机串, 各自对应自己的一行"""
        tokens = []
        for _ in range(8):
            _, raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id, label="same")
            tokens.append(raw)

        assert all(_TOKEN_RE.match(token) for token in tokens)
        assert len(set(tokens)) == 8
        channel_ids = [(await authenticate(db_session, token)).id for token in tokens]
        assert len(set(channel_ids)) == 8

    async def test_token_stays_valid_30_days_later(self, db_session, test_user, test_kb, token_ttl_never):
        """M2-1 验收: 令牌不再绑定日期 —— 30 天前签发的仍然有效 (旧算法的令牌第二天就失效)"""
        record, raw = await create_channel(db_session, test_kb.id, "generic_http", created_by=test_user.id)
        await db_session.execute(
            text("UPDATE integration_channels SET created_at = :created_at WHERE id = :id"),
            {"created_at": utcnow() - timedelta(days=30), "id": record.id},
        )
        await db_session.commit()

        found = await authenticate(db_session, raw)
        assert found is not None
        assert found.id == record.id

    async def test_invalid_channel_type_rejected(self, db_session, test_user, test_kb):
        with pytest.raises(ValueError, match="channel"):
            await create_channel(db_session, test_kb.id, "carrier-pigeon", created_by=test_user.id)
        assert (await db_session.execute(select(IntegrationChannel.id))).scalars().all() == []


# ============================================================
#  令牌管理 + Webhook 入口 (app.api.v1.integration)
# ============================================================


SHOPIFY_SECRET = "shopify-shared-secret"


def _shopify_hmac(secret: str, raw_body: bytes) -> str:
    """Shopify 的签名: base64(HMAC-SHA256(secret, 原始请求体))"""
    return base64.b64encode(hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()).decode("ascii")


def _json_bytes(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class TestWebhookTokenAPI:
    """走完整的中间件栈和路由"""

    @staticmethod
    async def _generate(api_client, owner, kb_id: int, channel: str = "generic_http") -> dict:
        resp = await api_client.get(
            f"{API}/generate-token/{kb_id}", params={"channel": channel}, headers=owner.auth_headers
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    @staticmethod
    async def _ingest(db_session, kb_id: int, filename: str, content: str) -> Document:
        doc = await DocumentService(db_session).ingest_text(kb_id, filename, content)
        assert doc.status == "processed", (doc.status, doc.error_message)
        return doc

    async def test_generate_token_requires_the_kb_owner(
        self, api_client, db_session, test_user, viewer_user, admin_user, test_kb, grant_role
    ):
        kb_id = test_kb.id
        assert (await api_client.get(f"{API}/generate-token/{kb_id}")).status_code == 401
        # 没有 kb:update 权限 (viewer): 403 —— 令牌能读库、写文档, 权限不能比本人直接调接口大
        denied = await api_client.get(f"{API}/generate-token/{kb_id}", headers=viewer_user.auth_headers)
        assert denied.status_code == 403 and "kb:update" in denied.json()["detail"]
        # 有 kb:update 权限、但不是这个知识库的所有者: 404 (不泄露知识库是否存在), 拿不到令牌
        await grant_role(db_session, viewer_user, "editor")
        assert (
            await api_client.get(f"{API}/generate-token/{kb_id}", headers=viewer_user.auth_headers)
        ).status_code == 404
        assert (
            await api_client.get(f"{API}/generate-token/{kb_id}", headers=admin_user.auth_headers)
        ).status_code == 200
        # 不存在的知识库 / 不认识的渠道
        assert (await api_client.get(f"{API}/generate-token/999999", headers=test_user.auth_headers)).status_code == 404
        bad_channel = await api_client.get(
            f"{API}/generate-token/{kb_id}", params={"channel": "pigeon"}, headers=test_user.auth_headers
        )
        assert bad_channel.status_code == 400
        assert bad_channel.json() == {
            "detail": "channel 必须是 ['custom', 'generic_http', 'shopify', 'slack', 'wechat'] 之一"
        }

    async def test_generated_token_answers_from_the_kb(
        self, api_client, db_session, test_user, test_kb, mock_llm_provider
    ):
        """有效渠道 + webhook: 不带任何登录信息, 回答和引用都来自令牌对应的那个 (私有) 知识库"""
        data = await self._generate(api_client, test_user, test_kb.id)
        assert data["ok"] is True
        assert data["kb_id"] == test_kb.id
        assert data["channel"] == "generic_http"
        assert _TOKEN_RE.match(data["token"])
        assert data["webhook_url"] == f"{API}/webhook/{data['token']}"
        doc = await self._ingest(db_session, test_kb.id, "faq.txt", KB_FACT)

        resp = await api_client.post(
            data["webhook_url"],
            json={"query": KB_QUESTION, "user_id": "shopify_customer_1", "conversation_id": "conv-77"},
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["answer"].startswith("根据知识库中的信息：")
        assert KB_ONLY_PART in body["answer"]  # 只在知识库里有、问题里没有的事实 → 回答确实取自知识库
        assert body["debug"] == {"kb_id": test_kb.id, "external_user": "shopify_customer_1", "external_conv": "conv-77"}
        assert len(body["sources"]) == 1
        source = body["sources"][0]
        assert (source["document_id"], source["source"], source["document_filename"], source["content"]) == (
            doc.id,
            "faq.txt",
            "faq.txt",
            KB_FACT,
        )
        assert 0 < source["score"] <= 1
        # 用过之后记下最近使用时间
        assert (await _channel_row(db_session, data["channel_id"]))["last_used_at"] is not None

        # 这个知识库是私有的: 同一个问题不带令牌直接问, 是进不来的
        anonymous = await api_client.post(
            "/api/v1/chat/message", json={"knowledge_base_id": test_kb.id, "message": KB_QUESTION}
        )
        assert anonymous.status_code == 403

    async def test_raw_token_is_only_in_the_generate_response(self, api_client, db_session, test_user, test_kb):
        """明文令牌只在生成那一次的响应里出现: 渠道列表、数据库行、审计日志里都只有哈希 / 前几位 / ***"""
        data = await self._generate(api_client, test_user, test_kb.id)
        raw = data["token"]

        listing = await api_client.get(f"{API}/channels/{test_kb.id}", headers=test_user.auth_headers)
        assert listing.status_code == 200
        assert raw not in listing.text
        channels = listing.json()["channels"]
        assert len(channels) == 1
        assert channels[0]["id"] == data["channel_id"]
        assert channels[0]["token_hint"] == raw[:10]
        assert channels[0]["is_active"] is True
        assert "token" not in channels[0]

        rows = (
            (
                await db_session.execute(
                    select(IntegrationChannel.__table__).where(IntegrationChannel.knowledge_base_id == test_kb.id)
                )
            )
            .mappings()
            .all()
        )
        assert len(rows) == 1
        assert rows[0]["token_hash"] == _sha256(raw)
        assert all(raw not in str(value) for value in dict(rows[0]).values())

        # 用令牌打一次 webhook: 路径里的令牌不能原样进审计表
        resp = await api_client.post(data["webhook_url"], json={"query": KB_QUESTION})
        assert resp.status_code == 200
        await wait_for_pending_audit_writes()
        audit_rows = (await db_session.execute(select(AuditLog.path, AuditLog.request_body))).all()
        assert [row.path for row in audit_rows if "/webhook/" in row.path] == [f"{API}/webhook/***"]
        assert all(raw not in str(tuple(row)) for row in audit_rows)

    async def test_revoked_token_no_longer_works(
        self, api_client, db_session, test_user, viewer_user, test_kb, grant_role
    ):
        data = await self._generate(api_client, test_user, test_kb.id)
        url = data["webhook_url"]
        channel_url = f"{API}/channels/{test_kb.id}/{data['channel_id']}"
        assert (await api_client.post(url, json={"query": KB_QUESTION})).status_code == 200

        # 没有 kb:update 权限的吊销不了; 有权限但不是所有者的也吊销不了; 路径里的 kb_id 和渠道对不上同样不行。令牌继续有效
        assert (await api_client.delete(channel_url, headers=viewer_user.auth_headers)).status_code == 403
        await grant_role(db_session, viewer_user, "editor")
        assert (await api_client.delete(channel_url, headers=viewer_user.auth_headers)).status_code == 404
        wrong_kb = await api_client.delete(
            f"{API}/channels/999999/{data['channel_id']}", headers=test_user.auth_headers
        )
        assert wrong_kb.status_code == 404
        assert (await api_client.post(url, json={"query": KB_QUESTION})).status_code == 200

        revoked = await api_client.delete(channel_url, headers=test_user.auth_headers)
        assert revoked.status_code == 200
        assert revoked.json() == {
            "ok": True,
            "kb_id": test_kb.id,
            "channel_id": data["channel_id"],
            "message": "已吊销",
        }

        denied = await api_client.post(url, json={"query": KB_QUESTION})
        assert denied.status_code == 401
        assert denied.json() == {"detail": "无效或已吊销的 webhook token"}

        listing = await api_client.get(f"{API}/channels/{test_kb.id}", headers=test_user.auth_headers)
        assert [channel["is_active"] for channel in listing.json()["channels"]] == [False]
        # 不存在的渠道
        assert (
            await api_client.delete(f"{API}/channels/{test_kb.id}/999999", headers=test_user.auth_headers)
        ).status_code == 404

    async def test_token_of_one_kb_does_not_open_another(
        self, api_client, db_session, test_user, test_kb, mock_llm_provider
    ):
        """令牌只对签发它的那个知识库有效: 拿 A 的令牌去问 B 的内容, 回答和引用都只能来自 A"""
        kb_b = await KnowledgeBaseService(db_session).create(
            KnowledgeBaseCreate(name="另一个私有库", description=""), user_id=test_user.id
        )
        price = "ZEBRA-42 电动滑板车售价 2999 元，仅限门店自提。"
        await self._ingest(db_session, kb_b.id, "price.txt", price)
        await self._ingest(db_session, test_kb.id, "faq.txt", KB_FACT)
        token_a = (await self._generate(api_client, test_user, test_kb.id))["token"]

        resp = await api_client.post(f"{API}/webhook/{token_a}", json={"query": "ZEBRA-42 电动滑板车售价"})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["debug"]["kb_id"] == test_kb.id
        assert "2999" not in body["answer"]
        assert "2999" not in json.dumps(body["sources"], ensure_ascii=False)
        kb_a_docs = await _kb_document_ids(db_session, test_kb.id)
        assert all(source["document_id"] in kb_a_docs for source in body["sources"])
        # A 的渠道也不会出现在 B 的渠道列表里
        listing_b = await api_client.get(f"{API}/channels/{kb_b.id}", headers=test_user.auth_headers)
        assert listing_b.status_code == 200
        assert listing_b.json()["channels"] == []

    async def test_forged_legacy_tokens_are_rejected_by_the_webhook_endpoint(
        self, api_client, db_session, test_user, test_kb
    ):
        """D3 验收: 用旧算法 (默认 salt / SECRET_KEY) 给任意知识库算出来的令牌 → 401, 写不进任何数据"""
        await self._generate(api_client, test_user, test_kb.id)  # 库里有真实渠道, 伪造的也必须对不上
        order_body = _json_bytes({"id": 1001, "name": "#1001", "email": "buyer@example.com", "total_price": "199.00"})

        for forged in _legacy_forgeries("generic_http", test_kb.id):
            chat = await api_client.post(f"{API}/webhook/{forged}", json={"query": KB_QUESTION, "user_id": "attacker"})
            assert chat.status_code == 401, forged
            assert chat.json() == {"detail": "无效或已吊销的 webhook token"}
            sync = await api_client.post(
                f"{API}/webhook/{forged}", content=order_body, headers={"X-Shopify-Topic": "orders/create"}
            )
            assert sync.status_code == 401, forged

        assert await _kb_document_ids(db_session, test_kb.id) == []

    async def test_shopify_channel_requires_a_valid_hmac(
        self, api_client, db_session, test_user, test_kb, monkeypatch, mock_llm_provider
    ):
        """M2-1: Shopify 渠道强制验签 —— 没带 / 带错 / 签的不是这个请求体, 都是 401"""
        monkeypatch.setattr(settings, "SHOPIFY_WEBHOOK_SECRET", SHOPIFY_SECRET)
        data = await self._generate(api_client, test_user, test_kb.id, channel="shopify")
        doc = await self._ingest(db_session, test_kb.id, "faq.txt", KB_FACT)
        raw_body = _json_bytes({"query": KB_QUESTION})

        missing = await api_client.post(
            data["webhook_url"], content=raw_body, headers={"content-type": "application/json"}
        )
        assert missing.status_code == 401
        assert missing.json() == {"detail": "Shopify HMAC 校验失败"}
        wrong_secret = await api_client.post(
            data["webhook_url"],
            content=raw_body,
            headers={"X-Shopify-Hmac-Sha256": _shopify_hmac("not-the-secret", raw_body)},
        )
        assert wrong_secret.status_code == 401
        other_body = await api_client.post(
            data["webhook_url"],
            content=raw_body,
            headers={"X-Shopify-Hmac-Sha256": _shopify_hmac(SHOPIFY_SECRET, _json_bytes({"query": "另一个问题"}))},
        )
        assert other_body.status_code == 401

        signed = await api_client.post(
            data["webhook_url"],
            content=raw_body,
            headers={"X-Shopify-Hmac-Sha256": _shopify_hmac(SHOPIFY_SECRET, raw_body)},
        )
        assert signed.status_code == 200, signed.text
        body = signed.json()
        assert body["ok"] is True
        assert body["plain"].startswith("根据知识库中的信息：")
        assert KB_ONLY_PART in body["plain"]
        assert KB_ONLY_PART in body["message_html"]
        assert [source["document_id"] for source in body["sources"]] == [doc.id]

    async def test_shopify_channel_without_configured_secret_is_503(self, api_client, test_user, test_kb, monkeypatch):
        """没配 SHOPIFY_WEBHOOK_SECRET 时无法验签: 拒绝 (503), 而不是放行"""
        monkeypatch.setattr(settings, "SHOPIFY_WEBHOOK_SECRET", "")
        data = await self._generate(api_client, test_user, test_kb.id, channel="shopify")

        resp = await api_client.post(data["webhook_url"], json={"query": KB_QUESTION})

        assert resp.status_code == 503
        assert resp.json() == {"detail": "未配置 SHOPIFY_WEBHOOK_SECRET，无法校验 Shopify Webhook"}

    async def test_shopify_order_sync_checks_hmac_before_writing(
        self, api_client, db_session, test_user, test_kb, monkeypatch
    ):
        """带 X-Shopify-Topic 的请求走订单入库: 令牌有效但签名不对 → 401 且一行都不写; 签名正确 → 订单变成可检索的文档"""
        monkeypatch.setattr(settings, "SHOPIFY_WEBHOOK_SECRET", SHOPIFY_SECRET)
        data = await self._generate(api_client, test_user, test_kb.id)
        raw_body = _json_bytes(
            {
                "id": 1001,
                "name": "#1001",
                "email": "buyer@example.com",
                "financial_status": "paid",
                "total_price": "199.00",
                "currency": "USD",
            }
        )
        headers = {"X-Shopify-Topic": "orders/create", "content-type": "application/json"}

        unsigned = await api_client.post(data["webhook_url"], content=raw_body, headers=headers)
        assert unsigned.status_code == 401
        assert await _kb_document_ids(db_session, test_kb.id) == []

        signed = await api_client.post(
            data["webhook_url"],
            content=raw_body,
            headers={**headers, "X-Shopify-Hmac-Sha256": _shopify_hmac(SHOPIFY_SECRET, raw_body)},
        )
        assert signed.status_code == 200, signed.text
        result = signed.json()
        assert result.pop("document_id") in await _kb_document_ids(db_session, test_kb.id)
        assert result == {
            "ok": True,
            "ingested": True,
            "mode": "sync",
            "topic": "orders/create",
            "kind": "order",
            "filename": "shopify_order__1001.txt",
            "document_status": "processed",
            "error": None,
        }
        documents = (
            (await db_session.execute(select(Document).where(Document.knowledge_base_id == test_kb.id))).scalars().all()
        )
        assert [(d.filename, d.status, d.description, d.file_path) for d in documents] == [
            ("shopify_order__1001.txt", "processed", "orders/create", None)
        ]
        assert "订单金额: 199.00 USD" in documents[0].content_text

    async def test_webhook_without_a_message_does_not_call_rag(
        self, api_client, test_user, test_kb, mock_llm_provider, monkeypatch
    ):
        """请求体里提取不出客户消息: ok=False, 不去调用 LLM"""
        llm_calls = []
        original_chat = mock_llm_provider.chat

        def _recording_chat(*args, **kwargs):
            llm_calls.append(args)
            return original_chat(*args, **kwargs)

        monkeypatch.setattr(mock_llm_provider, "chat", _recording_chat)
        data = await self._generate(api_client, test_user, test_kb.id)

        resp = await api_client.post(data["webhook_url"], json={"user_id": "cust_1"})

        assert resp.status_code == 200
        assert resp.json() == {"ok": False, "answer": "", "_debug": "无法从请求体中提取客户消息"}
        assert llm_calls == []
