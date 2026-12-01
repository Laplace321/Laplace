"""请求处理管线（ADR-028 图引擎；v1.0 起数据问题只走查询中间语言，ADR-037）。

对外入口：

- ``handle_skill_mode`` — JSON 接口（/api/chat）
- ``stream_chat_events`` — SSE 流式接口（/api/chat/stream）的事件生成器
- ``resume_skill_mode`` — pending checkpoint 恢复执行

图结构（JSON 与流式拓扑一致，流式版把 guide / generate 换成流式节点）::

    classify ─┬→ share_link ─┬→ generate → END
              │              ├→ clarify  → END
              │              └→ template_fallback → END（数据暂不可用）
              ├→ query_ir   ─┬→ generate → END
              │              ├→ clarify  → END
              │              └→ template_fallback → END
              ├→ guide ─┬→ END（攻略检索）
              │         └→ query_ir（攻略库没有相关内容）
              └→ template_fallback → END（问候 / 超出范围）
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

# ChatResponse 在 main.py 中也有定义，这里重新定义一个兼容类型以避免循环导入
from pydantic import BaseModel

from server.answer_cache import CachedAnswer, request_key
from server.answer_cache import get as get_cached_answer
from server.edges import after_classify, after_guide, after_query_ir, after_share_link
from server.fallback import sse_event
from server.graph import END, PipelineState, StateGraph
from server.graph.checkpointer import SqliteCheckpointer
from server.graph.session import SessionStore
from server.logger import Phase, bind_trace_id, log_trace_event
from server.nodes.clarify import clarify_node
from server.nodes.classify import classify_node
from server.nodes.fallback import template_fallback_node
from server.nodes.generate import generate_node, generate_stream_node, restore_cached_answer
from server.nodes.guide import guide_node, guide_stream_node
from server.nodes.query_ir import query_ir_node
from server.nodes.share_link import share_link_node


def _build_graph(*, streaming: bool, confirmed: bool = False) -> StateGraph:
    g = StateGraph()
    g.add_node("classify", classify_node)
    g.add_node("query_ir", query_ir_node)
    g.add_node("share_link", share_link_node)
    g.add_node("clarify", clarify_node)
    g.add_node("template_fallback", template_fallback_node)
    if streaming:
        g.add_stream_node("guide", guide_stream_node)
        g.add_stream_node("generate", generate_stream_node)
    else:
        g.add_node("guide", guide_node)
        g.add_node("generate", generate_node)
    g.set_entry("query_ir" if confirmed else "classify")
    g.add_conditional_edge("classify", after_classify)
    g.add_conditional_edge("query_ir", after_query_ir)
    g.add_conditional_edge("share_link", after_share_link)
    g.add_conditional_edge("guide", after_guide)  # 攻略库查不到 → 查询中间语言
    for terminal in ("generate", "clarify", "template_fallback"):
        g.add_edge(terminal, END)
    return g


_GRAPHS: dict[tuple[bool, bool], StateGraph] = {}


def _get_graph(*, streaming: bool, confirmed: bool = False) -> StateGraph:
    key = (streaming, confirmed)
    if key not in _GRAPHS:
        _GRAPHS[key] = _build_graph(streaming=streaming, confirmed=confirmed)
    return _GRAPHS[key]


# ── 全局 SessionStore（多轮对话 + 系统主动中断）──

_SESSION_STORE: SessionStore | None = None


def _get_session_store() -> SessionStore:
    """惰性构造全局 SessionStore（默认 server/data/checkpoints.db，可用 ``LAPLACE_CHECKPOINT_DB`` 覆盖）。"""
    global _SESSION_STORE
    if _SESSION_STORE is None:
        db_path = os.environ.get("LAPLACE_CHECKPOINT_DB") or str(Path(__file__).parent / "data" / "checkpoints.db")
        _SESSION_STORE = SessionStore(SqliteCheckpointer(db_path))
    return _SESSION_STORE


def get_session_store() -> SessionStore:
    """对外暴露的 SessionStore 访问器（main.py 的 /chat/resume 路由复用）。"""
    return _get_session_store()


class ChatResponse(BaseModel):
    """对话响应（与 main.py 中的定义保持一致）。"""

    reply: str
    servants: list[dict]
    count: int
    query: dict
    model: str
    traceId: str | None = None
    display: dict | None = None


def _state_to_chat_response(state: PipelineState, trace_id: str) -> ChatResponse:
    return ChatResponse(
        reply=state.reply,
        servants=state.servants,
        count=state.count,
        query=state.query,
        model=state.model_used,
        traceId=trace_id,
        display=state.extras.get("result_display"),
    )


def _new_state(
    message: str, trace_id: str, start: float, client_ip: str, session_id: str, confirmation_context: str | None
) -> PipelineState:
    state = PipelineState(
        user_message=message,
        trace_id=trace_id,
        request_start=start,
        client_ip=client_ip,
        model_used="skill_mode",
        session_id=session_id,
    )
    state.extras["is_confirmation"] = confirmation_context is not None
    state.extras["confirmation_context_preview"] = confirmation_context[:200] if confirmation_context else None
    if session_id:
        state.extras["session_store"] = _get_session_store()
    return state


async def _log_routing_input(trace_id: str, message: str, client_ip: str, confirmation_context: str | None) -> None:
    await log_trace_event(
        trace_id,
        Phase.ROUTING_INPUT,
        {
            "query": message,
            "mode": "query_ir",
            "client_ip": client_ip,
            "is_confirmation": confirmation_context is not None,
            "confirmation_context": confirmation_context[:200] if confirmation_context else None,
        },
    )


async def _restore_answer(state: PipelineState) -> CachedAnswer | None:
    key = request_key(state)
    if key is None:
        return None
    state.extras["answer_cache_key"] = key
    if (answer := get_cached_answer(key)) is not None:
        await restore_cached_answer(state, answer)
    return answer


async def _log_error_final(state: PipelineState, trace_id: str, start: float, result: str, error: Exception) -> None:
    state.metric_labels["error_reason"] = result
    await log_trace_event(
        trace_id,
        Phase.FINAL,
        {
            "total_time_ms": (time.monotonic() - start) * 1000,
            "result": result,
            "mode": result,
            "total_tokens": state.trace_total_tokens,
            "metric_labels": dict(state.metric_labels),
        },
        error=str(error),
    )


async def handle_skill_mode(
    user_message: str,
    trace_id: str,
    client_ip: str = "unknown",
    confirmation_context: str | None = None,
    session_id: str = "",
    confirmation_id: str | None = None,
) -> ChatResponse:
    """JSON 接口入口：跑完整图，把 state 拼装为 ChatResponse（降级节点已写好回复）。"""
    if confirmation_context:
        user_message = f"{user_message}\n[用户确认：{confirmation_context}]"
    start = time.monotonic()
    bind_trace_id(trace_id)
    await _log_routing_input(trace_id, user_message, client_ip, confirmation_context)
    state = _new_state(user_message, trace_id, start, client_ip, session_id, confirmation_context)
    confirmed = bool(confirmation_id and confirmation_id.startswith("pick-"))
    if confirmed and not _restore_selection(state, confirmation_id):
        return ChatResponse(reply=EXPIRED_SELECTION, servants=[], count=0, query={}, model="error", traceId=trace_id)
    try:
        if confirmed:
            state = await _get_graph(streaming=False, confirmed=True).run(state)
        elif await _restore_answer(state) is None:
            state = await _get_graph(streaming=False).run(state)
    except Exception as e:  # noqa: BLE001
        await _log_error_final(state, trace_id, start, "routing_error", e)
        return ChatResponse(
            reply="抱歉，处理问题时遇到异常，请稍后重试。",
            servants=[],
            count=0,
            query={},
            model="error",
            traceId=trace_id,
        )
    return _state_to_chat_response(state, trace_id)


async def resume_skill_mode(
    *,
    session_id: str,
    supplement_message: str,
    trace_id: str,
    client_ip: str = "unknown",
    confirmation_id: str | None = None,
) -> ChatResponse:
    """从 pending checkpoint 恢复：原问题作为确认上下文、补充答复作为新消息，重新跑一次完整管线。"""
    if confirmation_id and confirmation_id.startswith("pick-"):
        return await handle_skill_mode(
            user_message=supplement_message,
            trace_id=trace_id,
            client_ip=client_ip,
            session_id=session_id,
            confirmation_id=confirmation_id,
        )
    store = _get_session_store()
    pending = store.load_pending(session_id)
    if pending is None:
        await log_trace_event(trace_id, "resume_no_pending", {"session_id": session_id})
        return ChatResponse(
            reply="对话已超时或不存在待恢复的状态，请重新开始一次提问。",
            servants=[],
            count=0,
            query={"error": "no_pending", "session_id": session_id},
            model="error",
            traceId=trace_id,
        )
    original_message = getattr(pending, "user_message", "") or ""
    store.clear_pending(session_id)
    await log_trace_event(
        trace_id,
        Phase.RESUME_LOADED,
        {
            "session_id": session_id,
            "original_message_preview": original_message[:200],
            "supplement_preview": supplement_message[:200],
        },
    )
    return await handle_skill_mode(
        user_message=supplement_message,
        trace_id=trace_id,
        client_ip=client_ip,
        confirmation_context=original_message or None,
        session_id=session_id,
    )


EXPIRED_SELECTION = "这个选项已失效，请重新发起查询。"


def _restore_selection(state: PipelineState, option_id: str) -> bool:
    store = state.extras.get("session_store")
    pending = store.load_pending(state.session_id) if store is not None else None
    if pending is None:
        return False
    choice = pending.extras.get("selection_options", {}).get(option_id)
    ir = pending.extras.get("query_ir")
    if choice is None or not isinstance(ir, dict):
        return False
    store.clear_pending(state.session_id)
    state.user_message = pending.user_message
    state.classified_pipeline = pending.classified_pipeline
    state.turn_type = pending.turn_type
    state.metric_labels.update(pending.metric_labels)
    for field in ("error_reason", "clarification_type"):
        state.metric_labels.pop(field, None)
    state.extras["confirmed_query"] = ir
    state.extras["confirmed_selections"] = (*pending.extras.get("confirmed_selections", ()), choice)
    if reference := pending.extras.get("prev_result_reference"):
        state.extras["prev_result_reference"] = reference
    return True


async def stream_chat_events(
    message: str,
    *,
    client_ip: str = "unknown",
    confirmation_context: str | None = None,
    confirmation_id: str | None = None,
    session_id: str = "",
):
    """SSE 流式入口：每条事件由 ``sse_event`` 序列化，最后一定 yield 一条 done 事件。

    结构化点选恢复原查询，自定义补充继续走规划器。
    """
    trace_id = uuid.uuid4().hex[:8]
    start = time.monotonic()
    bind_trace_id(trace_id)
    if confirmation_context:
        message = f"{message}\n[用户确认：{confirmation_context}]"
    state = _new_state(message, trace_id, start, client_ip, session_id, confirmation_context)
    state.extras["streaming"] = True
    confirmed = bool(confirmation_id and confirmation_id.startswith("pick-"))
    if confirmed and not _restore_selection(state, confirmation_id):
        yield sse_event("error", {"message": EXPIRED_SELECTION})
        yield sse_event("done", {"model": "error", "traceId": trace_id})
        return
    await _log_routing_input(trace_id, message, client_ip, confirmation_context)
    try:
        cached = None if confirmed else await _restore_answer(state)
        if cached is not None:
            if cached.display:
                yield sse_event("result", cached.display)
            else:
                yield sse_event("thinking", {"phase": "routed", "message": "已找到查询结果"})
            yield sse_event("delta", {"text": cached.reply, "structured_summary": cached.structured_summary})
        else:
            graph = _get_graph(streaming=True, confirmed=True) if confirmed else _get_graph(streaming=True)
            async for produced in graph.run_stream(state):
                yield sse_event(produced["type"], produced["data"])
    except Exception as e:  # noqa: BLE001
        await _log_error_final(state, trace_id, start, "stream_error", e)
        yield sse_event("error", {"message": "服务异常，请稍后重试"})
        yield sse_event("done", {"model": "error", "traceId": trace_id})
        return
    yield sse_event("done", _build_done_data(state, trace_id))


def _build_done_data(state: PipelineState, trace_id: str) -> dict:
    """done 事件：model / traceId；澄清时附 needs_confirmation。"""
    data: dict = {"model": state.model_used or "unknown", "traceId": trace_id}
    if isinstance(state.query, dict) and state.query.get("mode") == "clarification":
        data["needs_confirmation"] = True
    return data
