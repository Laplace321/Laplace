"""R5.6 L6 接入查询中间语言（ADR-037）：从 handle_skill_mode 入口跑通新链路。

场景 × 缺陷：
- 正例：开关开启时数据问题走 query_ir；无法执行时带中文原因重试；澄清复用 clarify；暂不支持如实转述；
  多轮追问带上一轮查询；生成上下文保留「仅对某特性生效」
- 反例：开关关闭时行为不变；思考过程与上下文出现内部术语；所有大模型失败时卡死
"""

from __future__ import annotations

import json
import re
from unittest.mock import patch

import pytest

from server.edges import after_classify
from server.graph.session import TurnSnapshot
from server.graph.state import PipelineState
from tests.test_gamedata_query_ir import make_ir_context

INTERNAL = re.compile(r"\b(ptOne|ptOther|ptAll|partyOther|other_ally|all_allies|gainNp|upAtk|find_entities)\b")


@pytest.fixture
def ir_ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("LAPLACE_QUERY_PATH", "ir")
    ctx = make_ir_context(tmp_path)
    with patch("server.nodes.query_ir.get_query_context", return_value=ctx):
        yield ctx
    ctx.stores["CN"].close()


async def _classify_a(**_kwargs):
    return {"pipeline": "A", "confidence": 0.95, "_model": "cls", "_usage": {"total_tokens": 10}}


def _planner(*irs):
    """依次返回给定 IR 的假规划器，并记录每次收到的 user_message。"""
    calls: list[str] = []
    queue = list(irs)

    async def fake(**kwargs):
        calls.append(kwargs["user_message"])
        assert kwargs["json_mode"] is True and callable(kwargs["response_schema"])
        ir = queue.pop(0) if len(queue) > 1 else queue[0]
        return {**ir, "_model": "plan", "_usage": {"total_tokens": 30}}

    return fake, calls


def _generator():
    prompts: list[str] = []

    async def fake(**kwargs):
        prompts.append(kwargs["user_message"])
        return {"text": "好的", "_model": "gen", "_usage": {"total_tokens": 5}}

    return fake, prompts


async def _run(message, planner, generator, **kwargs):
    from server import pipeline

    with (
        patch("server.nodes.classify.chat_completion", side_effect=_classify_a),
        patch("server.nodes.query_ir.chat_completion", side_effect=planner),
        patch("server.nodes.generate.chat_completion", side_effect=generator),
    ):
        return await pipeline.handle_skill_mode(user_message=message, trace_id="t-ir", **kwargs)


# ── 开关 ─────────────────────────────────────────────────


def test_data_questions_route_to_query_ir():
    assert after_classify(PipelineState(classified_pipeline="A", classifier_confidence=0.9)) == "query_ir"
    assert after_classify(PipelineState(classified_pipeline="B", classifier_confidence=0.9)) == "query_ir"
    assert after_classify(PipelineState(classified_pipeline="C", classifier_confidence=0.9)) == "guide"
    low = PipelineState(classified_pipeline="A", classifier_confidence=0.3)
    assert after_classify(low) == "query_ir"  # 低置信度也交给规划器（旧链路的 agent 兜底已下线）


# ── 主路径 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_repair_loop_then_answer_with_conditions(ir_ctx):
    bad = {"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升", "受益者": "ptOther"}}}
    good = {"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升", "受益者": "其他队友"}}}
    planner, calls = _planner(bad, good)
    generator, prompts = _generator()
    resp = await _run("能给队友加攻的从者", planner, generator)

    assert len(calls) == 2 and "上次查询的问题" in calls[1] and "其他队友" in calls[1]
    assert resp.reply == "好的"
    assert resp.query["query_ir"] == good
    prompt = prompts[0]
    assert "仅对男性生效" in prompt and "女王梅芙（骑阶）" in prompt
    assert INTERNAL.search(prompt) is None


@pytest.mark.asyncio
async def test_ambiguous_name_becomes_clarification(ir_ctx):
    planner, _ = _planner({"对象": "从者", "意图": "详情", "名称": ["千子村正"]})
    generator, prompts = _generator()
    resp = await _run("介绍下千子村正", planner, generator)
    assert resp.query["mode"] == "clarification"
    opts = resp.query["clarification"]["options"]
    assert {o["label"] for o in opts} == {"千子村正（剑阶）", "千子村正（枪阶）"}
    # 缺陷（E2E 2026-11-29）：选项是纯字符串时前端按钮显示 undefined；id 为纯数字会误走旧链路直达
    assert all(isinstance(o, dict) and o["id"] and not str(o["id"]).isdigit() for o in opts)
    assert prompts == []  # 未调用生成


@pytest.mark.asyncio
async def test_unsupported_is_reported_not_invented(ir_ctx):
    ir = {"对象": "从者", "意图": "列表", "条件": {"效果": {"效果分组": "增伤", "受益者": {"从者": "千子村正"}}}}
    planner, _ = _planner(ir)
    generator, prompts = _generator()
    await _run("哪些从者能给千子村正增伤", planner, generator)
    assert "暂不支持" in prompts[0] and "按效果分组" in prompts[0]


@pytest.mark.asyncio
async def test_gives_up_after_repairs_and_asks_to_rephrase(ir_ctx):
    from server.nodes.query_ir import MAX_REPAIRS, NOT_UNDERSTOOD

    planner, calls = _planner({"对象": "从者", "意图": "列表"})  # 永远缺条件
    generator, prompts = _generator()
    resp = await _run("随便看看", planner, generator)
    assert len(calls) == MAX_REPAIRS + 1
    assert resp.query["mode"] == "clarification"
    assert resp.query["clarification"]["question"] == NOT_UNDERSTOOD
    assert prompts == []


@pytest.mark.asyncio
async def test_llm_outage_falls_back_like_routing_failure(ir_ctx):
    from server.nodes.query_ir import query_ir_node

    async def boom(**_kwargs):
        raise RuntimeError("all providers down")

    state = PipelineState(user_message="五星剑阶", trace_id="t-ir")
    with patch("server.nodes.query_ir.chat_completion", side_effect=boom):
        state = await query_ir_node(state)
    assert state.extras["bail_out"] == "routing_failed"


@pytest.mark.asyncio
async def test_missing_fact_store_falls_back(monkeypatch):
    from server.nodes.query_ir import query_ir_node

    with patch("server.nodes.query_ir.get_query_context", return_value=None):
        state = await query_ir_node(PipelineState(user_message="五星剑阶", trace_id="t-ir"))
    assert state.extras["bail_out"] == "routing_failed"


# ── 多轮与流式 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_follow_up_uses_previous_query(ir_ctx):
    from server.nodes.query_ir import query_ir_node

    prev_ir = {"对象": "从者", "意图": "列表", "条件": {"属性": {"职阶": "剑阶"}}}
    new_ir = {"对象": "从者", "意图": "列表", "条件": {"属性": {"职阶": "枪阶"}}}
    planner, calls = _planner(new_ir)
    state = PipelineState(user_message="那枪阶呢", trace_id="t-ir", turn_type="MINOR")
    state.extras["prev_turn"] = TurnSnapshot(session_id="s", query={"mode": "skill", "query_ir": prev_ir})
    with patch("server.nodes.query_ir.chat_completion", side_effect=planner):
        state = await query_ir_node(state)
    assert "上一轮查询" in calls[0] and json.dumps(prev_ir, ensure_ascii=False) in calls[0]
    assert state.extras["executor_result"].custom_context["总数"] == 1

    # 新话题（MAJOR）：上一轮查询仍作参考提供给规划器，并注明「若是新问题则忽略」
    # （E2E 2026-11-29：「满树呢」「换成 5 宝呢」常被分类器判为新问题，丢掉上一轮会让追问无法执行）
    planner, calls = _planner(new_ir)
    state = PipelineState(user_message="枪阶有哪些", trace_id="t-ir", turn_type="MAJOR")
    state.extras["prev_turn"] = TurnSnapshot(session_id="s", query={"query_ir": prev_ir})
    with patch("server.nodes.query_ir.chat_completion", side_effect=planner):
        await query_ir_node(state)
    assert "若是新问题则忽略它" in calls[0]


@pytest.mark.asyncio
async def test_streaming_thinking_steps_are_player_language(ir_ctx):
    from server.nodes.query_ir import query_ir_node

    planner, _ = _planner({"对象": "从者", "意图": "计数", "条件": {"效果": {"名称": "自充", "最小值": 40}}})
    state = PipelineState(user_message="自充40以上有多少", trace_id="t-ir")
    state.extras["streaming"] = True
    with patch("server.nodes.query_ir.chat_completion", side_effect=planner):
        state = await query_ir_node(state)
    messages = [e["data"]["message"] for e in state.pending_events if e["type"] == "thinking"]
    assert messages[0] == "正在理解你的问题..." and messages[1].startswith("查询：")
    assert all(INTERNAL.search(m) is None and "IR" not in m for m in messages)


@pytest.mark.asyncio
async def test_major_turn_still_offers_previous_query_from_classify(ir_ctx):
    """缺陷（E2E 2026-11-29）：「如果职阶星图满树呢」被判为新问题后会话被清空，规划器拿不到上一轮查询。"""
    prev_ir = {"对象": "从者", "意图": "计算", "计算": {"类型": "伤害", "从者": ["千子村正"], "敌人职阶": "剑阶"}}
    new_ir = {**prev_ir, "计算": {**prev_ir["计算"], "职阶星图满树": True}}
    planner, calls = _planner(new_ir)
    state = PipelineState(user_message="如果职阶星图满树呢", trace_id="t-ir", turn_type="MAJOR")
    state.extras["prev_query_ir"] = prev_ir  # classify 在清空会话前保留
    from server.nodes.query_ir import query_ir_node

    with patch("server.nodes.query_ir.chat_completion", side_effect=planner):
        await query_ir_node(state)
    assert json.dumps(prev_ir, ensure_ascii=False) in calls[0]


# ── L6：有卡片时回答只写结论（2026-12-01 多从者卡片复测） ─────


@pytest.mark.asyncio
async def test_card_results_ask_for_summary_not_repeated_list(ir_ctx):
    planner, _ = _planner({"对象": "从者", "意图": "对比", "名称": ["女王梅芙", "梅林"]})
    generator, prompts = _generator()
    resp = await _run("对比一下女王梅芙和梅林", planner, generator)
    assert resp.reply == "好的"
    assert "页面卡片" in prompts[0] and "不要" in prompts[0]


@pytest.mark.asyncio
async def test_list_cards_ask_for_summary(ir_ctx):
    planner, _ = _planner({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升"}}})
    generator, prompts = _generator()
    await _run("能加攻的从者", planner, generator)
    assert "页面卡片" in prompts[0]


@pytest.mark.asyncio
async def test_results_without_cards_keep_full_answer_rules(ir_ctx):
    """反例：计数没有卡片，生成规则不应要求「只做总结」。"""
    planner, _ = _planner({"对象": "从者", "意图": "计数", "条件": {"效果": {"名称": "攻击力提升"}}})
    generator, prompts = _generator()
    await _run("有几个从者能加攻", planner, generator)
    assert "页面卡片" not in prompts[0]


@pytest.mark.asyncio
async def test_compare_thinking_step_names_the_servants(ir_ctx):
    from server.nodes.query_ir import query_ir_node

    planner, _ = _planner({"对象": "从者", "意图": "对比", "名称": ["女王梅芙", "梅林"]})
    state = PipelineState(user_message="对比梅芙和梅林", trace_id="t-cmp")
    state.extras["streaming"] = True
    with patch("server.nodes.query_ir.chat_completion", side_effect=planner):
        state = await query_ir_node(state)
    messages = [e["data"]["message"] for e in state.pending_events if e["type"] == "thinking"]
    assert "查询：对比：女王梅芙（骑阶）、梅林（术阶）" in messages and "查询：已理解你的问题" not in messages
    assert state.extras["result_display"]["类型"] == "从者对比"
    assert state.extras["executor_result"].response_skill.has_cards


@pytest.mark.asyncio
async def test_single_servant_detail_keeps_full_answer(ir_ctx):
    """反例：详情卡片默认折叠技能，回答仍完整列出（Laplace 2026-12-01 确认）。"""
    planner, _ = _planner({"对象": "从者", "意图": "详情", "名称": ["梅林"]})
    generator, prompts = _generator()
    await _run("梅林的技能", planner, generator)
    assert "页面卡片" not in prompts[0]
