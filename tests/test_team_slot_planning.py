"""QA-14: 规划与会话边界；队伍执行器另测。"""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from server import answer_cache
from server.gamedata.ir import MemberCondition, field_guide, parse_query
from server.gamedata.ir_exec import Outcome
from server.graph.state import PipelineState
from server.nodes import query_ir
from server.prompts import build_query_ir_prompt


def team(**rec):
    return {"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", **rec}}


BORROW = {"来源": "好友助战", "从者": "水梣", "最少": 1, "最多": 1}
OWN_SUPPORT = {"来源": "自备", "职责": "辅助"}


def test_original_question_has_executable_four_part_example():
    prompt = build_query_ir_prompt(field_guide(), [], [])
    example = prompt.split("没有水梣，借水梣，自出拐的阵容有哪些」→\n", 1)[1].splitlines()[0]
    rec = parse_query(json.loads(example)).recommend
    assert rec.team_scope == "全关"
    assert {(c.source, c.servant, c.role, c.minimum, c.maximum) for c in rec.member_conditions} == {
        ("好友助战", "水梣", None, 1, 1),
        ("自备", "水梣", None, 0, 0),
        ("全队", "水梣", None, 1, 1),
        ("自备", None, "辅助", 1, None),
    }


@pytest.mark.parametrize(
    "condition",
    [
        {},
        {"从者": "   "},
        {"职责": "好友"},
        {"从者": "梅林", "来源": "NPC"},
        {"职责": "辅助", "最少": -1},
        {"职责": "辅助", "最少": True},
        {"职责": "辅助", "最少": 2, "最多": 1},
    ],
)
def test_reject_invalid_condition(condition):
    with pytest.raises(ValidationError):
        MemberCondition.model_validate(condition)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope,turn", [("全关", "MINOR"), ("已展示", "MINOR"), ("全关", "CORRECTION"), ("已展示", "CORRECTION")]
)
async def test_plan_scope_inheritance_and_explicit_correction(monkeypatch, scope, turn):
    prev = team(关卡="术阶戴冠战最终本", 队伍范围="已展示", 成员条件=[BORROW], 不使用=["孔明"])
    prev["参数"] = {"区服": "日服"}
    reference = {
        "quest": 123,
        "phase": 1,
        "region": "JP",
        "matched": [1, 2],
        "shown": [1],
        "member_conditions": ["old"],
        "exclude": [42],
    }
    state = PipelineState(turn_type=turn, extras={"prev_query_ir": prev, "prev_result_reference": reference})
    plan = team(队伍范围=scope, 成员条件=[OWN_SUPPORT])
    switch_quest = (scope, turn) == ("全关", "CORRECTION")
    if switch_quest:
        plan["推荐"]["关卡"] = "狂阶柱子"
        plan["参数"] = {"区服": "国服"}
    planner = AsyncMock(return_value=plan)
    execute = Mock(return_value=Outcome("结果", {}))
    monkeypatch.setattr(query_ir, "_vocab", lambda _: ({}, ""))
    monkeypatch.setattr(query_ir, "chat_completion", planner)
    monkeypatch.setattr(query_ir, "run", execute)
    ir, outcome, _ = await query_ir._plan(state, None)
    assert outcome.status == "结果"
    assert ir["推荐"]["成员条件"] == ([BORROW, OWN_SUPPORT] if turn == "MINOR" else [OWN_SUPPORT])
    assert ir["推荐"]["不使用"] == ["孔明"]
    executed = execute.call_args.args[0]
    assert executed["参数"] == {"区服": "国服" if switch_quest else "日服"}
    assert executed["推荐"]["关卡"] == ("狂阶柱子" if switch_quest else "术阶戴冠战最终本")
    if scope == "已展示":
        ref = execute.call_args.kwargs["previous_result"]
        assert ref["shown"] == [1] and executed["推荐"]["队伍范围"] == "已展示"
    else:
        assert not execute.call_args.kwargs and executed["推荐"]["队伍范围"] == "全关"
    assert reference["member_conditions"] == ["old"]


def test_new_question_and_legacy_followup_unchanged():
    old = team(关卡="术阶戴冠战", 必须使用=["孔明"])
    assert query_ir._inherit_team_query(team(关卡="狂阶柱子", 成员条件=[BORROW]), old, "MAJOR") == team(
        关卡="狂阶柱子", 成员条件=[BORROW]
    )
    legacy = team(关卡="术阶戴冠战", 不使用=["梅林"])
    assert query_ir._inherit_team_query(legacy, old, "MINOR") is legacy


def test_contradiction_not_silently_overwritten():
    old = team(关卡="术阶戴冠战", 成员条件=[BORROW])
    new = team(不使用=["水梣"])
    merged = query_ir._inherit_team_query(new, old, "MINOR")
    assert query_ir._team_conflict(merged).status == "澄清"
    assert (
        query_ir._team_conflict(team(成员条件=[BORROW, {"来源": "自备", "从者": "水梣", "最少": 0, "最多": 0}])) is None
    )


def test_cache_boundary_and_role_version(monkeypatch):
    for rec in ({"成员条件": [BORROW]}, {"队伍范围": "已展示"}):
        assert not answer_cache.is_eligible({**team(**rec), "独立公开查询": True}, {}, shared_summary=True)
    monkeypatch.setattr(answer_cache, "query_data_files", lambda: [])
    old = answer_cache._data_version()
    monkeypatch.setattr(answer_cache, "_ANSWER_VERSION", "new-role-definition")
    assert old != answer_cache._data_version()
