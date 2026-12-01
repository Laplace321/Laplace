"""流式对话图端到端（缺陷：下线旧链路时流式节点被套上非生成器装饰器，所有流式请求报「服务异常」，
单元测试未覆盖流式图）。打桩大模型，跑完整 stream_chat_events。"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from server.pipeline import _build_graph, stream_chat_events


def test_stream_graph_builds():
    _build_graph(streaming=True)  # 流式节点必须是 async generator，否则建图即报错
    _build_graph(streaming=False)


async def _collect(message: str) -> list[tuple[str, dict]]:
    out = []
    async for raw in stream_chat_events(message, client_ip="t"):
        event = raw.split("\n")[0].removeprefix("event: ")
        data = json.loads(raw.split("\n")[1].removeprefix("data: "))
        out.append((event, data))
    return out


@pytest.mark.asyncio
async def test_greeting_streams_template_reply():
    async def fake_classifier(**kwargs):
        return {"pipeline": "FALLBACK", "confidence": 0.95, "turn_type": "MAJOR", "fallback_code": "greeting"}

    with patch("server.nodes.classify.chat_completion", side_effect=fake_classifier):
        events = await _collect("你好")
    types = [e for e, _ in events]
    assert "error" not in types and types[-1] == "done"
    assert any(e == "delta" and "Laplace" in d.get("text", "") for e, d in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_data_question_streams_generated_answer(interrupted):
    from server.graph.results import ExecutionResult
    from server.nodes import query_ir as qi

    async def fake_classifier(**kwargs):
        return {"pipeline": "A", "confidence": 0.9, "turn_type": "MAJOR", "fallback_code": None}

    async def fake_query_ir(state):
        state.extras["query_ir"] = {"对象": "从者"}
        state.extras["executor_result"] = ExecutionResult(
            total_found=1, response_skill=qi.IRResponse(), custom_context={"状态": "结果", "名称": "千子村正"}
        )
        return state

    async def fake_stream(**kwargs):
        for chunk in ("千子村正", "的技能如下"):
            yield chunk
        if interrupted:
            raise TimeoutError("test stream interruption")

    with (
        patch("server.nodes.classify.chat_completion", side_effect=fake_classifier),
        patch("server.pipeline.query_ir_node", side_effect=fake_query_ir),
        patch("server.nodes.generate.chat_completion_stream", side_effect=fake_stream),
    ):
        from server import pipeline

        pipeline._GRAPHS.clear()
        events = await _collect("千子村正的技能")
        pipeline._GRAPHS.clear()
    types = [e for e, _ in events]
    assert "error" not in types and types[-1] == "done"
    from server.llm.base import STREAM_INTERRUPTED_MESSAGE
    from server.logger import find_trace_events

    notice = STREAM_INTERRUPTED_MESSAGE if interrupted else ""
    assert "".join(d.get("text", "") for e, d in events if e == "delta") == "千子村正的技能如下" + notice
    traces = find_trace_events(events[-1][1]["traceId"])
    final = next(event["data"] for event in traces if event["phase"] == "final")
    assert final["result"] == ("generation_error" if interrupted else "success")


@pytest.mark.asyncio
async def test_guide_miss_falls_back_to_query_ir_in_stream():
    """攻略库查不到时，流式图继续走查询中间语言并生成回答，而不是回复「未找到」。"""
    from server.graph.results import ExecutionResult
    from server.nodes import query_ir as qi

    async def fake_classifier(**kwargs):
        return {"pipeline": "C", "confidence": 0.9, "turn_type": "MAJOR", "fallback_code": None}

    async def fake_query_ir(state):
        state.extras["query_ir"] = {"对象": "从者"}
        state.extras["executor_result"] = ExecutionResult(
            total_found=1, response_skill=qi.IRResponse(), custom_context={"状态": "结果"}
        )
        return state

    async def fake_stream(**kwargs):
        yield "共享队伍如下"

    with (
        patch("server.nodes.classify.chat_completion", side_effect=fake_classifier),
        patch("server.nodes.guide._prepare_guide_context", return_value=None),
        patch("server.pipeline.query_ir_node", side_effect=fake_query_ir),
        patch("server.nodes.generate.chat_completion_stream", side_effect=fake_stream),
    ):
        from server import pipeline

        pipeline._GRAPHS.clear()
        events = await _collect("术阶戴冠战怎么打")
        pipeline._GRAPHS.clear()
    text = "".join(d.get("text", "") for e, d in events if e == "delta")
    assert text == "共享队伍如下" and "未找到" not in text


@pytest.mark.asyncio
async def test_structured_team_result_keeps_text_reply_without_model_generation():
    from server import pipeline
    from server.graph.results import ExecutionResult
    from server.nodes.query_ir import IRResponse

    async def fake_classifier(**kwargs):
        return {"pipeline": "A", "confidence": 0.9, "turn_type": "MAJOR"}

    async def fake_query_ir(state):
        state.extras["executor_result"] = ExecutionResult(total_found=30, response_skill=IRResponse())
        state.extras["result_display"] = {"类型": "共享队伍", "匹配队伍数": 30}
        state.extras["result_reference"] = {"matched": ["private"]}
        state.extras["direct_result_reply"] = "共有 30 支共享队伍"
        return state

    with (
        patch("server.nodes.classify.chat_completion", side_effect=fake_classifier),
        patch("server.pipeline.query_ir_node", side_effect=fake_query_ir),
        patch(
            "server.nodes.generate.chat_completion_stream", side_effect=AssertionError("unexpected generation")
        ) as llm,
    ):
        pipeline._GRAPHS.clear()
        try:
            events = await _collect("术阶戴冠战组队攻略")
        finally:
            pipeline._GRAPHS.clear()
        llm.assert_not_called()
    assert ("result", {"类型": "共享队伍", "匹配队伍数": 30}) in events
    assert ("delta", {"text": "共有 30 支共享队伍", "structured_summary": True}) in events
    assert "private" not in str(events) and events[-1][0] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ir", "question", "labels"),
    [
        (
            {"对象": "从者", "意图": "对比", "名称": ["卡斯特", "斯卡蒂"]},
            "比较卡斯特和斯卡蒂",
            ["阿尔托莉雅·卡斯特（狂阶）", "术阶"],
        ),
        (
            {"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", "关卡": "冠位戴冠战"}},
            "戴冠战怎么配队",
            ["キャスター"],
        ),
    ],
)
async def test_picking_ir_options_resumes_saved_query(tmp_path, monkeypatch, ir, question, labels):
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient

    from server import pipeline
    from server.gamedata.runtime import get_query_context
    from server.graph.checkpointer import SqliteCheckpointer
    from server.graph.session import SessionStore
    from server.main import app

    if get_query_context() is None:
        pytest.skip("未构建本地事实库")

    async def fake_stream(**kwargs):
        yield "已完成查询"

    classifier = AsyncMock(return_value={"pipeline": "A", "confidence": 0.99, "turn_type": "MAJOR"})
    planner = AsyncMock(return_value=ir)
    session_store = SessionStore(SqliteCheckpointer(str(tmp_path / "checkpoints.db")))
    monkeypatch.setattr(pipeline, "_SESSION_STORE", session_store)
    monkeypatch.setattr(pipeline, "_GRAPHS", {})
    monkeypatch.setattr("server.nodes.classify.chat_completion", classifier)
    monkeypatch.setattr("server.nodes.query_ir.chat_completion", planner)
    monkeypatch.setattr("server.nodes.generate.chat_completion_stream", fake_stream)

    transport = ASGITransport(app=app, client=("192.0.2.16" if len(labels) == 2 else "192.0.2.17", 12345))
    async with AsyncClient(transport=transport, base_url="http://test") as client:

        async def query(session="selection-session", **params):
            response = await client.get(
                "/api/chat/stream", params={"message": question, "session_id": session, **params}
            )
            assert response.status_code == 200
            return [
                (lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: ")))
                for block in response.text.strip().split("\n\n")
                if (lines := block.splitlines()) and len(lines) > 1
            ]

        events = await query()
        confirmed = []
        for label in labels:
            clarification = next(data for event, data in events if event == "clarification")
            option = next(opt for opt in clarification["options"] if label in opt["label"])
            assert option["id"].startswith("pick-")
            assert any(event == "error" for event, _ in await query("different-session", confirmation_id=option["id"]))
            events = await query(confirmation_id=option["id"], confirmation_context="改写后的无关选项文案")
            assert any(event == "error" for event, _ in await query(confirmation_id=option["id"]))
            confirmed.append(option)

        assert not any(event in ("error", "clarification") for event, _ in events)
        assert any(event == "delta" for event, _ in events)
        classifier.assert_awaited_once()
        planner.assert_awaited_once()
        snapshot = session_store.load_prev_turn("selection-session")
        assert snapshot.query["query_ir"] == ir
        assert len(snapshot.query["confirmed_selections"]) == len(confirmed)
        if len(labels) == 2:
            assert snapshot.query["confirmed_selections"][0] == ("entity:servant", "卡斯特", "704700")
        else:
            assert snapshot.query["result_reference"]["quest"] == 94151247
