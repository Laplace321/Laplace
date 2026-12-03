"""查询中间语言节点（ADR-037 / R5.6）：大模型写查询 → 程序校验并执行 → 交给生成或澄清。

替代旧链路的「路由大模型选 Skill + 填写内部枚举参数」与链路 B 的 atlas_index：
- 大模型只输出中文字段的 Query IR（结构化输出 + JSON Schema 词表约束）
- 「无法执行」时把中文原因交回大模型修正，最多 ``MAX_REPAIRS`` 次
- 「澄清」复用 clarify 节点（候选即选项，玩家选择后标签可直接回传）
- 「结果」「暂不支持」交给 generate 节点，用 IR 专用生成 Prompt 忠实转述
- 多轮：上一轮 IR 保存在 TurnSnapshot.query["query_ir"]，追问时在其基础上修改

本节点只做编排（L6），不解释数据：所有语义在 L3、所有查询在 L4（AGENTS.md §17）。
"""

from __future__ import annotations

import asyncio
import json
import re

from pydantic import ValidationError

from server.answer_cache import is_eligible
from server.gamedata.ir import (
    MemberCondition,
    class_vocabulary,
    effect_vocabulary,
    field_guide,
    parse_query,
    query_json_schema,
)
from server.gamedata.ir_exec import Outcome, QueryContext, run
from server.gamedata.runtime import get_query_context, userdata_import_enabled
from server.gamedata.selection import use_selections
from server.graph.decorators import with_trace
from server.graph.results import ExecutionResult
from server.graph.state import PipelineState
from server.llm import chat_completion
from server.logger import Phase, log_trace_event
from server.prompts import build_query_ir_prompt, build_query_ir_user_message, get_ir_generation_prompt
from server.userdata import session_box

EXEC_TIMEOUT_SECONDS = 40.0  # 单次计算的总等待上限（求解器自身另有 12 秒时间上限）

MAX_REPAIRS = 2
NOT_UNDERSTOOD = "我没能理解要查什么，可以换个说法，或者说得更具体一些吗？"


class IRResponse:
    """让 generate 节点使用 IR 专用生成 Prompt（与 ResponseSkill.build_prompt 同签名）。"""

    name = "respond_query_ir"

    def __init__(self, has_cards: bool = False) -> None:
        self.has_cards = has_cards

    def build_prompt(self, user_message: str, context_json: str) -> str:
        return get_ir_generation_prompt(user_message, context_json, has_cards=self.has_cards)


def _has_cards(display: dict | None) -> bool:
    """列表与对比的卡片已逐位展示结果，回答只写结论。

    单个从者详情的卡片默认折叠技能，回答仍完整列出（Laplace 2026-12-01 确认）。
    """
    return bool(
        display and display.get("类型") in ("从者列表", "从者对比", "礼装列表", "礼装对比") and display.get("项目")
    )


def _vocab(ctx: QueryContext) -> tuple[dict, str]:
    """JSON Schema 与规划 Prompt（两者使用同一份效果 / 职阶词表）。"""
    region = "CN" if "CN" in ctx.stores else next(iter(ctx.stores))
    store, naming = ctx.stores[region], ctx.namings[region]
    classes = {e.class_name for e in store.entities.values() if e.kind == "servant"}
    schema = query_json_schema(ctx.catalog, naming, classes, with_vocabulary=False)  # 词表已在 Prompt 中
    prompt = build_query_ir_prompt(field_guide(), effect_vocabulary(ctx.catalog), class_vocabulary(naming, classes))
    return schema, prompt


def _parse_json(content: str | dict) -> dict:
    """只做 JSON 解析；字段校验交给 ir_exec.run，以便把中文原因交回大模型修正。"""
    if isinstance(content, dict):
        return dict(content)
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("查询应为 JSON 对象")
    return data


def _prev_ir(state: PipelineState) -> dict | None:
    """上一轮查询：追问（MINOR / CORRECTION）时来自上一轮快照；判为新问题时仍提供分类前保留的上一轮查询，
    由规划器判断本轮是否在追问（「满树呢」「换成 5 宝呢」这类省略说法分类器常判为新问题）。"""
    prev = state.extras.get("prev_turn")
    query = getattr(prev, "query", None) or {}
    ir = query.get("query_ir") if isinstance(query, dict) else None
    if not isinstance(ir, dict):
        ir = state.extras.get("prev_query_ir")
    return ir if isinstance(ir, dict) else None


def _inherit_team_query(ir: dict, previous: dict | None, turn_type: str) -> dict:
    rec = ir.get("推荐")
    old = (previous or {}).get("推荐")
    if not isinstance(rec, dict) or not isinstance(old, dict) or old.get("目标") != "通关":
        return ir
    if rec.get("目标", "通关") != "通关" or rec.get("比较共享队伍羁绊"):
        return ir
    inherited_fields = ("成员条件", "玩家从者信息", "成员偏好")
    if not (rec.get("队伍范围") or any(key in rec or old.get(key) for key in inherited_fields)):
        return ir
    implicit_followup = any(key in rec for key in inherited_fields) and not (rec.get("关卡") or rec.get("活动"))
    if not rec.get("队伍范围") and not implicit_followup and turn_type not in ("MINOR", "CORRECTION"):
        return ir
    merged = {**old, **rec, "队伍范围": rec.get("队伍范围", "全关")}
    if "活动" in rec and "关卡" not in rec:
        merged.pop("关卡", None)
    if "关卡" in rec and "活动" not in rec:
        merged.pop("活动", None)
        merged.pop("关卡等级", None)
    if turn_type != "CORRECTION":
        for key in ("成员条件", "必须使用", "不使用"):
            if key in rec and isinstance(rec[key], list):
                merged[key] = [*(old.get(key) or []), *(v for v in rec[key] if v not in (old.get(key) or []))]
    params = ir.get("参数", {})
    if isinstance(params, dict):
        params = {**(previous.get("参数") or {}), **params}
    previous_phase = {"阶段": previous["阶段"]} if "阶段" in previous else {}
    return {**previous_phase, **ir, "推荐": merged, "参数": params, "独立公开查询": False}


def _preserve_named_team_member(ir: dict, question: str, ctx: QueryContext) -> dict:
    """For a named servant as the subject of a how-to-fight query, retain that servant."""
    from server.gamedata.store import normalize_alias

    rec = ir.get("推荐")
    if not isinstance(rec, dict) or rec.get("目标") != "通关":
        return ir
    match = re.fullmatch(
        r"(?:用)?([^，,。！？?]+?)\s*(?:怎么打|如何打|怎么配队打)[^，,。！？?]+[？?]?", question.strip()
    )
    if not match:
        return ir
    name = match[1].strip()
    key = normalize_alias(name)
    for region, store in ctx.stores.items():
        exact = {
            e.id
            for e in store.entities.values()
            if e.kind == "servant" and key in (normalize_alias(e.name_cn or ""), normalize_alias(e.name or ""))
        }
        hits = exact or {e.id for e in store.entities_by_alias(name) if e.kind == "servant"}
        if key and hits:
            required = rec.get("必须使用", [])
            from server.calc.farm_view import _team_servant_candidates
            from server.gamedata.query import NotFound

            if not isinstance(required, list) or name in required:
                break
            for existing in required:
                if not isinstance(existing, str):
                    continue
                try:
                    ids = {e.id for e in _team_servant_candidates(store, ctx.namings[region], existing)}
                except NotFound:
                    continue
                if ids and ids <= hits:
                    return ir
            return {**ir, "推荐": {**rec, "必须使用": [*required, name]}}
    return ir


def _team_evidence_problem(ir: dict, previous: dict | None, question: str) -> str | None:
    rec = ir.get("推荐")
    if not isinstance(rec, dict):
        return None
    old = (previous or {}).get("推荐") or {}
    for key in ("玩家从者信息", "成员偏好"):
        entries = rec.get(key)
        for item in entries if isinstance(entries, list) else []:
            if isinstance(item, dict) and item not in (old.get(key) or []):
                quote = item.get("原话")
                if not isinstance(quote, str) or not quote.strip() or quote not in question:
                    return f"「{key}」的原话须逐字引用玩家输入，或沿用上一轮已确认的信息"
    return None


def _team_conflict(ir: dict) -> Outcome | None:
    try:
        rec = parse_query(ir).recommend
    except ValidationError:
        return None  # 普通格式错误仍走校验修复流程
    if not rec or rec.goal != "通关" or not (rec.member_conditions or rec.team_scope):
        return None
    conditions = [*rec.member_conditions]
    for name in set(rec.must_use):
        if name.strip():
            conditions.append(MemberCondition(servant=name, minimum=rec.must_use.count(name)))
    conditions.extend(MemberCondition(servant=n, minimum=0, maximum=0) for n in rec.exclude if n.strip())
    for upper in conditions:
        if upper.maximum is None:
            continue
        minima: dict[str, int] = {}
        for lower in conditions:
            if upper.source not in ("全队", lower.source):
                continue
            if (upper.servant and upper.servant != lower.servant) or (upper.role and upper.role != lower.role):
                continue
            if upper.np_level is not None and lower.np_level != upper.np_level:
                continue
            minima[lower.source] = max(minima.get(lower.source, 0), lower.minimum)
        if max(minima.get("全队", 0), minima.get("自备", 0) + minima.get("好友助战", 0)) > upper.maximum:
            return Outcome(
                "澄清",
                {
                    "问题": f"关于{upper.source}的{upper.servant or upper.role}，数量要求有冲突。请确认要保留哪个条件？",
                    "候选": [],
                },
            )
    return None


def _thinking(state: PipelineState, phase: str, message: str) -> None:
    if state.extras.get("streaming"):
        state.pending_events.append({"type": "thinking", "data": {"phase": phase, "message": message}})


async def _execute(state: PipelineState, ctx: QueryContext, ir: dict) -> Outcome:
    box = session_box.get(state.session_id) if userdata_import_enabled() else None  # 支线功能，默认不用玩家数据
    try:  # 计算类问题绝不无限等待：求解器自带时间上限，这里再兜底一层
        reference = state.extras.get("prev_result_reference")
        rec = ir.get("推荐")
        outcome = _team_conflict(ir) if isinstance(rec, dict) else None
        if outcome is None:
            if isinstance(rec, dict) and rec.get("队伍范围") == "全关" and not rec.get("比较共享队伍羁绊"):
                if rec.get("关卡") or rec.get("活动"):
                    reference = None  # 按完整规划重新查询，不带旧关卡或首屏引用。
            kwargs = {"previous_result": reference} if reference else {}
            with use_selections(state.extras.get("confirmed_selections", ())):
                call = asyncio.to_thread(run, ir, ctx, box, **kwargs)
                outcome = await asyncio.wait_for(call, timeout=EXEC_TIMEOUT_SECONDS)
    except TimeoutError:
        outcome = Outcome("无法执行", {"原因": ["计算超时，没有算出结果；可以放宽条件（少指定几个从者或限制）后再问"]})
    return outcome


async def _plan(
    state: PipelineState, ctx: QueryContext, model: str | None = None
) -> tuple[dict | None, Outcome | None, list[str]]:
    """生成并执行 IR；返回 (最后一次 IR, 结果, 历次失败原因)。大模型调用失败时 IR 为 None。

    model：指定模型（评测对比用）；None 按提供商链默认顺序。
    """
    schema, system_prompt = _vocab(ctx)
    prev_ir = _prev_ir(state)
    problems: list[str] = []
    ir: dict | None = None
    outcome: Outcome | None = None
    for attempt in range(MAX_REPAIRS + 1):
        try:
            response = await chat_completion(
                system_prompt=system_prompt,
                user_message=build_query_ir_user_message(
                    state.user_message, prev_ir, problems or None, ir if problems else None
                ),
                model=model,
                temperature=0.0,
                json_mode=True,
                response_schema=lambda: schema,
                response_validator=_parse_json,
            )
        except Exception as exc:  # noqa: BLE001 — 所有提供商失败：交给上层降级
            problems = [f"大模型调用失败：{exc}"]
            break
        state.model_used = response.pop("_model", state.model_used)
        usage = response.pop("_usage", {}) or {}
        response_format = response.pop("_response_format", None)
        for key in ("_provider", "_attempts"):
            response.pop(key, None)
        state.trace_total_tokens += usage.get("total_tokens", 0)
        ir = _inherit_team_query(response, prev_ir, state.turn_type)
        ir = _preserve_named_team_member(ir, state.user_message, ctx)
        state.extras["ir_attempts"] = attempt + 1
        evidence_problem = _team_evidence_problem(ir, prev_ir, state.user_message)
        outcome = (
            Outcome("无法执行", {"原因": [evidence_problem]}) if evidence_problem else await _execute(state, ctx, ir)
        )
        await log_trace_event(
            state.trace_id,
            Phase.QUERY_IR_PLAN,
            {
                "attempt": attempt + 1,
                "model": state.model_used,
                "response_format": response_format,
                "ir": ir,
                "status": outcome.status,
                "reasons": outcome.body.get("原因"),
            },
        )
        if outcome.status != "无法执行":
            break
        problems = list(outcome.body.get("原因") or ["查询无法执行"])
    return ir, outcome, problems


@with_trace(Phase.NODE_QUERY_IR)
async def query_ir_node(state: PipelineState) -> PipelineState:
    _thinking(state, "routing", "正在理解你的问题...")
    ctx = get_query_context()
    if ctx is None:  # 事实库不可用：回到旧链路的兜底节点
        state.extras["bail_out"] = "routing_failed"
        state.extras["routing_error"] = "query_context_unavailable"
        state.metric_labels["error_reason"] = "query_context_unavailable"  # 缺事实库或 Buff 规则表：写入追踪，便于排查
        return state

    ir = state.extras.get("confirmed_query")
    if ir is None:
        prev = state.extras.get("prev_turn")
        if state.turn_type in ("MINOR", "CORRECTION") and prev and prev.query:
            state.extras["confirmed_selections"] = prev.query.get("confirmed_selections", ())
        ir, outcome, problems = await _plan(state, ctx)
    else:
        outcome = await _execute(state, ctx, ir)
        problems = outcome.body.get("原因", [])
        # 数据变化或重复解析同一歧义时结束本轮，避免把原选项再次交给玩家。
        if outcome.selection and any(
            choice[:2] == outcome.selection[:2] for choice in state.extras["confirmed_selections"]
        ):
            outcome = Outcome("澄清", {"问题": "刚才的选项已无法继续查询，请重新发起问题。", "候选": []})
    state.metric_labels["skill_names"] = "query_ir"
    state.extras["query_ir"] = ir
    state.skill_calls = []
    if outcome is not None and outcome.reference:
        state.extras["result_reference"] = outcome.reference
        if "bond_query" in outcome.reference:
            state.extras["query_ir"] = outcome.reference["bond_query"]
    if outcome is not None and outcome.display:
        state.extras["result_display"] = outcome.display
        rec = (ir or {}).get("推荐") or {}
        if outcome.display["类型"] == "共享队伍" and not rec.get("解释打法"):
            state.extras["direct_result_reply"] = outcome.display["结论"]
    if (
        state.extras.get("answer_cache_key")
        and not state.extras.get("confirmed_selections")
        and outcome is not None
        and outcome.status == "结果"
        and ir
    ):
        state.extras["cacheable_answer"] = state.classified_pipeline in ("A", "B") and is_eligible(
            ir, outcome.body, shared_summary=bool(state.extras.get("direct_result_reply"))
        )
    state.response_skill_name = IRResponse.name

    if ir is None:  # 所有提供商均失败：与旧路由失败同样降级
        state.extras["bail_out"] = "routing_failed"
        state.extras["routing_error"] = "；".join(problems)
        return state
    if outcome is None or outcome.status == "无法执行":
        state.metric_labels["error_reason"] = "query_ir_failed"
        await log_trace_event(state.trace_id, Phase.QUERY_IR_RESULT, {"status": "无法执行", "reasons": problems})
        state.extras["bail_out"] = "clarification"
        state.extras["routing_result"] = {
            "clarification": {"question": NOT_UNDERSTOOD, "options": [], "ambiguous_field": "", "type": "query_ir"}
        }
        return state

    await log_trace_event(state.trace_id, Phase.QUERY_IR_RESULT, {"status": outcome.status, "body": outcome.body})
    if outcome.status == "澄清":
        state.extras["bail_out"] = "clarification"
        options = [{"id": f"ir-{i}", "label": str(c)} for i, c in enumerate(outcome.body.get("候选", []))]
        if outcome.selection and state.session_id:
            target, name, choices = outcome.selection
            options = [{"id": f"pick-{state.trace_id}-{i}", "label": label} for i, (_, label) in enumerate(choices)]
            state.extras["selection_options"] = {
                option["id"]: (target, name, key) for option, (key, _) in zip(options, choices, strict=True)
            }
        state.extras["routing_result"] = {
            "clarification": {
                "question": outcome.body.get("问题", ""),
                "options": options,
                "ambiguous_field": "名称",
                "type": "query_ir",
            }
        }
        return state

    description = outcome.body.get("查询") or "已理解你的问题"
    _thinking(state, "routed", f"查询：{description}" if outcome.status == "结果" else "这个问题目前还查不了")
    total = outcome.body.get("总数", outcome.body.get("匹配队伍数"))
    state.extras["executor_result"] = ExecutionResult(
        servants=[],
        total_found=int(total) if isinstance(total, int) else 0,
        response_skill=IRResponse(has_cards=_has_cards(state.extras.get("result_display"))),
        custom_context=outcome.to_dict(),
    )
    return state
