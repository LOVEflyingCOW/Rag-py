"""M7-6 · 多轮记忆在服务端: 请求带 conversation_id 时, 历史从会话里取、这一轮也存回去

以前多轮上下文完全靠客户端把 history 传回来: 换个客户端 / 刷新页面记忆就没了, 而且会话接口里从来没有消息。
现在 POST /chat/message 和 /chat/message/stream 带 conversation_id 时:
  - 最近几轮从服务端的会话里取 (请求里的 history 被忽略)
  - 提问和回答 (连同引用的片段) 存进会话, GET /conversation/{id} 按顺序拿得到
  - 会话必须是自己的; 绑定了知识库的会话只能在那个知识库里继续

LLM 是 mock provider, embedding 是字面哈希向量, 都不依赖网络。
"""

from __future__ import annotations

import json

import pytest

from sqlalchemy import func, select

from app.models.entities.conversation import ChatMessageRecord as Message
from app.models.entities.conversation import Conversation
from app.models.entities.knowledge_base import KnowledgeBase
from app.services.chat_service import RAGPipeline
from app.services.conversation_service import ConversationService


DOCUMENT = (
    "Refund policy: customers may return any item within thirty days of purchase. "
    "The refund is issued to the original payment method."
)
QUESTION_1 = "What is the refund policy?"
QUESTION_2 = "Which payment method gets the refund?"


async def _ingest(db_session, kb_id: int) -> None:
    from app.services.document_service import DocumentService

    document = await DocumentService(db_session).ingest_text(kb_id, "refund.txt", DOCUMENT)
    assert document is not None and document.status == "processed", document.error_message


async def _chat(api_client, user, kb_id: int, message: str, conversation_id=None, **extra):
    payload = {"knowledge_base_id": kb_id, "message": message, **extra}
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    response = await api_client.post("/api/v1/chat/message", json=payload, headers=user.auth_headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _create_conversation(api_client, user, kb_id=None) -> int:
    response = await api_client.post(
        "/api/v1/conversation", json={"title": "t", "knowledge_base_id": kb_id}, headers=user.auth_headers
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


async def _messages(api_client, user, conversation_id: int) -> list:
    response = await api_client.get("/api/v1/conversation/%d" % conversation_id, headers=user.auth_headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _sse_events(response) -> list:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def history_seen(monkeypatch):
    """记下每一轮 LLM 实际收到的历史"""
    original = RAGPipeline.build_messages
    seen = []

    def spy(self, query, context_text, *, history=None):
        seen.append([(message.role, message.content) for message in history or []])
        return original(self, query, context_text, history=history)

    monkeypatch.setattr(RAGPipeline, "build_messages", spy)
    return seen


@pytest.fixture
async def kb_with_document(db_session, test_kb):
    await _ingest(db_session, test_kb.id)
    return test_kb


class TestServerSideMemory:
    async def test_turns_are_stored_in_order_and_fed_back_as_history(
        self, api_client, test_user, kb_with_document, history_seen
    ):
        conversation_id = await _create_conversation(api_client, test_user, kb_with_document.id)

        first = await _chat(api_client, test_user, kb_with_document.id, QUESTION_1, conversation_id)
        second = await _chat(api_client, test_user, kb_with_document.id, QUESTION_2, conversation_id)

        assert first["conversation_id"] == conversation_id == second["conversation_id"]
        # 第一轮没有历史; 第二轮 LLM 收到的正是第一轮的问答 —— 客户端什么都没传
        assert history_seen[0] == []
        assert history_seen[1] == [("user", QUESTION_1), ("assistant", first["answer"])]

        messages = await _messages(api_client, test_user, conversation_id)
        assert [(message["role"], message["content"]) for message in messages] == [
            ("user", QUESTION_1),
            ("assistant", first["answer"]),
            ("user", QUESTION_2),
            ("assistant", second["answer"]),
        ]
        assert [message["id"] for message in messages] == sorted(message["id"] for message in messages)
        # 回答引用了哪些片段也存下来了 (事后能核对依据)
        cited = messages[1]["metadata"]["retrieved_chunks"]
        assert [chunk["chunk_id"] for chunk in cited] == [chunk["chunk_id"] for chunk in first["retrieved_chunks"]]
        assert messages[1]["metadata"]["provider"] == "mock"

    async def test_client_history_is_ignored_once_a_conversation_is_given(
        self, api_client, test_user, kb_with_document, history_seen
    ):
        conversation_id = await _create_conversation(api_client, test_user, kb_with_document.id)

        await _chat(
            api_client,
            test_user,
            kb_with_document.id,
            QUESTION_1,
            conversation_id,
            history=[{"role": "user", "content": "客户端伪造的上一轮"}],
        )

        assert history_seen == [[]], "历史以服务端为准"

    async def test_without_a_conversation_nothing_is_stored_and_client_history_still_works(
        self, api_client, test_user, db_session, kb_with_document, history_seen
    ):
        data = await _chat(
            api_client,
            test_user,
            kb_with_document.id,
            QUESTION_2,
            history=[{"role": "user", "content": "上一轮的问题"}, {"role": "assistant", "content": "上一轮的回答"}],
        )

        assert data["conversation_id"] is None
        assert history_seen[0] == [("user", "上一轮的问题"), ("assistant", "上一轮的回答")]
        stored = (
            await db_session.execute(
                select(func.count()).select_from(Message).join(Conversation).where(Conversation.user_id == test_user.id)
            )
        ).scalar()
        assert stored == 0, "不带 conversation_id 的问答不落库"

    async def test_a_refused_turn_is_stored_too(self, api_client, test_user, kb_with_document):
        conversation_id = await _create_conversation(api_client, test_user, kb_with_document.id)

        data = await _chat(
            api_client, test_user, kb_with_document.id, "How do I bake a chocolate cake?", conversation_id
        )

        assert data["refused"] is True
        assert [message["role"] for message in await _messages(api_client, test_user, conversation_id)] == [
            "user",
            "assistant",
        ]

    async def test_the_stream_endpoint_stores_the_turn(self, api_client, test_user, kb_with_document):
        conversation_id = await _create_conversation(api_client, test_user, kb_with_document.id)

        response = await api_client.post(
            "/api/v1/chat/message/stream",
            json={"knowledge_base_id": kb_with_document.id, "message": QUESTION_1, "conversation_id": conversation_id},
            headers=test_user.auth_headers,
        )
        assert response.status_code == 200, response.text
        events = _sse_events(response)
        done = [event for event in events if event["type"] == "done"]
        assert len(done) == 1 and events[-1] is done[0]

        messages = await _messages(api_client, test_user, conversation_id)
        assert [(message["role"], message["content"]) for message in messages] == [
            ("user", QUESTION_1),
            ("assistant", done[0]["answer"]),
        ]


class TestConversationAccess:
    async def test_someone_elses_conversation_id_is_404_and_stays_private(
        self, api_client, test_user, viewer_user, db_session, kb_with_document
    ):
        conversation_id = await _create_conversation(api_client, test_user, kb_with_document.id)
        await _chat(api_client, test_user, kb_with_document.id, QUESTION_1, conversation_id)
        # 知识库设成公开, 另一个用户能在这个库里提问 —— 但拿到别人的会话 id 也读不到里面的对话
        kb_with_document.is_public = True
        await db_session.commit()

        response = await api_client.post(
            "/api/v1/chat/message",
            json={"knowledge_base_id": kb_with_document.id, "message": QUESTION_2, "conversation_id": conversation_id},
            headers=viewer_user.auth_headers,
        )

        assert (response.status_code, response.json()) == (404, {"detail": "会话不存在或无权访问"})
        assert len(await _messages(api_client, test_user, conversation_id)) == 2, "别人的提问没有混进来"

    async def test_unknown_conversation_is_404(self, api_client, test_user, kb_with_document):
        response = await api_client.post(
            "/api/v1/chat/message",
            json={"knowledge_base_id": kb_with_document.id, "message": QUESTION_1, "conversation_id": 999999999},
            headers=test_user.auth_headers,
        )

        assert response.status_code == 404

    async def test_anonymous_cannot_use_a_conversation(self, api_client, db_session, test_kb):
        test_kb.is_public = True
        await db_session.commit()

        response = await api_client.post(
            "/api/v1/chat/message",
            json={"knowledge_base_id": test_kb.id, "message": "hi", "conversation_id": 1},
        )

        assert (response.status_code, response.json()) == (401, {"detail": "带 conversation_id 的对话需要登录"})

    async def test_conversation_bound_to_another_kb_is_400(self, api_client, test_user, db_session, kb_with_document):
        other = KnowledgeBase(name="other", user_id=test_user.id)
        db_session.add(other)
        await db_session.commit()
        conversation_id = await _create_conversation(api_client, test_user, other.id)

        response = await api_client.post(
            "/api/v1/chat/message",
            json={"knowledge_base_id": kb_with_document.id, "message": QUESTION_1, "conversation_id": conversation_id},
            headers=test_user.auth_headers,
        )

        assert response.status_code == 400
        assert "知识库 %d" % other.id in response.json()["detail"]

    async def test_unbound_conversation_can_be_used_in_any_kb(self, api_client, test_user, kb_with_document):
        conversation_id = await _create_conversation(api_client, test_user)

        data = await _chat(api_client, test_user, kb_with_document.id, QUESTION_1, conversation_id)

        assert data["conversation_id"] == conversation_id


class TestGetMessagesIsCompleteAndOrdered:
    async def test_latest_n_in_chronological_order(self, db_session, test_user):
        """会话接口拿最近 limit 条时, 要的是最新的那几条、按时间正序 (以前取到的是最早的几条)"""
        service = ConversationService(db_session)
        conversation = await service.create_conversation(user_id=test_user.id, title="t")
        for index in range(30):
            await service.append_user_message(conversation.id, "问题 %d" % index, test_user.id)
            await service.append_assistant_message(conversation.id, "回答 %d" % index, test_user.id)

        latest = await service.get_messages(conversation.id, test_user.id, limit=6)

        assert [message["content"] for message in latest] == [
            "问题 27",
            "回答 27",
            "问题 28",
            "回答 28",
            "问题 29",
            "回答 29",
        ]
        everything = await service.get_messages(conversation.id, test_user.id, limit=500)
        assert [message["role"] for message in everything] == ["user", "assistant"] * 30
