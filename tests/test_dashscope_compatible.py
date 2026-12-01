"""百炼兼容端点：真实 SDK 的序列化、增量流与错误传播回归。"""

import asyncio
import json

import httpx
import pytest
from openai import OpenAI, RateLimitError

from server.llm.adapters.dashscope_adapter import DashscopeAdapter
from server.llm.base import StreamMetadata


def adapter_with_handler(handler):
    adapter = DashscopeAdapter("dashscope", "https://bailian.test/compatible-mode/v1", "test-key")
    adapter._client.close()
    adapter._client = OpenAI(
        api_key="test-key",
        base_url=adapter.base_url,
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return adapter


def completion(content=None, tool_calls=None):
    return {
        "id": "test",
        "object": "chat.completion",
        "created": 0,
        "model": "qwen3.7-plus",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }


def test_json_uses_configured_url_and_disables_thinking():
    def handler(request):
        body = json.loads(request.content)
        assert str(request.url) == "https://bailian.test/compatible-mode/v1/chat/completions"
        assert body["model"] == "qwen3.7-plus"
        assert body["enable_thinking"] is False
        assert body["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json=completion('{"ok":true}'))

    adapter = adapter_with_handler(handler)
    try:
        result = asyncio.run(
            adapter.chat_completion("qwen3.7-plus", "Return JSON", "test", response_validator=json.loads)
        )
        assert result["ok"] is True
        assert result["_usage"]["total_tokens"] == 12
    finally:
        adapter._client.close()


def test_stream_yields_only_new_text_and_keeps_usage():
    def handler(request):
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["enable_thinking"] is False
        chunks = [
            {"choices": [{"index": 0, "delta": {"reasoning_content": "不可展示"}}]},
            {"choices": [{"index": 0, "delta": {"content": "测试"}}]},
            {"choices": [{"index": 0, "delta": {"content": "通过。"}}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}},
        ]
        events = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=events)

    adapter = adapter_with_handler(handler)
    metadata = StreamMetadata()

    async def collect():
        return "".join(
            [c async for c in adapter.chat_completion_stream("qwen3.7-plus", "system", "user", metadata=metadata)]
        )

    try:
        assert asyncio.run(collect()) == "测试通过。"
        assert metadata.usage["total_tokens"] == 12
        assert metadata.model == "qwen3.7-plus"
    finally:
        adapter._client.close()


def test_agent_preserves_tool_call_and_raw_message():
    def handler(request):
        assert json.loads(request.content)["tool_choice"] == "auto"
        return httpx.Response(
            200,
            json=completion(
                tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
            ),
        )

    adapter = adapter_with_handler(handler)
    try:
        result = asyncio.run(
            adapter.agent_completion(
                "qwen3.7-plus",
                [{"role": "user", "content": "test"}],
                [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
            )
        )
        assert result["has_tool_call"] is True
        assert result["tool_calls"][0]["call_id"] == "call_1"
        assert result["raw_message"]["tool_calls"][0]["function"]["name"] == "lookup"
    finally:
        adapter._client.close()


def test_rate_limit_is_not_hidden_by_sdk_retries():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            429, json={"error": {"code": "Throttling.AllocationQuota", "message": "Allocated quota exceeded"}}
        )

    adapter = adapter_with_handler(handler)
    try:
        with pytest.raises(RateLimitError):
            adapter._call_sync("test-key", "qwen3.7-plus", [], 64, 0)
        assert len(requests) == 1
    finally:
        adapter._client.close()
