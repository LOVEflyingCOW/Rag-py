"""Agent API — ReAct 风格的多步推理问答

每一轮推理都是一次 LLM 调用, 所以这个接口:
  - 必须登录, 且需要有 chat:use 权限 (以前可以匿名调用)
  - max_turns 有上限 (AGENT_MAX_TURNS), 不能由调用方无限放大
  - 只能检索调用者有权访问的知识库
"""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_db_dep, require_permission
from app.models.entities.knowledge_base import KnowledgeBase
from app.services.access import kb_readable
from app.services.agent_service import AGENT_MAX_TURNS, AgentService


router = APIRouter(prefix="/agent", tags=["Agent"])


# ---------- 请求/响应模型 ----------


class AgentHistoryItem(BaseModel):
    role: str = Field(..., description="user 或 assistant")
    content: str = Field(..., min_length=1, max_length=8000)


class AgentQueryRequest(BaseModel):
    """Agent 查询请求"""

    query: str = Field(..., min_length=1, max_length=4000)
    knowledge_base_id: Optional[int] = Field(None, ge=1)
    max_turns: int = Field(default=3, ge=1, le=AGENT_MAX_TURNS, description=f"最大工具调用次数 (1~{AGENT_MAX_TURNS})")
    include_raw_steps: bool = False
    history: Optional[List[AgentHistoryItem]] = Field(default=None, max_items=20)


class AgentStepItem(BaseModel):
    """单步推理"""

    thought: str = ""
    action: str = ""
    action_input: str = ""
    observation: str = ""
    latency_ms: float = 0.0


class AgentResponse(BaseModel):
    """Agent 响应"""

    success: bool
    answer: str
    steps: List[AgentStepItem] = []
    latency_ms: float = 0.0
    error: Optional[str] = None


# ---------- 工具列表 (给调用方看的说明) ----------


AGENT_TOOLS = [
    {"name": "search_kb", "description": '在知识库中做语义检索。参数: {"query": str, "top_k": int}'},
    {"name": "get_doc", "description": '按 document_id 读取整篇文档。参数: {"document_id": int}'},
]


@router.get("/tools")
async def list_tools(user: CurrentUser = Depends(require_permission("chat", "use"))):
    """当前 Agent 可用的工具"""
    return {"tools": AGENT_TOOLS, "max_turns": AGENT_MAX_TURNS}


# ---------- 根路径 ----------


@router.get("/")
async def agent_root(user: CurrentUser = Depends(require_permission("chat", "use"))):
    return {
        "service": "agent",
        "max_turns": AGENT_MAX_TURNS,
        "endpoints": {
            "POST /agent/run": "执行一次 ReAct 推理",
            "GET  /agent/tools": "工具列表",
        },
    }


# ---------- 主接口：Agent 推理 ----------


@router.post("/run", response_model=AgentResponse)
async def agent_run(
    payload: AgentQueryRequest,
    db: AsyncSession = Depends(get_db_dep),
    user: CurrentUser = Depends(require_permission("chat", "use")),
):
    """执行 Agent 推理循环 —— 通过 ReAct 风格查询知识库并回答用户问题

    - query: 用户问题（中文 / 英文均可）
    - knowledge_base_id: 目标知识库 ID (必须, 且调用者必须有权访问)
    - max_turns: 最大工具调用次数（默认 3，上限见 AGENT_MAX_TURNS）
    - history: 可选对话历史，格式: [{"role": "user"|"assistant", "content": "..."}]
    """
    if not payload.knowledge_base_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="knowledge_base_id 不能为空")

    kb = await kb_readable(db, payload.knowledge_base_id, user.user_id)
    if kb is None:
        exists = (
            await db.execute(select(KnowledgeBase.id).where(KnowledgeBase.id == payload.knowledge_base_id))
        ).first()
        detail = "知识库不存在" if exists is None else "无权访问该知识库"
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND if exists is None else status.HTTP_403_FORBIDDEN, detail=detail
        )

    history = [item.dict() for item in (payload.history or [])]
    agent = AgentService(db)
    result = await agent.run(
        query=payload.query,
        kb_id=payload.knowledge_base_id,
        user_id=user.user_id,
        max_turns=payload.max_turns,
        history=history,
        include_raw_steps=payload.include_raw_steps,
    )

    return AgentResponse(
        success=result.success,
        answer=result.answer,
        steps=[
            AgentStepItem(
                thought=step.thought,
                action=step.action,
                action_input=step.action_input,
                observation=step.observation[:500],
                latency_ms=round(step.latency_ms, 1),
            )
            for step in result.steps
        ],
        latency_ms=round(result.latency_ms, 1),
        error=result.error,
    )


__all__ = ["router"]
