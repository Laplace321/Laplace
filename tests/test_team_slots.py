"""QA-14：同槽计数、实际辅助出手与不确定证据。"""

from dataclasses import replace
from pathlib import Path

import pytest

from server.calc.team_slots import match_team_slots
from server.gamedata.model import FuncFact
from server.gamedata.share_link import encode_share_data
from server.gamedata.targets import target_spec


def member(eid, origin):
    return {"svtId": eid, "supportType": origin, "skillIds": [123], "tdId": 456}


def skill(actor=0, target=1):
    return {"type": "skill", "skill": 0, "svt": actor, "options": {"playerTarget": target}}


def record(field, *actions):
    return {"team": {"onFieldSvts": field}, "actions": list(actions)}


class Store:
    entities = {}
    variants = {(10, "active", 123): True, (10, "np", 456): True}

    def __init__(self, target="ptOne", tag="gainNp", **changes):
        self.fact = FuncFact(
            10,
            "active",
            123,
            0,
            1,
            "gainNp",
            target_spec(target),
            "all",
            True,
            None,
            (),
            (),
            ((100,),),
            svals_raw=(({"Value": 100, "Rate": 1000},),),
        )
        self.tag = tag
        self.fact = replace(self.fact, **changes)

    def facts_of_entity(self, eid):
        return [(self.fact, {self.tag}), (replace(self.fact, source="np", owner_id=456), {self.tag})]


OWN_SUPPORT = [("自备", 10, "辅助", 1, None)]
PAIR = [member(10, "none"), member(20, "friend")]


@pytest.mark.parametrize(
    "origin, low, high, expected",
    [
        ("none", 1, 1, True),
        ("friend", 1, 1, False),
        ("npc", 0, 0, True),
        ("other", 0, 0, None),
        (None, 1, None, None),
        (None, 0, 1, True),
    ],
)
def test_source_intervals(origin, low, high, expected):
    m = member(10, origin)
    if origin is None:
        del m["supportType"]
    data = record([m, member(10, "friend")])
    assert match_team_slots(data, [("自备", 10, None, low, high)], Store(), None)[0] is expected
    assert match_team_slots(data, [("全队", 10, None, 2, 2)], Store(), None)[0] is True
    expected_friend = True if origin == "friend" else False if origin in ("npc", "none") else None
    assert match_team_slots(data, [("好友助战", 10, None, 2, 2)], Store(), None)[0] is expected_friend


@pytest.mark.parametrize(
    "target, selected, expected",
    [
        ("ptOne", 1, True),
        ("ptOne", 0, False),
        ("ptOne", None, None),
        ("ptOne", 2, None),
        ("ptOne", -1, None),
        ("ptOne", "1", None),
        ("ptOneOther", 1, False),
        ("ptOneOther", 0, True),
        ("self", 1, False),
        ("ptAll", None, True),
        ("enemyAll", 1, False),
        ("ptRandom", 1, None),
    ],
)
def test_actual_recipient(target, selected, expected):
    result, evidence = match_team_slots(record(PAIR, skill(target=selected)), OWN_SUPPORT, Store(target), None)
    assert result is expected
    if result:
        assert "自备辅助：第1位" in evidence[0] and "技能1为第2位" in evidence[0]


def test_np_used_not_just_owned():
    def card(np):
        return {"type": "attack", "attacks": [{"svt": 0, "isTD": np}]}

    def match(act):
        return match_team_slots(record(PAIR, act), OWN_SUPPORT, Store("ptOther"), None)

    assert match(card(False)) == (False, [])
    assert "宝具为第2位" in match(card(True))[1][0]
    assert match_team_slots(record(PAIR), OWN_SUPPORT, Store(), None) == (None, [])


def test_conditional_survival_and_wrong_slot_are_not_proof():
    data = record(PAIR, skill())
    assert match_team_slots(data, OWN_SUPPORT, Store(tag="gainHp"), None)[0] is False
    assert match_team_slots(data, OWN_SUPPORT, Store(target_groups=((1, 2),)), None)[0] is None
    assert match_team_slots(data, [("好友助战", 20, "辅助", 1, None)], Store(), None)[0] is False
    data["team"]["onFieldSvts"] = [member(10, "future"), member(20, "friend")]
    assert match_team_slots(data, OWN_SUPPORT + [("全队", 30, None, 1, None)], Store(), None)[0] is False


def test_real_team_snapshots():
    # 仅冻结样本中与条件有关的槽、技能与换人操作，不依赖共享队伍排名／收集数量。
    from server.gamedata.store import FactStore

    db = Path(__file__).resolve().parents[1] / "server/data/gamedata_CN.sqlite"
    if not db.exists():
        pytest.skip("未构建国服事实库")
    store = FactStore(db)
    witch = 505300
    constraints = [
        ("好友助战", witch, None, 1, 1),
        ("自备", witch, None, 0, 0),
        ("全队", witch, None, 1, 1),
        ("自备", None, "辅助", 3, None),
    ]
    double = record([member(witch, "none"), member(witch, "friend"), member(503300, "none")])  # 94255
    assert match_team_slots(double, constraints, store, None)[0] is False
    data = record(
        [
            member(witch, "friend"),
            dict(member(500700, "none"), skillIds=[4550]),
            dict(member(501900, "none"), skillIds=[2525650]),
        ],
        skill(1, 0),
        {"type": "skill", "skill": 2},
        skill(1, 2),
        skill(2, 0),
    )  # 96332
    data["team"].update(
        backupSvts=[None, None, dict(member(500800, "none"), skillIds=[321550])], mysticCode={"mysticCodeId": 210}
    )
    data["delegate"] = {"replaceMemberIndexes": [[1, 2]]}
    result, evidence = match_team_slots({"share_data": encode_share_data(data)}, constraints, store, None)
    assert result is True
    for name in ("莎士比亚", "诸葛孔明", "梅林"):
        assert any(name in line and "技能1为" in line for line in evidence)


@pytest.mark.parametrize(
    ("levels", "source", "expected"),
    [
        ((2, 5), "全队", True),
        ((2, 5), "好友助战", False),
        ((5, 2), "好友助战", True),
        ((5, 5), "全队", False),
        ((5, None), "好友助战", None),
        ((None, 2), "自备", None),
        ((1, 5), "全队", False),
    ],
)
def test_np_and_source_match_the_same_slot(levels, source, expected):
    own, friend = (member(10, "none"), member(10, "friend"))
    data = record([own | {"tdLv": levels[0]}, friend | {"tdLv": levels[1]}])
    matched, evidence = match_team_slots(data, [(source, 10, None, 1, None, 2, 2)], Store(), None)
    assert matched is expected
    if expected:
        assert any("2宝" in line for line in evidence)
