"""LLM 大语言模型服务

提供统一接口：
  - MockLLMProvider    ：本地回退，用于无 API Key 环境
  - HTTPLLMProvider    ：OpenAI 兼容接口 (DeepSeek / OpenAI / 自建服务)

所有 provider 统一实现：
  - chat(messages, **kwargs) / achat(...) -> ChatResult          同步 / 异步
  - chat_stream(...) / achat_stream(...) -> 迭代 ChatResult       流式输出
  - count_tokens(text) -> int   （粗略估算）

并发:
  - HTTP 调用用 httpx, 同步和异步各一套入口。接口处理里用 achat / achat_stream,
    不会在等待模型响应时阻塞事件循环。
  - 调用之间不加锁: 以前的实现在整个调用 (包括流式输出的全过程) 期间持有一把锁,
    同一时刻只能有一个请求在等模型, 其它请求全部排队。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time

from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional

import httpx

from app.core.config import settings
from app.core.lexical import lexical_coverage
from app.core.logging import logger


# ============ 数据结构 ============


@dataclass
class ChatMessage:
    """一条消息 —— role: system / user / assistant"""

    role: str
    content: str

    def to_dict(self) -> Dict[str, Any]:
        return {"role": self.role, "content": self.content}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> ChatMessage:
        return cls(role=d["role"], content=d["content"])


@dataclass
class ChatResult:
    """LLM 调用结果

    content : LLM 回答字符串 (流式调用时是增量片段)
    model   : 实际使用的模型名
    usage   : {prompt_tokens, completion_tokens, total_tokens}，可能 None
    success : True/False
    error   : 失败时的错误信息
    latency_ms : 调用耗时 (ms)
    """

    content: str
    model: str
    provider: str
    success: bool = True
    error: Optional[str] = None
    usage: Optional[Dict[str, int]] = None
    latency_ms: float = 0.0


# ============ Base Provider ============


class BaseLLMProvider:
    """LLM Provider 基类 —— 所有 provider 都必须实现 chat()。"""

    provider_name: str = "base"

    def count_tokens(self, text: str) -> int:
        """非常粗略的 token 估算：≈ 1 token = 4 chars / 1 词"""
        if not text:
            return 0
        return max(1, len(text) // 4 + len(text.split()) // 2)

    def _total_tokens(self, messages: List[ChatMessage]) -> int:
        return sum(self.count_tokens(m.content) + len(m.role) + 2 for m in messages)

    # ---------- 同步 ----------
    def chat(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> ChatResult:
        raise NotImplementedError("subclass must implement chat()")

    def chat_stream(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> Iterator[ChatResult]:
        """流式 chat —— 默认调用非流式 chat() 并一次性产出结果。子类可以重写以获得真正的流式输出。"""
        yield self.chat(messages, temperature=temperature, max_tokens=max_tokens, top_p=top_p, stop=stop, **kwargs)

    # ---------- 异步 ----------
    async def achat(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> ChatResult:
        """异步 chat —— 默认把同步 chat() 放到线程里跑; 有原生异步实现的子类重写。"""
        return await asyncio.to_thread(
            self.chat, messages, temperature=temperature, max_tokens=max_tokens, top_p=top_p, stop=stop, **kwargs
        )

    async def achat_stream(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> AsyncIterator[ChatResult]:
        """异步流式 chat —— 默认把同步 chat_stream() 的每一项经由队列送过来; 子类可以重写。"""
        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        SENTINEL = object()

        def produce() -> None:
            try:
                for item in self.chat_stream(
                    messages, temperature=temperature, max_tokens=max_tokens, top_p=top_p, stop=stop, **kwargs
                ):
                    loop.call_soon_threadsafe(queue.put_nowait, item)
            except Exception as exc:  # 把线程里的异常带回事件循环
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, SENTINEL)

        threading.Thread(target=produce, daemon=True).start()
        while True:
            item = await queue.get()
            if item is SENTINEL:
                return
            if isinstance(item, Exception):
                raise item
            yield item


# ============ Mock Provider (无 API Key 环境) ============

# RAGPipeline.build_context 的片段格式: [#N] (来源: …, 相似度: …) 换行, 然后一对带同一个随机标记的定界符
_DELIMITED_CHUNK_RE = re.compile(
    r"\[#(\d+)\]"  # [#1] 编号
    r"(?:\s*\(([^)]*)\))?"  # (来源: xxx, 相似度: xxx)
    r"\s*\n<<<片段 \d+ ([0-9a-f]+)\n"  # <<<片段 1 a1b2c3d4
    r"(.*?)"  # 内容
    r"\n片段结束 \d+ \3>>>",  # 片段结束 1 a1b2c3d4>>>  (标记要和开头的一致)
    re.DOTALL,
)


class MockLLMProvider(BaseLLMProvider):
    """Mock LLM —— 不联网，基于规则的简单回复，用于开发测试

    策略：
      1. 从 system prompt 中解析出结构化的 chunks（[#1], [#2]...）
      2. 基于 user query 的关键词，从 chunks 中筛选最相关的 1-2 条
      3. 生成一个"摘要式"的简短回答，带 [来源 #N] 引用标记
      4. 如果无 chunks 或 chunks 与 query 完全无关，明确拒绝回答（幻觉抑制）
    """

    provider_name = "mock"

    TEMPLATE_REJECT = (
        "很抱歉，在知识库中未能检索到足够的相关信息来回答您的问题。\n"
        "（提示：当前为 Mock 模式——本回答由本地规则引擎生成，不依赖外部 LLM API。"
        "配置 LLM API Key 后可获得更高质量的回答）"
    )

    def _parse_chunks(self, system_text: str) -> List[Dict[str, Any]]:
        """从 system prompt 中解析 chunks: [{idx, source, content}]

        支持两种格式：
          带定界符（RAGPipeline.build_context 现在的格式）：每个片段包在「<<<片段 N 标记 … 片段结束 N 标记>>>」里,
            同一个标记配成一对 —— 片段内容里出现类似的文字也不会把边界搞乱
          简化（测试里手写的）：[#1] 内容直接跟在标记后面
        """
        chunks = []

        # 尝试从"【知识库片段】"标记之后开始解析，避免受 system prompt 规则文本干扰
        fragment_markers = ["【知识库片段】", "---", "知识库片段"]
        start_idx = 0
        for marker in fragment_markers:
            idx = system_text.find(marker)
            if idx >= 0:
                start_idx = idx + len(marker)
                break
        search_text = system_text[start_idx:]

        def _source(meta: str) -> str:
            for part in meta.split(","):
                if "来源" in part:
                    return part.split(":", 1)[-1].strip()
            return ""

        for match in _DELIMITED_CHUNK_RE.finditer(search_text):
            content = match.group(4).strip()
            if content:
                chunks.append({"idx": int(match.group(1)), "source": _source(match.group(2) or ""), "content": content})
        if chunks:
            return chunks

        # 通用匹配：[#数字] 后面跟可选元信息括号，然后是内容直到下一个 [#数字] 或结束
        pattern = re.compile(
            r"\[#(\d+)\]"  # [#1] 编号
            r"(?:\s*\(([^)]*)\))?"  # 可选：(来源: xxx, 相似度: xxx)
            r"\s*\n?"  # 可选换行
            r"(.*?)"  # 内容（非贪婪）
            r"(?=\[#\d+\]|\Z)",  # 下一个 [#N] 或结尾
            re.DOTALL,
        )
        for match in pattern.finditer(search_text):
            idx = int(match.group(1))
            meta = match.group(2) or ""
            content = match.group(3).strip()
            if content:
                chunks.append({"idx": idx, "source": _source(meta), "content": content})

        return chunks

    def _relevance_score(self, chunk_text: str, user_query: str) -> float:
        """片段和问题的关键词覆盖率 —— 和检索层用的是同一个口径 (英文按词, 中文按双字组合)

        以前是把问题里整段连续中文当成一个关键词做子串匹配, 中文问句几乎永远匹配不上, mock 对中文一律拒绝回答。
        """
        return lexical_coverage(user_query, chunk_text)

    def _reject(self, messages: List[ChatMessage], started: float) -> ChatResult:
        content = self.TEMPLATE_REJECT
        tokens = self._total_tokens(messages)
        return ChatResult(
            content=content,
            model="mock-llm",
            provider=self.provider_name,
            success=True,
            usage={
                "prompt_tokens": tokens,
                "completion_tokens": len(content) // 4,
                "total_tokens": tokens + len(content) // 4,
            },
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    def chat(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> ChatResult:
        started = time.perf_counter()

        user_query = ""
        system_text = ""
        for message in reversed(messages):
            if message.role == "user" and not user_query:
                user_query = message.content[:200]
            if message.role == "system" and not system_text:
                system_text = message.content

        # --- 幻觉抑制第 1 层：system prompt 本身就说无内容 ---
        if "未能检索到任何相关片段" in system_text or "知识库中无相关内容" in system_text:
            return self._reject(messages, started)

        chunks = self._parse_chunks(system_text)

        # --- 幻觉抑制第 2 层：没有 chunks → 拒绝 ---
        if not chunks:
            return self._reject(messages, started)

        # --- 选最相关的 1-2 条 chunks ---
        scored = [(self._relevance_score(chunk["content"], user_query), chunk) for chunk in chunks]
        scored.sort(key=lambda item: item[0], reverse=True)

        # --- 幻觉抑制第 3 层：片段和问题没有任何关键词重叠 → 拒绝 ---
        if scored[0][0] <= 0:
            return self._reject(messages, started)

        top_chunks = [item[1] for item in scored[:2] if item[0] > 0] or [scored[0][1]]

        answer_parts = []
        for chunk in top_chunks[:2]:
            summary = chunk["content"][:80].strip()
            if len(chunk["content"]) > 80:
                summary += "..."
            answer_parts.append("%s [来源 #%d]" % (summary, chunk["idx"]))

        answer_body = "\n".join(answer_parts)
        content = (
            "根据知识库中的信息：\n%s\n\n（Mock 模式回答——实际环境请配置 LLM API Key 以获得更自然的问答体验）"
        ) % answer_body

        tokens = self._total_tokens(messages)
        return ChatResult(
            content=content,
            model="mock-llm",
            provider=self.provider_name,
            success=True,
            usage={
                "prompt_tokens": tokens,
                "completion_tokens": len(content) // 4,
                "total_tokens": tokens + len(content) // 4,
            },
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    def chat_stream(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> Iterator[ChatResult]:
        """Mock 流式 chat —— 先调用 chat() 获得完整内容，再按"词"逐段输出。"""
        final = self.chat(messages, temperature=temperature, max_tokens=max_tokens, top_p=top_p, stop=stop, **kwargs)
        if not final.success or not final.content:
            yield final
            return
        for piece in _split_for_stream(final.content):
            yield ChatResult(content=piece, model=final.model, provider=final.provider, success=True)
        yield ChatResult(content="", model=final.model, provider=final.provider, success=True, usage=final.usage)

    async def achat_stream(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> AsyncIterator[ChatResult]:
        """Mock 流式 chat 的异步版本 (不占用线程; 片段之间让出事件循环)"""
        final = self.chat(messages, temperature=temperature, max_tokens=max_tokens, top_p=top_p, stop=stop, **kwargs)
        if not final.success or not final.content:
            yield final
            return
        for piece in _split_for_stream(final.content):
            await asyncio.sleep(0)
            yield ChatResult(content=piece, model=final.model, provider=final.provider, success=True)
        yield ChatResult(content="", model=final.model, provider=final.provider, success=True, usage=final.usage)


# 最后的 "|." 是兜底: 拆出来的片段拼回去必须和原文一字不差。以前括号、引号、# 这类符号不在匹配范围里,
# 流式回答会把它们丢掉 (例如 [来源 #1] 变成 "来源 1", 引用核对就对不上了)
_STREAM_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[^\x00-\x7F]|[\s\n.,!?;:，。！？；：、]|.")


def _split_for_stream(text: str) -> List[str]:
    """把完整回答拆成流式输出的小片段 (每个片段 2-3 个 token, 模拟逐段到达)"""
    tokens = _STREAM_TOKEN_RE.findall(text)
    group_size = max(1, min(3, len(tokens) // 20))
    return ["".join(tokens[i : i + group_size]) for i in range(0, len(tokens), group_size)]


# ============ HTTP Provider (DeepSeek / OpenAI / Custom) ============

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class HTTPLLMProvider(BaseLLMProvider):
    """OpenAI 兼容协议的通用 LLM Provider —— DeepSeek / OpenAI / Custom 共享"""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        model: str,
        provider_name: str = "http",
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
        retry_backoff: Optional[float] = None,
    ):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.provider_name = provider_name
        self.timeout = timeout if timeout is not None else settings.LLM_TIMEOUT
        self.max_retries = max(1, max_retries if max_retries is not None else settings.LLM_MAX_RETRIES)
        self.retry_backoff = retry_backoff if retry_backoff is not None else settings.LLM_RETRY_BACKOFF

    # ---------- 请求构造 ----------
    def _headers(self, stream: bool = False) -> Dict[str, str]:
        headers = {"Authorization": "Bearer %s" % self.api_key, "Content-Type": "application/json"}
        if stream:
            headers["Accept"] = "text/event-stream"
        return headers

    def _payload(
        self,
        messages: List[ChatMessage],
        stream: bool,
        temperature: Optional[float],
        max_tokens: Optional[int],
        top_p: Optional[float],
        stop: Optional[List[str]],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [message.to_dict() for message in messages],
            "temperature": temperature if temperature is not None else settings.LLM_TEMPERATURE,
            "max_tokens": max_tokens if max_tokens is not None else settings.LLM_MAX_TOKENS,
            "top_p": top_p if top_p is not None else settings.LLM_TOP_P,
            "stream": stream,
        }
        if stop:
            payload["stop"] = stop
        return payload

    def _retry_delay(self, attempt: int) -> float:
        return self.retry_backoff * attempt

    @staticmethod
    def _parse_content(data: Dict[str, Any]) -> str:
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            content = message.get("content")
            if content:
                return content
            # 部分模型把推理过程放在 reasoning_content, 正文为空时用它
            return message.get("reasoning_content") or ""
        return ""

    # ---------- 同步 ----------
    def chat(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> ChatResult:
        started = time.perf_counter()
        payload = self._payload(messages, False, temperature, max_tokens, top_p, stop)
        last_error: Optional[str] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.post("%s/chat/completions" % self.api_url, headers=self._headers(), json=payload)
                if response.status_code != 200:
                    last_error = "HTTP %d: %s" % (response.status_code, response.text[:500])
                    if response.status_code not in _RETRYABLE_STATUS:
                        break
                else:
                    data = response.json()
                    content = self._parse_content(data)
                    if not content:
                        last_error = "响应格式异常: %s" % json.dumps(data, ensure_ascii=False)[:300]
                        break
                    return ChatResult(
                        content=content,
                        model=data.get("model", self.model),
                        provider=self.provider_name,
                        success=True,
                        usage=data.get("usage"),
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
            except Exception as exc:
                last_error = "请求异常 (%s): %s" % (type(exc).__name__, str(exc)[:300])
            if attempt < self.max_retries:
                time.sleep(self._retry_delay(attempt))

        logger.warning("LLM call failed (%s/%s): %s", self.provider_name, self.model, last_error)
        return ChatResult(
            content="",
            model=self.model,
            provider=self.provider_name,
            success=False,
            error=last_error,
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    def chat_stream(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> Iterator[ChatResult]:
        started = time.perf_counter()
        payload = self._payload(messages, True, temperature, max_tokens, top_p, stop)
        final_model = self.model
        try:
            with (
                httpx.Client(timeout=self.timeout) as client,
                client.stream(
                    "POST", "%s/chat/completions" % self.api_url, headers=self._headers(stream=True), json=payload
                ) as response,
            ):
                if response.status_code != 200:
                    body = response.read()[:500]
                    yield ChatResult(
                        content="",
                        model=final_model,
                        provider=self.provider_name,
                        success=False,
                        error="HTTP %d: %s" % (response.status_code, body.decode("utf-8", "replace")),
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
                    return
                for line in response.iter_lines():
                    event = _parse_sse_line(line)
                    if event is _SSE_DONE:
                        break
                    if event is None:
                        continue
                    data, final_model = event
                    yield ChatResult(
                        content=data,
                        model=final_model,
                        provider=self.provider_name,
                        success=True,
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
        except Exception as exc:
            yield ChatResult(
                content="",
                model=final_model,
                provider=self.provider_name,
                success=False,
                error="请求异常 (%s): %s" % (type(exc).__name__, str(exc)[:300]),
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return
        yield ChatResult(
            content="",
            model=final_model,
            provider=self.provider_name,
            success=True,
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    # ---------- 异步 ----------
    async def achat(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> ChatResult:
        started = time.perf_counter()
        payload = self._payload(messages, False, temperature, max_tokens, top_p, stop)
        last_error: Optional[str] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(
                        "%s/chat/completions" % self.api_url, headers=self._headers(), json=payload
                    )
                if response.status_code != 200:
                    last_error = "HTTP %d: %s" % (response.status_code, response.text[:500])
                    if response.status_code not in _RETRYABLE_STATUS:
                        break
                else:
                    data = response.json()
                    content = self._parse_content(data)
                    if not content:
                        last_error = "响应格式异常: %s" % json.dumps(data, ensure_ascii=False)[:300]
                        break
                    return ChatResult(
                        content=content,
                        model=data.get("model", self.model),
                        provider=self.provider_name,
                        success=True,
                        usage=data.get("usage"),
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
            except Exception as exc:
                last_error = "请求异常 (%s): %s" % (type(exc).__name__, str(exc)[:300])
            if attempt < self.max_retries:
                await asyncio.sleep(self._retry_delay(attempt))

        logger.warning("LLM call failed (%s/%s): %s", self.provider_name, self.model, last_error)
        return ChatResult(
            content="",
            model=self.model,
            provider=self.provider_name,
            success=False,
            error=last_error,
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    async def achat_stream(
        self,
        messages: List[ChatMessage],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        stop: Optional[List[str]] = None,
        **kwargs,
    ) -> AsyncIterator[ChatResult]:
        started = time.perf_counter()
        payload = self._payload(messages, True, temperature, max_tokens, top_p, stop)
        final_model = self.model
        try:
            async with (
                httpx.AsyncClient(timeout=self.timeout) as client,
                client.stream(
                    "POST", "%s/chat/completions" % self.api_url, headers=self._headers(stream=True), json=payload
                ) as response,
            ):
                if response.status_code != 200:
                    body = (await response.aread())[:500]
                    yield ChatResult(
                        content="",
                        model=final_model,
                        provider=self.provider_name,
                        success=False,
                        error="HTTP %d: %s" % (response.status_code, body.decode("utf-8", "replace")),
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
                    return
                async for line in response.aiter_lines():
                    event = _parse_sse_line(line)
                    if event is _SSE_DONE:
                        break
                    if event is None:
                        continue
                    data, final_model = event
                    yield ChatResult(
                        content=data,
                        model=final_model,
                        provider=self.provider_name,
                        success=True,
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
        except Exception as exc:
            yield ChatResult(
                content="",
                model=final_model,
                provider=self.provider_name,
                success=False,
                error="请求异常 (%s): %s" % (type(exc).__name__, str(exc)[:300]),
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return
        yield ChatResult(
            content="",
            model=final_model,
            provider=self.provider_name,
            success=True,
            latency_ms=(time.perf_counter() - started) * 1000,
        )


_SSE_DONE = object()


def _parse_sse_line(line: str):
    """解析一行 SSE: 返回 (增量文本, 模型名); 不是数据行返回 None; [DONE] 返回 _SSE_DONE"""
    if not line or not line.startswith("data:"):
        return None
    data_str = line[5:].strip()
    if data_str == "[DONE]":
        return _SSE_DONE
    try:
        data = json.loads(data_str)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    choices = data.get("choices") or []
    delta_text = ""
    if choices and isinstance(choices[0], dict):
        delta = choices[0].get("delta") or {}
        delta_text = delta.get("content") or delta.get("reasoning_content") or ""
    return delta_text, (data.get("model") or "")


# ============ 统一入口 ============


class LLMService:
    """统一 LLM 服务入口 —— 根据配置自动选择 provider"""

    def __init__(self):
        self.provider = self._build_provider()

    def _build_provider(self) -> BaseLLMProvider:
        provider = (settings.LLM_PROVIDER or "mock").strip().lower()

        if provider == "deepseek" and settings.DEEPSEEK_API_KEY:
            return HTTPLLMProvider(
                api_url=settings.DEEPSEEK_API_URL,
                api_key=settings.DEEPSEEK_API_KEY,
                model=settings.DEEPSEEK_MODEL,
                provider_name="deepseek",
            )
        if provider == "openai" and settings.OPENAI_API_KEY:
            return HTTPLLMProvider(
                api_url=settings.OPENAI_API_URL,
                api_key=settings.OPENAI_API_KEY,
                model=settings.OPENAI_MODEL,
                provider_name="openai",
            )
        if provider == "custom" and settings.LLM_CUSTOM_API_URL:
            return HTTPLLMProvider(
                api_url=settings.LLM_CUSTOM_API_URL,
                api_key=settings.LLM_CUSTOM_API_KEY,
                model=settings.LLM_CUSTOM_MODEL,
                provider_name="custom",
            )

        # 没配 key / 地址: 回退 mock
        return MockLLMProvider()

    # ---------- 同步 ----------
    def chat(self, messages: List[ChatMessage], **kwargs) -> ChatResult:
        return self.provider.chat(messages, **kwargs)

    def chat_stream(self, messages: List[ChatMessage], **kwargs) -> Iterator[ChatResult]:
        return self.provider.chat_stream(messages, **kwargs)

    # ---------- 异步 ----------
    async def achat(self, messages: List[ChatMessage], **kwargs) -> ChatResult:
        return await self.provider.achat(messages, **kwargs)

    def achat_stream(self, messages: List[ChatMessage], **kwargs) -> AsyncIterator[ChatResult]:
        return self.provider.achat_stream(messages, **kwargs)

    @property
    def provider_name(self) -> str:
        """provider_name 在 LLMService、MockLLMProvider、HTTPLLMProvider 三处统一为属性访问，可以直接互换"""
        return self.provider.provider_name

    def count_tokens(self, text: str) -> int:
        return self.provider.count_tokens(text)


# ============ 全局唯一实例（单例懒加载） ============

_llm_service: Optional[LLMService] = None
_service_lock = threading.Lock()


def get_llm_service() -> LLMService:
    global _llm_service
    if _llm_service is None:
        with _service_lock:
            if _llm_service is None:
                _llm_service = LLMService()
    return _llm_service


def reset_llm_service() -> None:
    """丢弃单例 (配置变了之后重新创建; 测试之间也会调用)"""
    global _llm_service
    with _service_lock:
        _llm_service = None


__all__ = [
    "ChatMessage",
    "ChatResult",
    "BaseLLMProvider",
    "MockLLMProvider",
    "HTTPLLMProvider",
    "LLMService",
    "get_llm_service",
    "reset_llm_service",
]
