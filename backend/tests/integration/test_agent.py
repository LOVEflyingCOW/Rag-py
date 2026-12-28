"""B2 · 集成测试 — Agent ReAct 循环

直接构造 AgentService(db_session)，注入一个按脚本回答的假 LLM，验证：
  1) _parse_agent_output 的解析 (英文 / 中文冒号 / 直接回答)
  2) run(): 空 query 拒绝; 轮数有上下限; LLM 失败时如实返回失败
  3) LLM 选了不存在的工具 → 把「不存在的工具 + 可用工具列表」作为 Observation 反馈回去
  4) 工具参数不是 JSON 对象时的容错
  5) search_kb 只能搜发起调用的那个知识库 (LLM 换一个 kb_id 不生效)
"""

from __future__ import annotations

import json

import pytest

from app.processors.llm.llm_service import ChatResult
from app.services.agent_service import AGENT_MAX_TURNS, AgentService


UNKNOWN_TOOL = 'Thought: 试试看\nAction: this_tool_does_not_exist\nAction Input: {"a": 1}\n'
FINAL_ANSWER = "Action: Final Answer\nAction Input: 退款期限是三十天。"
AVAILABLE_TOOLS = "错误：不存在工具「this_tool_does_not_exist」。可用工具：search_kb, get_doc"


class _ScriptedLLM:
    """按顺序返回预设内容的假 LLM; 记录每一轮收到的 messages"""

    provider_name = "scripted"

    def __init__(self, *turns: str, fail_with: str | None = None):
        self.turns = list(turns)
        self.fail_with = fail_with
        self.calls: list[list[str]] = []

    async def achat(self, messages, **kwargs):
        self.calls.append([message.content for message in messages])
        if self.fail_with is not None:
            return ChatResult(content="", model="scripted", provider="scripted", success=False, error=self.fail_with)
        content = self.turns.pop(0) if self.turns else FINAL_ANSWER
        return ChatResult(content=content, model="scripted", provider="scripted")


class TestAgentParser:
    """AgentService._parse_agent_output 解析器 (纯函数)"""

    def test_full_react_format(self):
        text = 'Thought: 我需要查知识库\nAction: search_kb\nAction Input: {"kb_id": 1, "query": "什么是 pgvector"}\n'
        thought, action, action_input = AgentService._parse_agent_output(text)
        assert thought == "我需要查知识库"
        assert action == "search_kb"
        assert json.loads(action_input) == {"kb_id": 1, "query": "什么是 pgvector"}

    def test_chinese_colons(self):
        thought, action, action_input = AgentService._parse_agent_output(
            "Thought：我要计算\nAction：计算器\nAction Input：1+2"
        )
        assert (thought, action, action_input) == ("我要计算", "计算器", "1+2")

    def test_plain_text_is_treated_as_the_final_answer(self):
        thought, action, action_input = AgentService._parse_agent_output("直接给出答案: 42")
        assert action == "Final Answer"
        assert action_input == "直接给出答案: 42"

    def test_final_answer_with_bracket_suffix(self):
        _, action, action_input = AgentService._parse_agent_output("Action: Final Answer [summary]\nAction Input: 结论")
        assert action == "Final Answer"
        assert action_input == "结论"


class TestAgentRun:
    async def test_empty_query_refused_without_calling_the_llm(self):
        llm = _ScriptedLLM()
        res = await AgentService(db=None, llm=llm).run("   ", kb_id=1, user_id=1, max_turns=3)
        assert res.success is False
        assert res.error == "查询不能为空"
        assert llm.calls == []

    async def test_unknown_tool_is_reported_back_to_the_llm(self, db_session, test_user, test_kb):
        llm = _ScriptedLLM(UNKNOWN_TOOL, FINAL_ANSWER)
        res = await AgentService(db=db_session, llm=llm).run(
            "测试未知工具", kb_id=test_kb.id, user_id=test_user.id, max_turns=3, include_raw_steps=True
        )

        assert res.success is True and res.answer == "退款期限是三十天。"
        assert [(s.action, s.observation) for s in res.steps] == [
            ("this_tool_does_not_exist", AVAILABLE_TOOLS),
            ("Final Answer", ""),
        ]
        # 下一轮发给 LLM 的 messages 里带着这条 Observation
        assert len(llm.calls) == 2
        assert any("Observation: " + AVAILABLE_TOOLS in content for content in llm.calls[1])

    @pytest.mark.parametrize("requested", [0, -5, 1])
    async def test_turn_count_has_a_floor_of_one(self, db_session, test_user, test_kb, requested):
        llm = _ScriptedLLM(UNKNOWN_TOOL, FINAL_ANSWER)
        res = await AgentService(db=db_session, llm=llm).run(
            "问题", kb_id=test_kb.id, user_id=test_user.id, max_turns=requested
        )
        # 至少推理一轮; 第二次调用是循环结束后的总结
        assert len(res.steps) == 1
        assert len(llm.calls) == 2

    async def test_turn_count_is_capped_at_agent_max_turns(self, db_session, test_user, test_kb):
        # LLM 一直选不存在的工具: 最多 AGENT_MAX_TURNS 轮 + 1 次总结, 不会无限循环
        llm = _ScriptedLLM(*([UNKNOWN_TOOL] * (AGENT_MAX_TURNS + 1)))
        res = await AgentService(db=db_session, llm=llm).run(
            "问题", kb_id=test_kb.id, user_id=test_user.id, max_turns=10_000
        )
        assert len(res.steps) == AGENT_MAX_TURNS
        assert len(llm.calls) == AGENT_MAX_TURNS + 1
        assert all(step.observation == AVAILABLE_TOOLS for step in res.steps)

    async def test_llm_failure_is_reported_not_swallowed(self, db_session, test_user, test_kb):
        llm = _ScriptedLLM(fail_with="provider down")
        res = await AgentService(db=db_session, llm=llm).run("问题", kb_id=test_kb.id, user_id=test_user.id)
        assert res.success is False
        assert res.error == "LLM 调用失败: provider down"
        assert res.answer == ""

    async def test_search_tool_only_searches_the_callers_knowledge_base(
        self, db_session, test_user, viewer_user, test_kb
    ):
        """LLM 在参数里写了别的 kb_id: 被忽略, 实际搜的还是接口传入的那个库"""
        from app.models.entities.knowledge_base import KnowledgeBase
        from app.services.document_service import DocumentService

        other_kb = KnowledgeBase(name="someone_elses_kb", user_id=viewer_user.id, is_public=False)
        db_session.add(other_kb)
        await db_session.commit()
        other_doc = await DocumentService(db_session).ingest_text(
            other_kb.id, "secret.txt", "Private note: the vault combination is 8675309, do not share it."
        )
        assert other_doc is not None and other_doc.status == "processed"
        await DocumentService(db_session).ingest_text(
            test_kb.id, "public_faq.txt", "Frequently asked questions: our office hours are nine to five on weekdays."
        )

        llm = _ScriptedLLM(
            "Thought: 去搜别人的库\nAction: search_kb\nAction Input: "
            '{"kb_id": %d, "query": "vault combination"}\n' % other_kb.id,
            FINAL_ANSWER,
        )
        res = await AgentService(db=db_session, llm=llm).run(
            "vault combination", kb_id=test_kb.id, user_id=test_user.id, max_turns=3
        )

        assert len(res.steps) == 2
        search_step = res.steps[0]
        assert search_step.action == "search_kb"
        # 8675309 只出现在别人库的那条内容里: 既不在 Observation 里, 也没有进到回给 LLM 的 messages
        assert "8675309" not in search_step.observation
        assert "知识库中未检索到相关内容" in search_step.observation
        assert not any("8675309" in content for content in llm.calls[1])

    async def test_non_object_tool_input_is_used_as_the_query(self, db_session, test_user, test_kb):
        """Action Input 不是 JSON 对象时按查询字符串处理, 不报错"""
        from app.services.document_service import DocumentService

        await DocumentService(db_session).ingest_text(
            test_kb.id, "faq.txt", "Frequently asked questions: our office hours are nine to five on weekdays."
        )
        llm = _ScriptedLLM(
            "Thought: 查办公时间\nAction: search_kb\nAction Input: office hours\n",
            "Action: Final Answer\nAction Input: 周一到周五九点到五点。",
        )
        res = await AgentService(db=db_session, llm=llm).run(
            "办公时间", kb_id=test_kb.id, user_id=test_user.id, max_turns=3
        )
        assert res.success is True and res.answer == "周一到周五九点到五点。"
        assert "faq.txt" in res.steps[0].observation and "检索到 1 条" in res.steps[0].observation
