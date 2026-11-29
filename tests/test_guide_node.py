"""攻略检索节点（链路 C）：无匹配时给预置回复；有匹配时生成并附来源。"""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from server.graph.state import PipelineState
from server.nodes.guide import guide_node


class _Chunk:
    def __init__(self, content: str, metadata: dict):
        self.content = content
        self.metadata = metadata


def _state(message: str) -> PipelineState:
    return PipelineState(user_message=message, trace_id="g", request_start=time.monotonic(), model_used="m")


@pytest.mark.asyncio
async def test_guide_no_match_returns_canned_reply():
    with patch("server.nodes.guide._prepare_guide_context", return_value=None):
        state = await guide_node(_state("某个冷门关卡"))
    assert "未找到相关内容" in state.reply
    assert state.servants == [] and state.count == 0


@pytest.mark.asyncio
async def test_guide_with_results_appends_source():
    chunks = [_Chunk("弓阶戴冠战推荐使用 BB", {"title": "戴冠战攻略", "section": "弓阶", "author": "某作者"})]

    async def fake_chat_completion(**kwargs):
        return {"text": "弓阶戴冠战核心从者是 BB。", "_usage": {"total_tokens": 50}, "_model": "fake"}

    with (
        patch(
            "server.nodes.guide._prepare_guide_context",
            return_value=(chunks, {"戴冠战攻略"}, {"戴冠战攻略": "某作者"}),
        ),
        patch("server.nodes.guide.chat_completion", side_effect=fake_chat_completion),
    ):
        state = await guide_node(_state("戴冠战弓阶推荐"))
    assert "BB" in state.reply and "戴冠战攻略" in state.reply
