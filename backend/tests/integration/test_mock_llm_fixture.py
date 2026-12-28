"""test-platform / conftest 提供的测试替身本身要能用: 这里只放「fixture 坏了整个套件都会跟着错」的那种检查

回归: conftest 里的 mock_llm_provider 用 MockLLMProvider("mock-test") 构造, 而这个类不接受参数,
任何申请这个 fixture 的用例都会在 setup 阶段 TypeError。
"""

from __future__ import annotations

from app.processors.llm.llm_service import ChatMessage, LLMService


class TestMockLLMProviderFixture:
    async def test_new_llm_services_use_the_mock(self, mock_llm_provider):
        result = await LLMService().achat([ChatMessage(role="user", content="你好")])
        assert result.success is True, result.error
        assert result.provider == "mock"

    async def test_mock_refuses_to_answer_without_context(self, mock_llm_provider):
        """mock 也会按「上下文里没有相关内容就拒绝」的规则回答, 不会凭空编造"""
        from app.services.chat_service import SYSTEM_PROMPT_TEMPLATE

        result = await LLMService().achat(
            [
                ChatMessage(role="system", content=SYSTEM_PROMPT_TEMPLATE.format(context_text="（无相关内容）")),
                ChatMessage(role="user", content="公司报销流程是什么"),
            ]
        )
        assert result.success is True
        assert "抱歉" in result.content
