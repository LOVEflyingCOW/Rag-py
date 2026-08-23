"""B1 · 单元测试 — Shopify 订单/产品入库归一化 + Webhook Token

对应模块: app.services.integration_service (纯函数，无 DB / Redis 依赖)
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.services.integration_service import IntegrationService  # noqa: E402


# ---- 同步主题识别 ----

@pytest.mark.parametrize("topic", [
    "orders/create", "orders/update", "orders/updated", "orders/cancelled",
    "orders/fulfilled", "orders/paid", "orders/partially_fulfilled",
])
def test_detect_order_topic(topic):
    assert IntegrationService.detect_shopify_sync_topic(topic) == "order"


@pytest.mark.parametrize("topic", [
    "products/create", "products/update", "products/updated", "products/delete",
])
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
    text = IntegrationService.normalize_shopify_order({
        "id": 1001,
        "name": "#1001",
        "email": "buyer@example.com",
        "financial_status": "paid",
        "fulfillment_status": "fulfilled",
        "total_price": "199.00",
        "currency": "USD",
    })
    assert "Shopify 订单" in text
    assert "#1001" in text
    assert "订单ID: 1001" in text
    assert "buyer@example.com" in text
    assert "199.00 USD" in text


def test_normalize_order_with_line_items_and_customer():
    text = IntegrationService.normalize_shopify_order({
        "name": "#2002",
        "customer": {"first_name": "张", "last_name": "三", "email": "zs@example.com"},
        "line_items": [
            {"title": "T恤", "quantity": 2, "sku": "SKU-1", "price": "59.00"},
        ],
    })
    assert "客户: 张 三" in text
    assert "T恤 x 2" in text
    assert "SKU: SKU-1" in text


def test_normalize_order_with_shipping_address():
    text = IntegrationService.normalize_shopify_order({
        "name": "#3003",
        "shipping_address": {
            "name": "李四", "address1": "中关村大街 1 号",
            "city": "北京", "country": "中国", "zip": "100000",
        },
    })
    assert "收货地址" in text
    assert "北京" in text and "中国" in text


# ---- 产品归一化 ----

def test_normalize_product_empty_input():
    assert IntegrationService.normalize_shopify_product(None) == ""
    assert IntegrationService.normalize_shopify_product([]) == ""


def test_normalize_product_basic_and_variants():
    text = IntegrationService.normalize_shopify_product({
        "id": 777,
        "title": "无线耳机",
        "handle": "wireless-earbuds",
        "vendor": "Acme",
        "product_type": "Electronics",
        "body_html": "<p>降噪<b>耳机</b>&nbsp;介绍</p>",
        "variants": [
            {"title": "黑色", "sku": "WE-BLK", "price": "299.00", "inventory_quantity": 10},
        ],
    })
    assert "Shopify 产品" in text
    assert "无线耳机" in text
    assert "供应商: Acme" in text
    assert "黑色" in text and "SKU: WE-BLK" in text
    # HTML 被剥离为纯文本
    assert "降噪 耳机 介绍" in text
    assert "<p>" not in text and "<b>" not in text


# ---- 文件名生成 ----

def test_build_sync_filename_order():
    name = IntegrationService.build_sync_filename("order", {"name": "#1001"})
    assert name == "shopify_order__1001.txt"


def test_build_sync_filename_product_sanitizes():
    name = IntegrationService.build_sync_filename("product", {"title": "A/B 测试:产品"})
    assert name.startswith("shopify_product_")
    assert " " not in name and ":" not in name and "/" not in name


# ---- Webhook Token 往返 ----

def test_webhook_token_roundtrip():
    token = IntegrationService.generate_webhook_token("shopify", 12)
    assert IntegrationService.verify_webhook_token(token) == ("shopify", 12)


def test_webhook_token_generic_http_roundtrip():
    token = IntegrationService.generate_webhook_token("generic_http", 3)
    assert IntegrationService.verify_webhook_token(token) == ("generic_http", 3)


def test_webhook_token_invalid():
    assert IntegrationService.verify_webhook_token(None) is None
    assert IntegrationService.verify_webhook_token("") is None
    assert IntegrationService.verify_webhook_token("not-a-valid-token") is None