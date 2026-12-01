"""生成节点 — 用查询中间语言 / 分享链接的结果（全中文、带依据的完整上下文）生成回复。

- 上下文：``executor_result.custom_context``（已由 L4 工具层中文化，不再拼装旧链路字段）
- Prompt：``executor_result.response_skill.build_prompt``（查询中间语言、分享链接各一套）
- 本轮快照写入 SessionStore，供下一轮分类器与查询规划器判断追问（ADR-037）

流式版本的持久化保护（线上 a37bf312 教训）：客户端中断会向 async generator 注入 GeneratorExit，
因此快照在回复确定后立即同步构造，保存放在最外层 finally，只做同步调用。
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator

from server.answer_cache import CachedAnswer, put
from server.graph.decorators import with_trace
from server.graph.session import PREV_SUMMARY_MAX_CHARS, SessionStore, TurnSnapshot
from server.graph.state import PipelineState
from server.llm import StreamMetadata, chat_completion, chat_completion_stream
from server.llm.base import STREAM_INTERRUPTED_MESSAGE
from server.logger import Phase, log_trace_event, log_trace_event_sync
from server.prompts import get_ir_generation_prompt

SYSTEM_PROMPT = (
    "You are a helpful AI assistant. You MUST strictly follow the provided data and NEVER use your internal "
    "knowledge about FGO."
)
GENERATION_FAILED = "暂时无法生成回复，请稍后重试。"


def _latency_bucket(total_ms: float) -> str:
    """将耗时映射为有限桶，控制 BI label 基数。"""
    if total_ms < 200:
        return "<200ms"
    if total_ms < 500:
        return "200-500ms"
    if total_ms < 1000:
        return "500-1000ms"
    if total_ms < 3000:
        return "1000-3000ms"
    if total_ms < 5000:
        return "3000-5000ms"
    return ">=5000ms"


def _ir_brief(state: PipelineState) -> str:
    """本轮查询的摘要（写进上一轮摘要，便于下一轮判断追问）。"""
    result = state.extras.get("executor_result")
    ctx = getattr(result, "custom_context", None)
    if isinstance(ctx, dict):
        brief = ctx.get("查询") or ctx.get("名称") or ctx.get("活动") or ctx.get("道具") or ctx.get("关卡")
        if brief:
            return str(brief) if not isinstance(brief, dict) else str(brief.get("名称") or brief)
    ir = state.extras.get("query_ir") or {}
    calc = ir.get("计算") if isinstance(ir, dict) else None
    if isinstance(calc, dict):  # 计算类：写明算的是什么
        who = "、".join(calc.get("从者") or [])
        return f"计算·{calc.get('类型', '')}：{who}" + (f"，关卡 {calc['关卡']}" if calc.get("关卡") else "")
    rec = ir.get("推荐") if isinstance(ir, dict) else None
    if isinstance(rec, dict):
        return f"推荐·{rec.get('目标', '')}：{rec.get('关卡') or rec.get('活动') or ''}"
    return ""


def _prompt(state: PipelineState, result) -> tuple[str, dict | list | None]:
    context_data = result.custom_context
    context_json = json.dumps(context_data, ensure_ascii=False)
    builder = result.response_skill
    prompt = (
        builder.build_prompt(state.user_message, context_json)
        if builder is not None
        else get_ir_generation_prompt(state.user_message, context_json)
    )
    return prompt, context_data


def _query_info(state: PipelineState) -> dict:
    info: dict = {"mode": "query_ir"}
    if state.extras.get("query_ir") is not None:  # 多轮追问在上一轮查询基础上修改
        info["query_ir"] = state.extras["query_ir"]
    return info


def _snapshot(state: PipelineState, final_reply: str, total_found: int, query_info: dict) -> TurnSnapshot:
    brief = state.extras.get("cached_query_brief") or _ir_brief(state)
    raw_summary = f"上一轮：{brief or '（无）'}；命中 {total_found} 条；回复要点：{final_reply}"
    if len(raw_summary) > PREV_SUMMARY_MAX_CHARS:
        raw_summary = raw_summary[: PREV_SUMMARY_MAX_CHARS - 1] + "…"
    snapshot_query = dict(query_info)
    if ref := state.extras.get("result_reference"):
        snapshot_query["result_reference"] = ref
    if selections := state.extras.get("confirmed_selections"):
        snapshot_query["confirmed_selections"] = selections
    return TurnSnapshot(
        session_id=state.session_id,
        user_message=state.user_message,
        reply=final_reply,
        summary=raw_summary,
        pipeline=state.classified_pipeline or "A",
        skill_calls=[],
        response_skill_name=state.response_skill_name or "respond_query_ir",
        servants=[],
        servant_briefs=[],
        query=snapshot_query,
        turn_type=state.turn_type or "MAJOR",
        timestamp=time.time(),
    )


async def _final_trace(state: PipelineState, gen_model: str, total_found: int, final_result: str) -> None:
    total_time_ms = round((time.monotonic() - state.request_start) * 1000, 2)
    state.metric_labels.update(
        {
            "model": gen_model,
            "total_tokens": int(state.trace_total_tokens),
            "latency_bucket": _latency_bucket(total_time_ms),
        }
    )
    await log_trace_event(
        state.trace_id,
        Phase.FINAL,
        {
            "total_time_ms": total_time_ms,
            "total_found": total_found,
            "result": final_result,
            "mode": "oneshot",
            "total_tokens": state.trace_total_tokens,
            "answer_cache_hit": bool(state.extras.get("answer_cache_hit")),
            "metric_labels": dict(state.metric_labels),
        },
    )


def _remember_answer(state: PipelineState, result: str) -> None:
    if result != "success" or not state.extras.get("cacheable_answer"):
        return
    put(
        state.extras["answer_cache_key"],
        CachedAnswer(
            state.reply,
            state.count,
            state.extras["query_ir"],
            state.extras.get("result_display"),
            state.extras.get("result_reference"),
            _ir_brief(state),
            bool(state.extras.get("direct_result_reply")),
        ),
    )


async def restore_cached_answer(state: PipelineState, answer: CachedAnswer) -> None:
    """新请求保留自己的 trace 和会话，恢复可追问的事实与界面结果。"""
    state.turn_type = "MAJOR"
    state.model_used = "cache"
    state.metric_labels.update({"pipeline": "A", "turn_type": "MAJOR", "skill_names": "query_ir", "has_prev_turn": 0})
    state.extras.update(
        {
            "query_ir": answer.ir,
            "result_display": answer.display,
            "result_reference": answer.reference,
            "cached_query_brief": answer.brief,
            "answer_cache_hit": True,
        }
    )
    await _finish_direct_result(state, answer.count, answer.reply)


async def _finish_direct_result(state: PipelineState, total_found: int, reply: str) -> None:
    state.reply = reply
    state.count = total_found
    state.query = _query_info(state)
    store = state.extras.get("session_store")
    if store is not None and state.session_id:
        try:
            store.save_turn(_snapshot(state, reply, total_found, state.query))
        except Exception as exc:  # noqa: BLE001 — 保存失败不丢本轮结果
            await log_trace_event(None, Phase.SESSION_SAVE_TURN_FAILED, {"error": str(exc)})
    await _final_trace(state, state.model_used or "unknown", total_found, "success")
    _remember_answer(state, "success")


@with_trace(Phase.NODE_GENERATE)
async def generate_node(state: PipelineState) -> PipelineState:
    """非流式生成：组装 Prompt → LLM → 写入 state.reply / query，并保存本轮快照。"""
    result = state.extras.get("executor_result")
    if result is None:  # 防御性兜底：查询节点未产出结果时不应到达此处
        state.reply = GENERATION_FAILED
        state.query = _query_info(state)
        return state

    total_found = result.total_found
    if direct := state.extras.get("direct_result_reply"):
        await _finish_direct_result(state, total_found, direct)
        return state
    gen_prompt, context_data = _prompt(state, result)
    await log_trace_event(state.trace_id, Phase.CONTEXT_BUILD, {"context_data": context_data})
    await log_trace_event(state.trace_id, Phase.GENERATION_INPUT, {"generation_prompt": gen_prompt})

    gen_model, final_result = "unknown", "success"
    try:
        gen_response = await chat_completion(
            system_prompt=SYSTEM_PROMPT, user_message=gen_prompt, temperature=0.1, json_mode=False
        )
        final_reply = gen_response.get("text", "").strip()
        gen_usage = gen_response.get("_usage", {})
        gen_model = gen_response.get("_model", "unknown")
        state.trace_total_tokens += gen_usage.get("total_tokens", 0)
        if not final_reply:
            raise ValueError("Empty response from LLM")
    except Exception as gen_err:  # noqa: BLE001
        final_result, final_reply = "generation_error", GENERATION_FAILED
        await log_trace_event(state.trace_id, Phase.GENERATION_OUTPUT, {"reply": final_reply}, error=str(gen_err))
    else:
        await log_trace_event(
            state.trace_id, Phase.GENERATION_OUTPUT, {"reply": final_reply, "generation_usage": gen_usage}
        )

    await _final_trace(state, gen_model, total_found, final_result)
    query_info = _query_info(state)
    state.reply = final_reply
    state.servants = []
    state.count = total_found
    state.query = query_info
    _remember_answer(state, final_result)

    session_store: SessionStore | None = state.extras.get("session_store")
    if session_store is not None and state.session_id:
        try:
            session_store.save_turn(_snapshot(state, final_reply, total_found, query_info))
        except Exception as save_err:  # noqa: BLE001 — 写快照失败不影响本轮回复
            await log_trace_event(state.trace_id, Phase.SESSION_SAVE_TURN_FAILED, {"error": str(save_err)})
    return state


async def generate_stream_node(state: PipelineState) -> AsyncGenerator:
    """流式生成：yield thinking / delta 事件，最后 yield 更新后的 state。
    （流式节点必须是 async generator，不能套 with_trace；埋点在函数内显式完成。）"""
    pending_snapshot: TurnSnapshot | None = None
    session_store: SessionStore | None = state.extras.get("session_store")
    save_enabled = session_store is not None and bool(state.session_id)

    try:
        result = state.extras.get("executor_result")
        if result is None:
            state.reply = GENERATION_FAILED
            state.query = _query_info(state)
            yield {"type": "delta", "data": {"text": state.reply}}
            yield state
            return

        total_found = result.total_found
        display = state.extras.get("result_display")
        if direct := state.extras.get("direct_result_reply"):
            await _finish_direct_result(state, total_found, direct)
            if display:
                yield {"type": "result", "data": display}
            yield {"type": "delta", "data": {"text": direct, "structured_summary": bool(display)}}
            yield state
            return
        if display:
            yield {"type": "result", "data": display}
        gen_prompt, context_data = _prompt(state, result)
        await log_trace_event(state.trace_id, Phase.CONTEXT_BUILD, {"context_data": context_data})
        await log_trace_event(state.trace_id, Phase.GENERATION_INPUT, {"generation_prompt": gen_prompt})
        yield {"type": "thinking", "data": {"phase": "generating", "message": "正在生成分析..."}}

        parts: list[str] = []
        final_result, gen_model = "success", "unknown"
        gen_log_data: dict = {}
        gen_log_error: str | None = None
        meta = StreamMetadata()
        try:
            async for chunk in chat_completion_stream(
                system_prompt=SYSTEM_PROMPT, user_message=gen_prompt, temperature=0.1, max_tokens=2048, metadata=meta
            ):
                parts.append(chunk)
                yield {"type": "delta", "data": {"text": chunk}}
            final_reply = "".join(parts).strip()
            if not final_reply:
                raise ValueError("Empty response from LLM")
            gen_log_data = {"reply": final_reply, "generation_usage": meta.usage}
        except Exception as gen_err:  # noqa: BLE001 — 已有内容则保留，否则给兜底文案
            final_reply = "".join(parts).strip()
            final_result = "generation_error"
            notice = STREAM_INTERRUPTED_MESSAGE if final_reply else GENERATION_FAILED
            final_reply += notice
            try:
                yield {"type": "delta", "data": {"text": notice}}
            except Exception:  # noqa: BLE001
                final_result = "client_disconnected"
            gen_log_data, gen_log_error = {"reply": final_reply}, str(gen_err)

        gen_model = meta.model or "unknown"
        state.trace_total_tokens += meta.usage.get("total_tokens", 0)
        # 回复一确定就同步构造快照（被取消也能在 finally 中保存）
        query_info = _query_info(state)
        state.reply = final_reply
        state.servants = []
        state.count = total_found
        state.query = query_info
        if save_enabled:
            try:
                pending_snapshot = _snapshot(state, final_reply, total_found, query_info)
            except Exception as build_err:  # noqa: BLE001
                log_trace_event_sync(state.trace_id, Phase.SESSION_SAVE_TURN_FAILED, {"error": f"build:{build_err}"})

        await log_trace_event(state.trace_id, Phase.GENERATION_OUTPUT, gen_log_data, error=gen_log_error)
        await _final_trace(state, gen_model, total_found, final_result)
        _remember_answer(state, final_result)
        yield state
    finally:
        if pending_snapshot is not None and session_store is not None:
            try:
                session_store.save_turn(pending_snapshot)
            except Exception as save_err:  # noqa: BLE001
                log_trace_event_sync(state.trace_id, Phase.SESSION_SAVE_TURN_FAILED, {"error": str(save_err)})
