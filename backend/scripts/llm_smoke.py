"""LLM 连通性冒烟: 用真实模型回答几个固定问题, 看回答内容和耗时

日常开发和 CI 用的是 mock provider (不调外部 API)。这个脚本用来确认「真实 LLM 确实配好了」——
只调用 LLM 服务本身, 不检索、不碰数据库和 Redis。

用法 (在 backend/ 下):
    python scripts/llm_smoke.py                                   # 用 .env / 环境变量里的配置
    python scripts/llm_smoke.py --provider deepseek --api-key sk-xxx --model deepseek-chat
    python scripts/llm_smoke.py --provider openai --api-key sk-xxx --model gpt-4o-mini
    python scripts/llm_smoke.py --provider custom --api-url http://localhost:11434/v1 --api-key ollama --model qwen2.5

命令行参数只对本次运行生效, 不会写回任何配置文件。退出码: 0 全部成功, 1 有调用失败。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from pathlib import Path
from typing import Any, List


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

QUESTIONS = [
    "用一句话解释什么是检索增强生成（RAG）。",
    "把下面的句子翻译成英文：知识库里的文档会先被切成片段，再建立索引。",
    "9.11 和 9.9 哪个大？只回答那个较大的数。",
]

# 各 provider 的默认接口地址 (和 app/core/config.py 的默认值一致)
_DEFAULT_URLS = {
    "deepseek": "https://api.deepseek.com/v1",
    "openai": "https://api.openai.com/v1",
}


def _build_llm(args: argparse.Namespace) -> Any:
    """按命令行参数构造 provider; 没给 --provider 就用项目配置里的那个"""
    from app.processors.llm.llm_service import HTTPLLMProvider, LLMService

    if not args.provider:
        return LLMService()

    provider = args.provider.strip().lower()
    if provider == "mock":
        return LLMService()
    api_url = args.api_url or _DEFAULT_URLS.get(provider)
    if not api_url:
        raise SystemExit("provider %s 需要用 --api-url 指定 OpenAI 兼容接口地址" % provider)
    if not args.api_key:
        raise SystemExit("provider %s 需要用 --api-key 给出 API key" % provider)
    if not args.model:
        raise SystemExit("provider %s 需要用 --model 指定模型名" % provider)
    return HTTPLLMProvider(api_url=api_url, api_key=args.api_key, model=args.model, provider_name=provider)


async def _run(llm: Any) -> int:
    from app.processors.llm.llm_service import ChatMessage

    if llm.provider_name == "mock":
        print(
            "当前是 mock 模式 (LLM_PROVIDER=%s 且没有可用的 API key): 回答由本地规则生成, 不会访问任何模型。" % "mock"
        )
        print("要测真实模型: python scripts/llm_smoke.py --provider deepseek --api-key ... --model ...\n")

    failures = 0
    for question in QUESTIONS:
        started = time.perf_counter()
        result = await llm.achat([ChatMessage(role="user", content=question)], temperature=0.0, max_tokens=256)
        elapsed = (time.perf_counter() - started) * 1000
        if not result.success:
            failures += 1
            print("FAIL  [%6.0f ms] %s\n      错误: %s" % (elapsed, question, result.error))
            continue
        answer = (result.content or "").strip().replace("\n", " ")
        print("OK    [%6.0f ms] %s  (model=%s)\n      %s" % (elapsed, question, result.model, answer[:160]))

    # 流式: 看首 token 延迟和增量个数
    started = time.perf_counter()
    first_token_ms = None
    pieces: List[str] = []
    async for token in llm.achat_stream([ChatMessage(role="user", content=QUESTIONS[0])], max_tokens=128):
        if not token.success:
            failures += 1
            print("FAIL  [stream] 错误: %s" % token.error)
            break
        if token.content:
            if first_token_ms is None:
                first_token_ms = (time.perf_counter() - started) * 1000
            pieces.append(token.content)
    else:
        print(
            "OK    [stream] 首 token %.0f ms, 共 %d 个增量, 总长 %d 字"
            % (first_token_ms or 0, len(pieces), len("".join(pieces)))
        )

    return 1 if failures else 0


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM 连通性冒烟 (只调模型, 不检索不写库)")
    parser.add_argument(
        "--provider", choices=["mock", "deepseek", "openai", "custom"], help="不给就用项目配置里的 provider"
    )
    parser.add_argument("--api-url", help="OpenAI 兼容接口地址 (custom 必填)")
    parser.add_argument("--api-key", help="API key (只用于本次运行)")
    parser.add_argument("--model", help="模型名")
    args = parser.parse_args(argv)

    llm = _build_llm(args)
    print("provider: %s\n" % llm.provider_name)
    return asyncio.run(_run(llm))


if __name__ == "__main__":
    sys.exit(main())
