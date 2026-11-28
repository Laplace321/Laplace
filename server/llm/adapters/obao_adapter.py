"""
Laplace — Obao Cloud 适配器

继承 OpenAI 适配器，覆写 chat_completion 为 Chat Completions API。
obao 不支持 Responses API，但 agent_completion（Chat Completions + tools）可直接继承。
"""

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Any

from openai import AsyncOpenAI

from server.llm.adapters.openai_adapter import OpenAIAdapter
from server.llm.base import MAX_RETRIES, RETRY_BACKOFF, StreamMetadata, is_server_unavailable

# 已确认不支持 json_schema 的模型（进程内记忆）：之后直接用 json_object，省去每次失败的往返
_SCHEMA_UNSUPPORTED: set[str] = set()


class ObaoAdapter(OpenAIAdapter):
    """Obao Cloud 适配器 — Chat Completions API。

    - chat_completion: Chat Completions API (chat.completions.create)
      JSON 模式: json_schema(strict=False) → json_object → text_fallback
    - agent_completion: 继承父类（Chat Completions + tools）
    """

    # ── chat_completion: 覆写为 Chat Completions API ──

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
        client = self._get_client()

        if not json_mode:
            return await self._chat_text_cc(client, model, system_prompt, user_message, max_tokens, temperature)

        return await self._chat_json_cc(
            client,
            model,
            system_prompt,
            user_message,
            max_tokens,
            temperature,
            response_schema=response_schema,
            response_validator=response_validator,
        )

    async def _chat_text_cc(
        self,
        client: AsyncOpenAI,
        model: str,
        system_prompt: str,
        user_message: str,
        max_tokens: int,
        temperature: float,
    ) -> dict:
        """非 JSON 模式：纯文本调用（Chat Completions API）。"""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                choice = resp.choices[0]
                usage = resp.usage.model_dump() if resp.usage else {}
                return {"text": choice.message.content or "", "_model": model, "_usage": usage}
            except Exception as e:
                if is_server_unavailable(e):
                    print(f"  ✗ [{self.name}] 模型 {model} 服务端不可用，跳过重试: {e}")
                    raise
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_BACKOFF[attempt]
                    print(f"  ↻ [{self.name}] 模型 {model} 第 {attempt + 1} 次失败，{wait}s 后重试: {e}")
                    await asyncio.sleep(wait)
        raise last_error  # type: ignore[misc]

    async def _chat_json_cc(
        self,
        client: AsyncOpenAI,
        model: str,
        system_prompt: str,
        user_message: str,
        max_tokens: int,
        temperature: float,
        *,
        response_schema: Callable[[], dict] | None = None,
        response_validator: Callable[[str | dict], dict] | None = None,
    ) -> dict:
        """JSON 模式（Chat Completions API）。

        降级链: json_schema(strict=False) → json_object → text_fallback
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        schema = response_schema() if response_schema else None

        # 降级链：json_schema → json_object → text_fallback
        if schema and model not in _SCHEMA_UNSUPPORTED:
            response_format: dict[str, Any] | None = {
                "type": "json_schema",
                "json_schema": {
                    "name": "laplace_intent_response",
                    "strict": False,
                    "schema": schema,
                },
            }
            response_format_label = "json_schema"
        else:
            response_format = {"type": "json_object"}
            response_format_label = "json_object"

        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                }
                if response_format is not None:
                    kwargs["response_format"] = response_format

                resp = await client.chat.completions.create(**kwargs)
                content = resp.choices[0].message.content or ""
                parsed = response_validator(content)
                parsed["_model"] = model
                parsed["_response_format"] = response_format_label
                parsed["_usage"] = resp.usage.model_dump() if resp.usage else {}
                return parsed
            except Exception as e:
                err_str = str(e).lower()
                # json_schema 不支持 → 降级 json_object
                if (
                    response_format is not None
                    and response_format.get("type") == "json_schema"
                    # 部分上游（如 Gemini）对不支持的 Schema 只返回「invalid argument」
                    and any(
                        kw in err_str
                        for kw in ("response_format", "json_schema", "structured", "schema", "invalid argument")
                    )
                ):
                    response_format = {"type": "json_object"}
                    response_format_label = "json_object"
                    _SCHEMA_UNSUPPORTED.add(model)
                    print(f"  ↻ [{self.name}] json_schema 不支持，降级 json_object")
                    continue
                # json_object 不支持 → 降级 text_fallback
                if (
                    response_format is not None
                    and response_format.get("type") == "json_object"
                    and any(kw in err_str for kw in ("response_format", "json_object", "json_schema"))
                ):
                    response_format = None
                    response_format_label = "text_fallback"
                    print(f"  ↻ [{self.name}] json_object 不支持，降级 text_fallback")
                    continue
                if is_server_unavailable(e):
                    print(f"  ✗ [{self.name}] 模型 {model} 服务端不可用，跳过重试: {e}")
                    raise
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_BACKOFF[attempt]
                    print(f"  ↻ [{self.name}] 模型 {model} 第 {attempt + 1} 次失败，{wait}s 后重试: {e}")
                    await asyncio.sleep(wait)

        raise last_error  # type: ignore[misc]

    # ── agent_completion: 覆写父类，显式关闭 thinking ──

    async def agent_completion(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 1024,
        temperature: float = 0.1,
    ) -> dict:
        """Agent tool-use 调用 — 显式关闭 Claude thinking 模式。

        obao 代理的 Claude 模型可能默认开启 extended thinking，
        通过 extra_body 传入 thinking.type=disabled 显式关闭，
        与 dashscope 适配器的 enable_thinking=False 保持一致的防护级别。
        """
        client = self._get_client()

        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    tools=tools,
                    tool_choice="auto",
                    max_tokens=max_tokens,
                    temperature=temperature,
                    extra_body={"thinking": {"type": "disabled"}},
                )
                choice = resp.choices[0]
                message = choice.message
                raw_tool_calls = message.tool_calls or []
                has_tool_call = len(raw_tool_calls) > 0

                tool_calls = []
                for tc in raw_tool_calls:
                    tool_calls.append(
                        {
                            "name": tc.function.name or "",
                            "call_id": tc.id or "",
                            "arguments": tc.function.arguments or "{}",
                        }
                    )

                output_text = message.content if not has_tool_call else None

                return {
                    "output_text": output_text,
                    "has_tool_call": has_tool_call,
                    "tool_calls": tool_calls,
                    "raw_message": message.model_dump(),
                    "usage": resp.usage.model_dump() if resp.usage else {},
                }
            except Exception as e:
                if is_server_unavailable(e):
                    print(f"  ✗ [agent] [{self.name}] 模型 {model} 服务端不可用，跳过重试: {e}")
                    raise
                last_error = e
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_BACKOFF[attempt]
                    print(f"  ↻ [agent] [{self.name}] 模型 {model} 第 {attempt + 1} 次失败，{wait}s 后重试: {e}")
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
        """Obao Cloud 流式 generation — Chat Completions API stream=True。

        启用 stream_options={"include_usage": True} 以获取 token 统计。
        如果网关不支持 stream_options，自动回退到不带该参数的调用。
        连接阶段异常直接 re-raise，由 provider 层触发降级；
        流式传输中途异常才 yield 错误提示。
        """
        client = self._get_client()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        # 显式关闭 reasoning/thinking 模式，防止 gpt-5.5 等推理模型
        # 将内部思考过程混入 delta.content 导致回复中夹带推理文本
        extra_body = {"thinking": {"type": "disabled"}}

        # 尝试带 stream_options 的调用（支持 usage 统计）
        try:
            stream = await client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                stream=True,
                stream_options={"include_usage": True},
                extra_body=extra_body,
            )
        except Exception as stream_opt_err:
            if is_server_unavailable(stream_opt_err):
                print(f"  ✗ [{self.name}] 模型 {model} stream 服务端不可用，跳过: {stream_opt_err}")
                raise
            print(f"  ↻ [{self.name}] stream_options 不支持，回退: {stream_opt_err}")
            stream = await client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                stream=True,
                extra_body=extra_body,
            )

        # 流式传输阶段：异常 yield 错误提示
        try:
            async for chunk in stream:
                if metadata is not None and hasattr(chunk, "usage") and chunk.usage:
                    metadata.usage = chunk.usage.model_dump()
                    metadata.model = model
                    metadata.provider = self.name
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                # 仅 yield 正式内容，跳过 reasoning_content（推理模型可能返回此字段）
                if delta.content:
                    yield delta.content
        except Exception as exc:
            print(f"  ✗ [{self.name}] stream mid-transfer error: {exc}")
            yield "\n\n（生成过程中出现异常，请重试）"
