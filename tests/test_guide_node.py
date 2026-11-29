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
async def test_guide_no_match_hands_over_to_query_ir():
    """缺陷（线上 2026-11-29）：「术阶戴冠战怎么打」攻略库没有术阶攻略，直接回答「未找到」。改为交给查询中间语言。"""
    from server.edges import after_guide

    with patch("server.nodes.guide._prepare_guide_context", return_value=None):
        state = await guide_node(_state("术阶戴冠战怎么打"))
    assert state.extras.get("guide_miss") and not state.reply
    assert after_guide(state) == "query_ir"


@pytest.mark.asyncio
async def test_guide_hit_ends():
    from server.edges import after_guide
    from server.graph.engine import END

    assert after_guide(_state("x")) == END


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
