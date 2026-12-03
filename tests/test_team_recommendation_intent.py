"""Regression tests for preserving the player's lineup intent."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.calc.team_preferences import assess_team
from server.gamedata.ir import MemberPreference, PlayerServant
from server.gamedata.ir_exec import run
from server.gamedata.runtime import get_query_context
from server.graph.state import PipelineState
from server.nodes import query_ir


def team(**rec):
    return {"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", **rec}}


@pytest.fixture
def ctx():
    context = get_query_context()
    if context is None:
        pytest.skip("缺少事实库")
    return context


@pytest.mark.asyncio
async def test_named_servant_survives_schema_repair(ctx, monkeypatch):
    planner = AsyncMock(
        side_effect=[
            {"object": "从者", "intent": "recommend", "recommend": {"关卡": "术阶戴冠战"}},
            team(关卡="术阶戴冠战"),
        ]
    )
    monkeypatch.setattr(query_ir, "chat_completion", planner)
    state = PipelineState(user_message="出云阿国怎么打术阶戴冠战")
    ir, outcome, _ = await query_ir._plan(state, ctx)
    assert planner.await_count == 2
    assert ir["推荐"]["必须使用"] == ["出云阿国"]
    assert outcome.status == "结果"
    assert "出云阿国" in outcome.body["结论"]
    assert outcome.body["推荐编队"] == []


def test_lineup_preferences_leave_other_members_available(ctx):
    players = [
        {"从者": "水梣", "持有状态": "持有", "宝具等级": 2, "原话": "二宝水梣"},
        {"从者": "卡斯特", "持有状态": "持有", "羁绊等级": 15, "原话": "15羁绊的卡斯特"},
        {"从者": "梅林", "持有状态": "持有", "原话": "梅林"},
        {"从者": "孔明", "持有状态": "持有", "原话": "孔明"},
    ]
    preferences = [
        {"从者": p["从者"], "来源": "自备", "方向": direction, "原话": p["原话"]}
        for p, direction in zip(players[:2], ("优先使用", "尽量回避"), strict=True)
    ]
    opening = team(关卡="戴冠战", 玩家从者信息=players, 成员偏好=preferences)
    outcome = run(opening, ctx)
    assert outcome.status == "结果"
    assert outcome.body["匹配队伍数"] == 30
    plans = outcome.body["推荐编队"]
    assert all(any("满足优先使用" in n and "雨之魔女" in n for n in p["匹配依据"]) for p in plans)
    assert any("玩家2宝" in n or "宝具等级未记录" in n for n in plans[0]["匹配依据"])
    required = run(team(关卡="术阶戴冠战", 必须使用=["孔明"]), ctx)
    assert 0 < required.body["匹配队伍数"] < 30

    updated = query_ir._inherit_team_query(team(成员偏好=preferences[:1]), opening, "CORRECTION")["推荐"]
    assert len(updated["成员偏好"]) == 1
    assert updated["玩家从者信息"] == players and updated["关卡"] == "戴冠战"


def test_sources_ownership_and_np_evidence():
    player = PlayerServant(从者="主手", 持有状态="持有", 宝具等级=2, 原话="二宝主手")
    preference = MemberPreference(从者="术呆", 来源="自备", 方向="尽量回避", 原话="术呆满绊")
    entities = {
        1: SimpleNamespace(name_cn="主手", kind="servant", class_name="caster", rarity=5),
        2: SimpleNamespace(name_cn="术呆", kind="servant", class_name="caster", rarity=5),
        3: SimpleNamespace(name_cn="低星从者", kind="servant", class_name="caster", rarity=2),
    }
    store = SimpleNamespace(entities=entities)
    naming = SimpleNamespace(class_name=lambda _: "术阶")

    def assess(level, castoria, owned_only=False):
        roster = [
            {"svtId": 1, "supportType": "none", "tdLv": level},
            {"svtId": 2, "supportType": castoria},
            {"svtId": 3, "supportType": "none"},
        ]
        return assess_team({"team": {"onFieldSvts": roster}}, {1: player}, [(2, preference)], owned_only, store, naming)

    valid, best, notes = assess(2, "friend")
    assert valid and any("满足回避偏好" in n for n in notes)
    assert any("样本2宝，玩家2宝" in n and "待验证" in n for n in notes)
    assert any("低星从者" in n for n in notes)
    assert best < assess(5, "friend")[1]
    assert best < assess(2, "none")[1]
    assert "未记录" in " ".join(assess(None, "friend")[2])
    assert assess(2, "friend", owned_only=True)[0] is False


@pytest.mark.asyncio
async def test_max_bond_wording_cannot_turn_into_priority(ctx, monkeypatch):
    question = "我有 二宝水梣、15 羁绊术呆、还有梅林和孔明，怎么打戴冠战。"
    rec = team(
        关卡="戴冠战",
        玩家从者信息=[
            {"从者": "水梣", "持有状态": "持有", "宝具等级": 2, "原话": "二宝水梣"},
            {"从者": "术呆", "持有状态": "持有", "羁绊等级": 15, "原话": "15 羁绊术呆"},
            {"从者": "梅林", "持有状态": "持有", "原话": "梅林"},
            {"从者": "孔明", "持有状态": "持有", "原话": "孔明"},
        ],
        成员偏好=[
            {"从者": "水梣", "来源": "自备", "方向": "优先使用", "原话": "二宝水梣"},
            {"从者": "术呆", "来源": "自备", "方向": "优先使用", "原话": "15 羁绊术呆"},
        ],
    )
    planner = AsyncMock(side_effect=[{"object": "从者", "intent": "推荐"}, rec])
    monkeypatch.setattr(query_ir, "chat_completion", planner)
    _, outcome, _ = await query_ir._plan(PipelineState(user_message=question), ctx)
    assert planner.await_count == 2
    assert outcome.status == "结果"
    plans = outcome.body["推荐编队"]
    assert len(plans) == 3
    for plan in plans:
        notes = plan["匹配依据"]
        assert any("满足优先使用" in n and "雨之魔女" in n for n in notes)
        assert any("满足回避偏好" in n and "卡斯特" in n for n in notes)


def test_max_bond_default_and_explicit_override():
    from server.calc.team_preferences import apply_max_bond_defaults

    player = PlayerServant(从者="术呆", 持有状态="持有", 羁绊等级=15, 原话="术呆满绊")
    explicit = MemberPreference(从者="术呆", 来源="自备", 方向="优先使用", 原话="满绊也还是想用术呆")
    borrow = MemberPreference(从者="术呆", 来源="好友助战", 方向="优先使用", 原话="想借术呆")
    players = {1: player}
    defaults = apply_max_bond_defaults(players, [(1, borrow)], set(), [])
    assert defaults[0] == (1, borrow)
    assert defaults[1][1].source == "自备" and defaults[1][1].direction == "尽量回避"
    assert apply_max_bond_defaults(players, [(1, explicit)], set(), []) == [(1, explicit)]
    assert apply_max_bond_defaults(players, [], set(), [("自备", 1, None, 1, None)]) == []
    assert apply_max_bond_defaults(players, [], {1}, []) == []


@pytest.mark.parametrize(
    ("source", "level", "expected"),
    [("none", 2, True), ("none", 1, True), ("none", 5, False), ("none", None, None), ("friend", 2, False)],
)
def test_bond_rank_filters_recorded_self_np(source, level, expected):
    from server.calc.team_slots import match_team_slots

    data = {"team": {"onFieldSvts": [{"svtId": 1, "supportType": source, "tdLv": level}]}}
    result, _ = match_team_slots(data, [("自备", 1, None, 1, None, 1, 2)], SimpleNamespace(entities={}), None)
    assert result is expected
