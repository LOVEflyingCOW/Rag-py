"""外部渠道集成 API —— Shopify / 通用 Webhook 接入

端点:
  POST /integration/generic/{kb_id}/chat        通用 HTTP 客服 (公开知识库匿名可用; 私有知识库需要所有者)
  POST /integration/webhook/{token}              带令牌的 Webhook (适合 Shopify 后台配置)
  GET  /integration/generate-token/{kb_id}       生成 webhook 令牌 (需要登录 + 知识库所有者); 明文只返回这一次
  GET  /integration/channels/{kb_id}             这个知识库的渠道列表 (不含令牌)
  DELETE /integration/channels/{kb_id}/{id}      吊销一个令牌

令牌机制见 app.services.webhook_tokens: 随机生成, 库里只存哈希, 可以单独吊销。
Shopify 渠道强制校验 X-Shopify-Hmac-Sha256 (需要配置 SHOPIFY_WEBHOOK_SECRET)。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_db_dep, optional_permission, require_permission
from app.core.config import settings
from app.core.logging import logger
from app.models.entities.knowledge_base import KnowledgeBase
from app.processors.llm.llm_service import ChatMessage
from app.services import webhook_tokens
from app.services.access import kb_readable, requires_kb_owner_or_admin
from app.services.agent_service import AGENT_MAX_TURNS, AgentService
from app.services.chat_service import RAGPipeline
from app.services.document_service import DocumentService
from app.services.integration_service import (
    CHANNEL_GENERIC,
    CHANNEL_SHOPIFY,
    VALID_CHANNELS,
    IntegrationService,
    OutboundReply,
)


router = APIRouter(prefix="/integration", tags=["Integration"])

REJECT_TEXT = "很抱歉，在知识库中未能检索到足够的相关信息来回答您的问题。"
FAILURE_TEXT = "抱歉，系统处理您的问题时出现了临时故障，请稍后重试。"


# ---------- 请求/响应模型 ----------


class GenericChatRequest(BaseModel):
    """通用 Chat 请求（前端/Shopify App Proxy 可用）"""

    query: str = Field(..., min_length=1, max_length=4000)
    user_id: Optional[str] = Field(default=None, max_length=200, description="外部系统里的用户标识")
    conversation_id: Optional[str] = Field(default=None, max_length=200)
    use_agent: bool = False  # True = 使用 Agent(多步推理), False = 普通 RAG
    max_turns: int = Field(default=2, ge=1, le=AGENT_MAX_TURNS)
    history: Optional[List[Dict[str, str]]] = Field(default=None, max_items=20)
    metadata: Optional[Dict[str, Any]] = None


class GenerateTokenRequest(BaseModel):
    """生成 Webhook Token 请求 (兼容旧字段)"""

    channel: str = "generic_http"
    kb_id: int


# ---------- 工具 ----------


def _client_ip(request: Request, x_forwarded_for: Optional[str]) -> str:
    return x_forwarded_for or (request.client.host if request.client else "")


def _history_messages(history: Optional[list]) -> List[ChatMessage]:
    """外部传入的历史: 只接受 user / assistant 两种角色 (system 消息只能由服务端生成)"""
    return [
        ChatMessage(role=item["role"], content=str(item["content"])[:8000])
        for item in (history or [])
        if isinstance(item, dict) and item.get("role") in {"user", "assistant"} and item.get("content")
    ]


async def _answer_with_rag(
    db: AsyncSession,
    kb_id: int,
    query_text: str,
    *,
    user_id: Optional[int] = None,
    history: Optional[list] = None,
    top_k: int = 5,
    access_checked: bool = False,
) -> tuple[str, list]:
    """检索 + 生成 (和主问答接口走同一条路径)。返回 (回答, 引用来源)。"""
    result = await RAGPipeline(db).answer(
        kb_id,
        query_text,
        user_id=user_id,
        history=_history_messages(history),
        top_k=top_k,
        access_checked=access_checked,
    )
    if not result.success:
        logger.warning("integration RAG failed for kb %s: %s", kb_id, result.error)
        return FAILURE_TEXT, []
    sources: list = [
        {
            "chunk_id": chunk.chunk_id,
            "document_id": chunk.document_id,
            "source": chunk.document_filename,
            "document_filename": chunk.document_filename,
            "score": round(chunk.score, 4),
            "content": chunk.content[:300],
        }
        for chunk in result.retrieved_chunks
    ]
    return result.llm_answer, sources


def _verify_shopify_hmac(raw_body: bytes, hmac_header: str) -> bool:
    secret = (settings.SHOPIFY_WEBHOOK_SECRET or "").strip()
    if not secret:
        return False
    try:
        digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
        expected = base64.b64encode(digest).decode("utf-8")
        return hmac.compare_digest(expected, hmac_header)
    except Exception:
        return False


# ---------- 1) 通用 HTTP Chat 入口（最简接入方式） ----------


@router.post("/generic/{kb_id}/chat")
async def generic_chat(
    kb_id: int,
    payload: GenericChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
    user: Optional[CurrentUser] = Depends(optional_permission("chat", "use")),
    x_forwarded_for: Optional[str] = Header(default=None),
):
    """通用 HTTP 客服聊天接口 —— 推荐给 Shopify App Proxy 或自家前端直接调用

    匿名只能访问公开知识库; 私有知识库需要以有 chat:use 权限的用户身份登录 (和 /chat/message 同一套规则)。
    """
    started = time.perf_counter()

    query = payload.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="query 不能为空")
    if payload.use_agent and user is None:
        # Agent 会连续调用工具、读多份文档: 和 /agent/run 一样只对登录用户开放
        raise HTTPException(status_code=403, detail="Agent 模式需要登录")

    user_id = user.user_id if user else None
    kb = await kb_readable(db, kb_id, user_id)
    if kb is None:
        exists = (await db.execute(select(KnowledgeBase.id).where(KnowledgeBase.id == kb_id))).first()
        if exists is None:
            raise HTTPException(status_code=404, detail=f"知识库 #{kb_id} 不存在")
        raise HTTPException(status_code=403, detail="无权访问该知识库")

    answer_text, sources, steps_for_output = "", [], []
    try:
        if payload.use_agent:
            agent_result = await AgentService(db).run(
                query=query,
                kb_id=kb_id,
                user_id=user_id,
                max_turns=payload.max_turns,
                history=payload.history,
            )
            if not agent_result.success:
                raise RuntimeError(agent_result.error or "Agent 执行失败")
            answer_text = agent_result.answer
            steps_for_output = [
                {
                    "thought": step.thought,
                    "action": step.action,
                    "action_input": step.action_input,
                    "observation": step.observation[:500],
                    "latency_ms": round(step.latency_ms, 1),
                }
                for step in agent_result.steps
            ]
        else:
            answer_text, sources = await _answer_with_rag(db, kb_id, query, user_id=user_id, history=payload.history)
    except HTTPException:
        raise
    except Exception:
        # 友好降级：返回一条默认提示，而不是 500
        logger.exception("Integration generic_chat exception")
        answer_text, sources, steps_for_output = FAILURE_TEXT, [], []

    reply = OutboundReply(
        answer_text=answer_text,
        sources=sources,
        agent_steps=steps_for_output,
        latency_ms=(time.perf_counter() - started) * 1000,
        raw_context={
            "kb_id": kb_id,
            "channel": CHANNEL_GENERIC,
        },
    )
    return IntegrationService(db).render_reply_for_channel(CHANNEL_SHOPIFY, reply)


# ---------- 2) 带令牌的 Webhook 入口（适合 Shopify 后台 Webhook 配置） ----------


@router.post("/webhook/{token}")
async def webhook_entry(
    token: str,
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
    x_shopify_topic: Optional[str] = Header(default=None),
    x_shopify_hmac_sha256: Optional[str] = Header(default=None),
):
    """带令牌的 Webhook 接入点

    用法:
      1. 调用 GET /integration/generate-token/{kb_id}?channel=shopify 得到令牌 (只显示一次)
      2. 在 Shopify 后台 → Settings → Notifications → Webhooks 填入
         POST https://<你的域名>/api/v1/integration/webhook/{token}
    """
    # A) 校验令牌 (随机令牌, 库里只存哈希)
    channel = await webhook_tokens.authenticate(db, token)
    if channel is None:
        raise HTTPException(status_code=401, detail="无效或已吊销的 webhook token")
    kb_id = channel.knowledge_base_id
    channel_from_token = channel.channel

    # B) 解析请求体 (JSON / form)
    raw_body = await request.body()
    payload: Dict[str, Any] = {}
    if raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8", errors="ignore"))
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            payload = {"raw": raw_body.decode("utf-8", errors="ignore")[:2000]}

    # C) Shopify Webhook 强制验签 (shopify 渠道必须配置 SHOPIFY_WEBHOOK_SECRET)
    is_shopify = channel_from_token == CHANNEL_SHOPIFY or bool(x_shopify_topic)
    if is_shopify:
        if not settings.SHOPIFY_WEBHOOK_SECRET:
            logger.error("Shopify webhook received but SHOPIFY_WEBHOOK_SECRET is not configured")
            raise HTTPException(status_code=503, detail="未配置 SHOPIFY_WEBHOOK_SECRET，无法校验 Shopify Webhook")
        if not x_shopify_hmac_sha256 or not _verify_shopify_hmac(raw_body, x_shopify_hmac_sha256):
            raise HTTPException(status_code=401, detail="Shopify HMAC 校验失败")

    # D) Shopify 订单/产品同步 —— 入库为可检索内容 (不进入 RAG 对话流程)
    topic = (x_shopify_topic or "").strip()
    sync_kind = IntegrationService.detect_shopify_sync_topic(topic)
    if sync_kind:
        integration = IntegrationService(db)
        text = (
            integration.normalize_shopify_order(payload)
            if sync_kind == "order"
            else integration.normalize_shopify_product(payload)
        )
        if not text or len(text.strip()) < 10:
            return {"ok": False, "ingested": False, "topic": topic, "_debug": "无法从订单/产品负载生成文本"}
        filename = integration.build_sync_filename(sync_kind, payload)
        doc = await DocumentService(db).ingest_text(kb_id, filename, text, description=topic)
        if doc is None:
            return {"ok": False, "ingested": False, "topic": topic, "_debug": "目标知识库不存在或文本过短"}
        return {
            "ok": True,
            "ingested": doc.status == "processed",
            "mode": "sync",
            "topic": topic,
            "kind": sync_kind,
            "document_id": doc.id,
            "filename": filename,
            "document_status": doc.status,
            "error": doc.error_message,
        }

    # E) 根据渠道选择解析器, 再走 RAG (和主问答接口同一条检索路径)
    integration = IntegrationService(db)
    if is_shopify:
        headers_dict = {
            "content-type": request.headers.get("content-type", ""),
            "x-shopify-topic": x_shopify_topic or "",
            "x-shopify-hmac-sha256": x_shopify_hmac_sha256 or "",
        }
        for name, value in request.headers.items():
            headers_dict.setdefault(name.lower(), value)
        msg = integration.parse_shopify_webhook(payload, headers_dict, kb_id)
        channel_used = CHANNEL_SHOPIFY
    else:
        msg = integration.parse_generic_http(payload, kb_id)
        channel_used = CHANNEL_GENERIC

    if msg is None:
        return {"ok": False, "answer": "", "_debug": "无法从请求体中提取客户消息"}

    started = time.perf_counter()
    try:
        # 令牌已经证明了这个渠道有权访问该知识库 (私有库也可以)
        answer_text, sources = await _answer_with_rag(db, kb_id, msg.query_text, access_checked=True)
    except Exception:
        logger.exception("Webhook RAG 异常")
        answer_text, sources = "系统处理中出现临时问题，请稍后再试。", []

    reply = OutboundReply(
        answer_text=answer_text,
        sources=sources,
        latency_ms=(time.perf_counter() - started) * 1000,
        raw_context={
            "kb_id": kb_id,
            "external_user": msg.external_user_id,
            "external_conv": msg.external_conversation_id,
        },
    )
    return integration.render_reply_for_channel(channel_used, reply)


# ---------- 3) 令牌管理 ----------


@router.get("/generate-token/{kb_id}")
async def generate_webhook_token_endpoint(
    kb_id: int,
    channel: str = "generic_http",
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "update")),
):
    """生成 Webhook 访问令牌（需要 kb:update 权限，且为知识库 owner 或管理员）。明文令牌只在这次响应里出现。

    令牌能用来读这个知识库、写入文档: 权限不能比「自己直接调接口」大, 所以没有任何角色的用户不能签发。
    """
    if channel not in VALID_CHANNELS:
        raise HTTPException(status_code=400, detail=f"channel 必须是 {sorted(VALID_CHANNELS)} 之一")
    kb = await requires_kb_owner_or_admin(db, kb_id, user_id=user.user_id, is_admin=user.is_admin)
    if kb is None:
        raise HTTPException(status_code=404, detail="知识库不存在或无权访问")

    record, raw_token = await webhook_tokens.create_channel(
        db, kb_id, channel, created_by=user.user_id, label=f"created via API by {user.username}"
    )
    return {
        "ok": True,
        "channel_id": record.id,
        "channel": channel,
        "kb_id": kb_id,
        "webhook_url": f"/api/v1/integration/webhook/{raw_token}",
        "token": raw_token,
        "expires_at": record.expires_at,
        "notice": "令牌只显示这一次; 丢失或泄露请重新生成并吊销旧的 (DELETE /integration/channels/{kb_id}/{channel_id})",
        "shopify_instructions": {
            "步骤1": "Shopify 后台 → Settings → Notifications → Webhooks → Create webhook",
            "步骤2": "Event 选: Order creation / 其他需要的事件 (并配置 SHOPIFY_WEBHOOK_SECRET 用于校验 HMAC)",
            "步骤3": "URL 填入: https://<你的域名>/api/v1/integration/webhook/" + "<上面的 token>",
            "步骤4": "保存，Shopify 会发 test webhook，应返回 ok=true 的 JSON",
        },
    }


@router.get("/channels/{kb_id}")
async def list_channels(
    kb_id: int,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "read")),
):
    """知识库的渠道列表 (不含令牌明文; 需要 kb:read 权限)"""
    channels = await webhook_tokens.list_channels(db, kb_id, user_id=user.user_id, is_admin=user.is_admin)
    if channels is None:
        raise HTTPException(status_code=404, detail="知识库不存在或无权访问")
    return {"ok": True, "kb_id": kb_id, "channels": [webhook_tokens.channel_summary(c) for c in channels]}


@router.delete("/channels/{kb_id}/{channel_id}")
async def revoke_channel(
    kb_id: int,
    channel_id: int,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("kb", "update")),
):
    """吊销一个 webhook 令牌 (渠道必须属于路径里的这个知识库)"""
    ok = await webhook_tokens.revoke_channel(
        db, channel_id, user_id=user.user_id, is_admin=user.is_admin, knowledge_base_id=kb_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="渠道不存在或无权操作")
    return {"ok": True, "kb_id": kb_id, "channel_id": channel_id, "message": "已吊销"}


# ---------- 4) 根路径 ----------


@router.get("/")
async def integration_root():
    return {
        "service": "integration",
        "description": "外部渠道集成（Shopify / 通用 HTTP Webhook / 微信等）",
        "endpoints": {
            "POST /integration/generic/{kb_id}/chat": "通用 HTTP 聊天（推荐 Shopify App Proxy + 自家前端）",
            "POST /integration/webhook/{token}": "带令牌的 Webhook 入口（Shopify 后台配置）",
            "GET /integration/generate-token/{kb_id}?channel=shopify|generic_http": "生成 webhook 令牌",
            "GET /integration/channels/{kb_id}": "渠道列表",
            "DELETE /integration/channels/{kb_id}/{channel_id}": "吊销令牌",
        },
        "channels": sorted(VALID_CHANNELS),
    }


__all__ = ["router"]
