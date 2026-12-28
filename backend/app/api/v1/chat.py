"""Chat API - RAG 问答

POST /chat/message          单轮 / 多轮问答
POST /chat/message/stream   流式问答 (SSE)
POST /chat/search/{kb_id}   只检索、不调用 LLM
GET  /chat/provider         当前 LLM 配置

匿名用户可以访问公开知识库; 登录用户需要有 chat:use 权限。
对话历史 (history) 只接受 user / assistant 两种角色。

多轮记忆放在服务端: 请求带 conversation_id 时, 最近几轮对话从会话里取 (不再依赖客户端把历史传回来),
这一轮的提问和回答 (连同引用的片段) 也会存进会话。会话用 POST /conversation 创建。
没给 conversation_id 就是不保存的单次问答, 行为和以前一样 (history 照用)。
"""

from __future__ import annotations

import json

from typing import List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_db_dep, optional_permission
from app.core.config import settings
from app.core.logging import logger
from app.models.entities.conversation import Conversation
from app.models.response import ApiResponse
from app.models.schemas import (
    ChatRequest,
    ChatResponse,
    CitationItem,
    LLMProviderInfo,
    RetrievedChunkItem,
)
from app.processors.llm.llm_service import ChatMessage
from app.services.access import kb_readable
from app.services.chat_service import RAGPipeline
from app.services.conversation_service import ConversationService


router = APIRouter(prefix="/chat", tags=["Chat"])

# 多轮对话最多带多少条历史
MAX_HISTORY_MESSAGES = 8


class ChatSearchRequest(BaseModel):
    """只检索不问答"""

    query_text: str = Field(..., min_length=1, max_length=2048)
    top_k: int = Field(default=5, ge=1, le=50)
    min_score: Optional[float] = Field(default=None, ge=0.0, le=1.0, description="默认 null = 用系统配置的相关性下限")


def _pipeline(db: AsyncSession) -> RAGPipeline:
    return RAGPipeline(db)


async def _require_kb_access(db: AsyncSession, kb_id: int, current_user: Optional[CurrentUser]) -> None:
    """公开知识库任何人可用; 私有知识库只有所有者 (或同租户) 可用"""
    user_id = current_user.user_id if current_user else None
    if await kb_readable(db, kb_id, user_id) is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该知识库")


def _to_history(raw_history) -> List[ChatMessage]:
    """把请求里的历史转成 ChatMessage; 只保留 user / assistant, 最多最近 MAX_HISTORY_MESSAGES 条"""
    history: List[ChatMessage] = []
    for item in raw_history or []:
        role = getattr(item, "role", None)
        content = getattr(item, "content", "") or ""
        if role == "assistant":
            history.append(ChatMessage(role="assistant", content=content))
        elif role == "user":
            history.append(ChatMessage(role="user", content=content))
        # 其它角色 (system 等) 一律丢弃: system 提示词只能由服务端生成
    return history[-MAX_HISTORY_MESSAGES:]


async def _conversation_context(
    db: AsyncSession, payload: ChatRequest, current_user: Optional[CurrentUser]
) -> Tuple[Optional[Conversation], List[ChatMessage]]:
    """带 conversation_id 的对话: 多轮记忆从服务端取, 不看请求里的 history

    会话必须属于当前用户 (别人的会话 id 一律 404 —— 否则聊天接口就成了读别人对话的后门);
    会话绑定了知识库时, 这次提问也必须是同一个知识库。
    """
    if payload.conversation_id is None:
        return None, _to_history(payload.history)
    if current_user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="带 conversation_id 的对话需要登录")
    service = ConversationService(db)
    conversation = await service.get_conversation(payload.conversation_id, current_user.user_id)
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在或无权访问")
    if conversation.knowledge_base_id is not None and conversation.knowledge_base_id != payload.knowledge_base_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="会话绑定的是知识库 %d, 不能在知识库 %d 里继续"
            % (conversation.knowledge_base_id, payload.knowledge_base_id),
        )
    history = await service.get_llm_context(
        int(conversation.id), current_user.user_id, max_turns=MAX_HISTORY_MESSAGES // 2
    )
    return conversation, history


async def _record_turn(
    db: AsyncSession,
    conversation: Conversation,
    user_id: int,
    payload: ChatRequest,
    *,
    answer: str,
    success: bool,
    model: str,
    provider: str,
    chunks: List[dict],
) -> None:
    """把这一轮 (提问 + 回答 + 引用的片段) 存进会话。

    存失败不影响已经生成的回答 (代价只是下一轮少一段记忆), 记日志就好。
    """
    try:
        service = ConversationService(db)
        await service.append_user_message(int(conversation.id), payload.message, user_id)
        await service.append_assistant_message(
            int(conversation.id),
            answer,
            user_id,
            extra={
                "success": success,
                "model": model,
                "provider": provider,
                # 引用了哪些片段: 事后能核对回答有没有依据
                "retrieved_chunks": [
                    {key: chunk.get(key) for key in ("chunk_id", "document_id", "document_filename", "score", "rank")}
                    for chunk in chunks
                ],
            },
        )
    except Exception:
        logger.exception("conversation %d: 这一轮对话没有存下来", conversation.id)


# ---------- 1) 主对话接口 ----------
@router.post("/message", response_model=ApiResponse[ChatResponse])
async def chat_message(
    payload: ChatRequest,
    current_user: Optional[CurrentUser] = Depends(optional_permission("chat", "use")),
    db: AsyncSession = Depends(get_db_dep),
):
    """RAG 对话 —— 单轮/多轮对话

    流程：
      1. 用户 query 向量化
      2. 在指定知识库里做向量 + 关键词混合检索
      3. 组装 system prompt（含幻觉抑制规则 + 上下文）
      4. 加入对话历史: 带 conversation_id 时取服务端会话里的最近几轮, 否则用请求里的 history
      5. 调 LLM 生成回答
      6. 带 conversation_id 时把这一轮存进会话
    """
    await _require_kb_access(db, payload.knowledge_base_id, current_user)
    conversation, history = await _conversation_context(db, payload, current_user)

    rag_result = await _pipeline(db).answer(
        payload.knowledge_base_id,
        payload.message,
        user_id=current_user.user_id if current_user else None,
        history=history,
        top_k=payload.top_k,
        min_score=payload.min_score,
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
        debug_include_system_prompt=payload.include_raw,
    )
    if conversation is not None and current_user is not None:
        await _record_turn(
            db,
            conversation,
            current_user.user_id,
            payload,
            answer=rag_result.llm_answer,
            success=rag_result.success,
            model=rag_result.model,
            provider=rag_result.provider,
            chunks=[c.to_dict() for c in rag_result.retrieved_chunks],
        )

    retrieved_items = [
        RetrievedChunkItem(
            chunk_id=c.chunk_id,
            score=c.score,
            document_id=c.document_id,
            document_filename=c.document_filename,
            content=c.content if payload.include_raw else c.content[:200],
        )
        for c in rag_result.retrieved_chunks
    ]

    return ApiResponse[ChatResponse](
        data=ChatResponse(
            query=rag_result.query,
            answer=rag_result.llm_answer,
            model=rag_result.model,
            provider=rag_result.provider,
            success=rag_result.success,
            refused=rag_result.refused,
            error=rag_result.error,
            latency_ms=round(rag_result.latency_ms, 1),
            retrieved_chunks=retrieved_items,
            citations=[
                CitationItem(
                    index=c.index,
                    chunk_id=c.chunk_id,
                    document_id=c.document_id,
                    document_filename=c.document_filename,
                )
                for c in rag_result.citations
            ],
            system_prompt=rag_result.system_prompt if payload.include_raw else None,
            conversation_id=int(conversation.id) if conversation is not None else None,
        )
    )


# ---------- 2) 仅搜索（不调用 LLM）----------
@router.post("/search/{kb_id}", response_model=ApiResponse[dict])
async def chat_search_only(
    kb_id: int,
    payload: ChatSearchRequest,
    current_user: Optional[CurrentUser] = Depends(optional_permission("chat", "use")),
    db: AsyncSession = Depends(get_db_dep),
):
    """只做检索 —— 返回 top-k chunks，供前端预览 / 调试 (和问答用的是同一条检索路径)"""
    await _require_kb_access(db, kb_id, current_user)
    chunks = await _pipeline(db).search(
        kb_id,
        payload.query_text,
        user_id=current_user.user_id if current_user else None,
        top_k=payload.top_k,
        min_score=payload.min_score,  # None = 当前 embedding 的默认相关性下限
    )
    return ApiResponse[dict](
        data={
            "query": payload.query_text,
            "hit_count": len(chunks),
            "items": [c.to_dict() for c in chunks],
        }
    )


# ---------- 3) Provider 信息 ----------
@router.get("/provider", response_model=ApiResponse[LLMProviderInfo])
async def get_provider():
    """查看当前 LLM provider / 模型信息"""
    from app.processors.llm.llm_service import get_llm_service

    provider_name = get_llm_service().provider_name

    has_key = {
        "deepseek": bool(settings.DEEPSEEK_API_KEY),
        "openai": bool(settings.OPENAI_API_KEY),
        "custom": bool(settings.LLM_CUSTOM_API_KEY),
    }.get(provider_name, False)
    model = {
        "deepseek": settings.DEEPSEEK_MODEL,
        "openai": settings.OPENAI_MODEL,
        "custom": settings.LLM_CUSTOM_MODEL,
    }.get(provider_name, "mock-llm")

    return ApiResponse[LLMProviderInfo](
        data=LLMProviderInfo(
            provider=provider_name,
            model=model,
            has_api_key=has_key,
            supported_providers=["mock", "deepseek", "openai", "custom"],
        )
    )


# ---------- 4) 根路径 ----------
@router.get("/")
async def chat_root():
    """Chat API 根路径 —— 返回基本信息"""
    return {
        "service": "chat",
        "provider": settings.active_llm_name,
        "rag_top_k": settings.RAG_TOP_K,
        "rag_min_score": settings.min_score_for(settings.embedding_provider_name),
        "embedding": settings.embedding_provider_name,
        "endpoints": {
            "POST /chat/message": "RAG 对话",
            "POST /chat/message/stream": "RAG 流式对话(SSE)",
            "POST /chat/search/{kb_id}": "只检索，不调用 LLM",
            "GET  /chat/provider": "当前 LLM provider 信息",
        },
    }


# ---------- 5) SSE 流式对话接口 ----------
@router.post("/message/stream")
async def chat_message_stream(
    payload: ChatRequest,
    current_user: Optional[CurrentUser] = Depends(optional_permission("chat", "use")),
    db: AsyncSession = Depends(get_db_dep),
):
    """RAG 流式对话 —— 使用 Server-Sent Events (SSE)

    返回流中每一行都是一个 JSON event：
      {"type": "retrieval_done", "chunks": [...]}
      {"type": "token", "content": "..."}
      {"type": "error", "message": "...", "success": false}
      {"type": "done", "answer": "...", "model": "...", "success": true}   每个流恰好一次, 总是最后一个
    """
    await _require_kb_access(db, payload.knowledge_base_id, current_user)
    conversation, history = await _conversation_context(db, payload, current_user)

    pipeline = _pipeline(db)
    user_id = current_user.user_id if current_user else None
    turn: dict = {"chunks": []}

    async def sse_generator():
        try:
            async for event in pipeline.answer_stream(
                payload.knowledge_base_id,
                payload.message,
                user_id=user_id,
                history=history,
                top_k=payload.top_k,
                min_score=payload.min_score,
                temperature=payload.temperature,
                max_tokens=payload.max_tokens,
                debug_include_system_prompt=payload.include_raw,
            ):
                if event.get("type") == "retrieval_done":
                    turn["chunks"] = event.get("chunks") or []
                elif event.get("type") == "done" and conversation is not None and user_id is not None:
                    # 流正常走完 (done 只会出现一次): 把这一轮存进会话。客户端中途断开时不会有 done,
                    # 残缺的回答也就不会成为下一轮的记忆
                    await _record_turn(
                        db,
                        conversation,
                        user_id,
                        payload,
                        answer=event.get("answer") or "",
                        success=bool(event.get("success")),
                        model=event.get("model") or "",
                        provider=pipeline.llm.provider_name,
                        chunks=turn["chunks"],
                    )
                yield "data: %s\n\n" % json.dumps(event, ensure_ascii=False)
        except Exception as exc:  # 流已经开始了, 只能用事件把异常带给客户端
            logger.exception("chat stream failed: %s", exc)
            yield "data: %s\n\n" % json.dumps({"type": "error", "message": "服务内部错误", "success": False})
            yield "data: %s\n\n" % json.dumps({"type": "done", "answer": "", "success": False})

    return StreamingResponse(sse_generator(), media_type="text/event-stream")


__all__ = ["router"]
