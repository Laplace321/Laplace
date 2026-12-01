"""
Laplace — 百炼 OpenAI 兼容接口适配器

使用 OpenAI Chat Completions 同步 SDK + asyncio.to_thread 包装为异步。
"""

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Any

from openai import BadRequestError, OpenAI

from server.llm.base import (
    MAX_RETRIES,
    RETRY_BACKOFF,
    BaseLLMAdapter,
    LLMResponseFormatUnsupported,
    StreamMetadata,
)

DASHSCOPE_REQUEST_TIMEOUT_SECONDS = 20


class DashscopeAdapter(BaseLLMAdapter):
    """通过配置的兼容接口调用百炼，关闭思考并消费增量流。"""

    def __init__(self, name: str, base_url: str, api_key: str) -> None:
        super().__init__(name, base_url, api_key)
        self._client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=DASHSCOPE_REQUEST_TIMEOUT_SECONDS,
            max_retries=0,
        )

    def _call_sync(
        self,
        api_key: str,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
        response_format: dict | None = None,
        tools: list[dict] | None = None,
        stream: bool = False,
        stream_options: dict | None = None,
    ) -> Any:
        """统一使用兼容端点；流式响应的 delta 仅包含新增正文。"""
        kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "temperature": temperature,
            "extra_body": {"enable_thinking": False},
            "stream": stream,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format
        if tools is not None:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if stream_options is not None:
            kwargs["stream_options"] = stream_options
        try:
            return self._client.chat.completions.create(model=model, messages=messages, **kwargs)
        except BadRequestError as exc:
            if response_format is not None and any(
                term in str(exc).lower() for term in ("response_format", "json_object", "json_schema")
            ):
                raise LLMResponseFormatUnsupported(str(exc)) from exc
            raise

    # ── chat_completion ──

    async def chat_completion(
        self,
        model: str,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        json_mode: bool = True,
        *,
        response_schema: Callable[[], dict] | None = None,
        response_validator: Callable[[str | dict], dict] | None = None,
    ) -> dict:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        if not json_mode:
            return await self._chat_text(model, messages, max_tokens, temperature)

        return await self._chat_json(
            model,
            messages,
            max_tokens,
            temperature,
            response_validator=response_validator,
        )

    async def _chat_text(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
    ) -> dict:
        """非 JSON 模式：纯文本调用。"""
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await asyncio.to_thread(
                    self._call_sync,
                    self.api_key,
                    model,
                    messages,
                    max_tokens,
                    temperature,
                )
                content = resp.choices[0].message.content
                if isinstance(content, list):
                    content = content[0].get("text", "") if isinstance(content[0], dict) else str(content[0])
                usage = resp.usage.model_dump() if resp.usage else {}
                return {"text": content or "", "_model": model, "_usage": usage}
            except Exception as e:
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_BACKOFF[attempt]
                    print(f"  ↻ [dashscope] 模型 {model} 第 {attempt + 1} 次失败，{wait}s 后重试: {e}")
                    await asyncio.sleep(wait)
        raise last_error  # type: ignore[misc]

    async def _chat_json(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
        *,
        response_validator: Callable[[str | dict], dict] | None = None,
    ) -> dict:
        """JSON 模式：json_object → text_fallback；输出仍需调用方校验。"""
        rf: dict | None = {"type": "json_object"}
        response_format_label = "json_object"

        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await asyncio.to_thread(
                    self._call_sync,
                    self.api_key,
                    model,
                    messages,
                    max_tokens,
                    temperature,
                    response_format=rf,
                )
                content = resp.choices[0].message.content
                if isinstance(content, list):
                    content = content[0].get("text", "") if isinstance(content[0], dict) else str(content[0])
                parsed = response_validator(content)
                parsed["_model"] = model
                parsed["_response_format"] = response_format_label
                parsed["_usage"] = resp.usage.model_dump() if resp.usage else {}
                return parsed
            except LLMResponseFormatUnsupported:
                # 结构化输出不支持 → 降级为纯文本
                response_format_label = "text_fallback"
                rf = None
                continue
            except Exception as e:
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_BACKOFF[attempt]
                    print(f"  ↻ [dashscope] 模型 {model} 第 {attempt + 1} 次失败，{wait}s 后重试: {e}")
                    await asyncio.sleep(wait)

        raise last_error  # type: ignore[misc]

    # ── agent_completion ──

    async def agent_completion(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 1024,
        temperature: float = 0.1,
    ) -> dict:
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await asyncio.to_thread(
                    self._call_sync,
                    self.api_key,
                    model,
                    messages,
                    max_tokens,
                    temperature,
                    None,  # response_format
                    tools,
                )
                choice_msg = resp.choices[0].message.model_dump()
                content = choice_msg.get("content", None)
                raw_tool_calls = choice_msg.get("tool_calls", None) or []
                has_tool_call = len(raw_tool_calls) > 0

                tool_calls = []
                for tc in raw_tool_calls:
                    func = tc.get("function", {}) if isinstance(tc, dict) else getattr(tc, "function", {})
                    tc_id = tc.get("id", "") if isinstance(tc, dict) else getattr(tc, "id", "")
                    func_name = func.get("name", "") if isinstance(func, dict) else getattr(func, "name", "")
                    func_args = (
                        func.get("arguments", "{}") if isinstance(func, dict) else getattr(func, "arguments", "{}")
                    )
                    tool_calls.append(
                        {
                            "name": func_name,
                            "call_id": tc_id,
                            "arguments": func_args,
                        }
                    )

                # content 处理
                if isinstance(content, list):
                    content = content[0].get("text", "") if isinstance(content[0], dict) else str(content[0])
                output_text = content if not has_tool_call else None

                return {
                    "output_text": output_text,
                    "has_tool_call": has_tool_call,
                    "tool_calls": tool_calls,
                    "raw_message": dict(choice_msg) if hasattr(choice_msg, "items") else {},
                    "usage": resp.usage.model_dump() if resp.usage else {},
                }
            except Exception as e:
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_BACKOFF[attempt]
                    print(f"  ↻ [agent] [dashscope] 模型 {model} 第 {attempt + 1} 次失败，{wait}s 后重试: {e}")
                    await asyncio.sleep(wait)

        raise last_error  # type: ignore[misc]

    # ── chat_completion_stream: 流式文本生成 ──

    async def chat_completion_stream(
        self,
        model: str,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
        metadata: StreamMetadata | None = None,
    ) -> AsyncGenerator[str, None]:
        """百炼兼容接口流式回答，逐段消费新增正文。

        启用 stream_options={"include_usage": True} 以获取 token 统计。
        如果 SDK 不支持 stream_options，自动回退到不带该参数的调用。
        连接阶段异常直接 re-raise，由 provider 层触发降级；
        流式传输异常交由调度层处理。
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        # 尝试带 stream_options 的调用
        try:
            responses = await asyncio.to_thread(
                self._call_sync,
                self.api_key,
                model,
                messages,
                max_tokens,
                temperature,
                None,  # response_format
                None,  # tools
                True,  # stream
                {"include_usage": True},  # stream_options
            )
        except (TypeError, BadRequestError) as stream_opt_err:
            if "stream_options" not in str(stream_opt_err):
                raise
            print(f"  ↻ [dashscope] stream_options 不支持，回退: {stream_opt_err}")
            responses = await asyncio.to_thread(
                self._call_sync,
                self.api_key,
                model,
                messages,
                max_tokens,
                temperature,
                None,  # response_format
                None,  # tools
                True,  # stream
                None,  # stream_options
            )

        try:
            chunks = iter(responses)
            while (chunk := await asyncio.to_thread(next, chunks, None)) is not None:
                if metadata is not None and getattr(chunk, "usage", None):
                    metadata.usage = chunk.usage.model_dump()
                    metadata.model = model
                    metadata.provider = self.name
                if chunk.choices:
                    content = chunk.choices[0].delta.content
                    if content:
                        yield content
        finally:
            await asyncio.to_thread(responses.close)
