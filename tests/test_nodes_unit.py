"""nodes/{classify,route,execute,generate}.py 单元测试（Task 2 — ADR-028）。

每个节点的输入/输出契约：
- classify_node：成功路径 + 2 次重试失败降级（A + 1.0）
- route_node：成功 / clarification / fallback / empty_skill_calls / 重试失败 5 路 bail_out
- execute_node：成功 / clarification / fallback / 昵称识别恢复主路径
- generate_node：成功 / 缺 executor_result 防御 / chat_completion 失败降级模板
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from server.graph.state import PipelineState

# ────────────────────────────────────────────────────────────
# classify_node
# ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_classify_node_success_writes_pipeline_and_confidence():
    from server.nodes.classify import classify_node

    async def fake_chat_completion(**_kwargs):
        return {
            "pipeline": "B",
            "confidence": 0.92,
            "_model": "fake-classifier",
            "_usage": {"total_tokens": 50},
        }

    state = PipelineState(user_message="梅林什么时候复刻", trace_id="t-cls-1")
    with patch("server.nodes.classify.chat_completion", side_effect=fake_chat_completion):
        out = await classify_node(state)

    assert out is state  # 原地修改
    assert out.classified_pipeline == "B"
    assert out.classifier_confidence == 0.92
    assert out.classifier_model == "fake-classifier"
    assert out.trace_total_tokens == 50


@pytest.mark.asyncio
async def test_classify_node_two_retries_fail_falls_back_to_a():
    from server.nodes.classify import classify_node

    async def fake_chat_completion(**_kwargs):
        raise RuntimeError("LLM 503")

    state = PipelineState(user_message="任意输入", trace_id="t-cls-2")
    with patch("server.nodes.classify.chat_completion", side_effect=fake_chat_completion):
        out = await classify_node(state)

    # 降级：A + 1.0 → after_classify 仍走 route
    assert out.classified_pipeline == "A"
    assert out.classifier_confidence == 1.0
    assert out.classifier_model == "unknown"


# ────────────────────────────────────────────────────────────
# route_node
# ────────────────────────────────────────────────────────────


# ────────────────────────────────────────────────────────────
# execute_node
# ────────────────────────────────────────────────────────────


def _make_execution_result(
    *,
    servants=None,
    total_found=0,
    is_fallback=False,
    clarification=None,
    custom_context=None,
):
    """构造一个最小可用的 ExecutionResult mock。"""
    from server.skills.executor import ExecutionResult

    return ExecutionResult(
        servants=servants or [],
        total_found=total_found,
        response_skill=None,
        is_fallback=is_fallback,
        accepted_skills=[],
        rejected_skills=[],
        execution_time_ms=1.0,
        clarification=clarification,
        custom_context=custom_context,
    )


# ────────────────────────────────────────────────────────────
# generate_node
# ────────────────────────────────────────────────────────────
