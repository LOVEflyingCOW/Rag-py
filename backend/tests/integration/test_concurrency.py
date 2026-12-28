"""事件循环不被慢请求占住: 一次慢的 LLM 调用进行时, 其它请求照常被处理

背景: 旧实现在整个 LLM 调用期间 (包括流式输出的全过程) 持有一把全局锁, 同一时刻只能有一个请求在等模型,
其它请求全部排队。这里锁住两件事:
  1. 多个请求同时在等模型时, 总耗时约等于一次调用的耗时 (没有被串行化)
  2. 有请求在等模型时, 健康探针立刻返回
"""

from __future__ import annotations

import asyncio
import time

import pytest

from app.processors.llm.llm_service import ChatResult, LLMService
from app.services.document_service import DocumentService


LLM_DELAY = 2.0
DOCUMENT = "Refund policy: customers may return any item within thirty days of purchase."


@pytest.fixture
def slow_llm(monkeypatch) -> list[float]:
    """把 LLM 换成每次要等 LLM_DELAY 秒的假模型, 记录每次调用开始的时刻"""
    starts: list[float] = []

    async def _slow_achat(self, messages, **kwargs):
        starts.append(time.perf_counter())
        await asyncio.sleep(LLM_DELAY)
        return ChatResult(content="三十天内可以退货 [来源 #1]", model="slow", provider="slow")

    monkeypatch.setattr(LLMService, "achat", _slow_achat)
    return starts


async def _chat(api_client, test_user, kb_id: int):
    return await api_client.post(
        "/api/v1/chat/message",
        json={"knowledge_base_id": kb_id, "message": "What is the refund policy?"},
        headers=test_user.auth_headers,
    )


class TestEventLoopStaysResponsive:
    async def test_concurrent_chats_are_not_serialized(self, api_client, db_session, test_kb, test_user, slow_llm):
        await DocumentService(db_session).ingest_text(test_kb.id, "refund.txt", DOCUMENT)

        started = time.perf_counter()
        responses = await asyncio.gather(*[_chat(api_client, test_user, test_kb.id) for _ in range(3)])
        elapsed = time.perf_counter() - started

        assert [r.status_code for r in responses] == [200, 200, 200], [r.text[:200] for r in responses]
        assert all("三十天" in r.json()["data"]["answer"] for r in responses)
        # 三次调用是并行的: 最后一次开始早于第一次结束, 总耗时远小于三次相加
        assert len(slow_llm) == 3
        assert max(slow_llm) - min(slow_llm) < LLM_DELAY * 0.9, slow_llm
        assert elapsed < LLM_DELAY * 2, elapsed

    async def test_health_probe_answers_while_a_chat_waits_for_the_model(
        self, api_client, db_session, test_kb, test_user, slow_llm
    ):
        await DocumentService(db_session).ingest_text(test_kb.id, "refund.txt", DOCUMENT)

        chat = asyncio.create_task(_chat(api_client, test_user, test_kb.id))
        await asyncio.sleep(0.5)  # 此时 chat 正在等模型
        assert len(slow_llm) == 1

        probe_started = time.perf_counter()
        probes = await asyncio.gather(*[api_client.get("/health/liveness") for _ in range(10)])
        probe_elapsed = time.perf_counter() - probe_started

        assert [p.status_code for p in probes] == [200] * 10
        # 探针在模型还没返回的时候就全部拿到了响应 —— 它们没有被排在那个慢请求后面
        assert not chat.done()
        assert probe_elapsed < LLM_DELAY, probe_elapsed
        assert (await chat).status_code == 200
