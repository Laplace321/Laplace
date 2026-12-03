"""从推荐 IR 到卡片与追问引用：逐槽条件先于展示数量及羁绊比较。"""

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.calc import farm_view
from server.calc.team_slots import match_team_slots
from server.gamedata import chaldea_teams, ir_exec, share_link


def query(**rec):
    return {"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", **rec}}


@pytest.fixture
def context(monkeypatch):
    from server.calc import team_slots

    store, naming = object(), object()
    ctx = SimpleNamespace(stores={"CN": store}, namings={"CN": naming})

    def resolve_quest(store, name, phase, *a, **kw):
        other = name in (2, "另一关")
        return SimpleNamespace(id=2 if other else 1, name="另一关" if other else "测试关", war_name="测试"), phase or 1

    rows = [dict(team_no=n, likes=10 - n, dislikes=0, members=[2], ce_ids=[], share_data=str(n)) for n in range(1, 7)]
    monkeypatch.setattr(farm_view, "resolve_battle_quest", resolve_quest)
    monkeypatch.setattr(farm_view, "quest_waves", lambda *a: {})
    monkeypatch.setattr(farm_view, "quest_field_traits", lambda *a: frozenset())
    monkeypatch.setattr(ir_exec, "resolve_entity", lambda *a, **kw: SimpleNamespace(id=2))
    monkeypatch.setattr(chaldea_teams, "same_quest_ids", lambda *a: [1])
    monkeypatch.setattr(chaldea_teams, "lookup", lambda *a, **kw: rows.copy())
    monkeypatch.setattr(chaldea_teams, "scope", lambda: {"推荐来源": ["共享队伍", "预算", "现场模拟"]})
    monkeypatch.setattr(farm_view, "_precomputed_view", lambda *a: pytest.fail("条件未满足，不得回退"))
    monkeypatch.setattr(share_link, "decode_share_link", int)
    monkeypatch.setattr(share_link, "parse_share_team", lambda x: x)
    monkeypatch.setattr(share_link, "explain_share", lambda n, *a: {"单场羁绊": {"合计": n}})

    def match(team, constraints, st, nm, others):
        assert st is store and nm is naming
        assert constraints == [("好友助战", 2, None, 1, 1)]
        n = team["team_no"]
        return (None if n == 3 else n >= 4), [f"第 {n} 队借一位"]

    monkeypatch.setattr(team_slots, "match_team_slots", match)
    return ctx


COND = {"来源": "好友助战", "从者": "水梣", "最少": 1, "最多": 1}


def test_full_scope_filters_before_limit_and_bond(context):
    base = ir_exec.run(query(关卡="测试关"), context)
    assert len(base.reference["shown"]) == 3 < len(base.reference["matched"])
    result = ir_exec.run(query(队伍范围="全关", 成员条件=[COND]), context, previous_result=base.reference)
    assert result.body["未证实队伍数"] == 1
    assert result.reference["matched"] == base.reference["matched"][3:]
    assert result.display["推荐编队"][0]["匹配依据"] == ["第 4 队借一位"]
    best = ir_exec.run(query(比较共享队伍羁绊="全部匹配"), context, previous_result=result.reference)
    assert [p["匹配依据"] for p in best.body["推荐编队"]] == [["第 6 队借一位"]]
    assert best.reference["matched"] == result.reference["matched"]


def test_shown_scope_unknown_not_relaxed_and_conflict_clarified(context):
    base = ir_exec.run(query(关卡="测试关"), context)
    shown = ir_exec.run(query(队伍范围="已展示", 成员条件=[COND]), context, previous_result=base.reference)
    assert shown.body["推荐编队"] == [] and shown.reference["matched"] == []
    assert shown.body["未证实队伍数"] == 1 and "记录不足" in shown.body["结论"]
    limited = base.reference | {"shown": base.reference["shown"][:2]}
    empty = ir_exec.run(query(队伍范围="已展示", 成员条件=[COND]), context, previous_result=limited)
    assert empty.body["匹配队伍数"] == empty.body["未证实队伍数"] == 0
    contradiction = ir_exec.run(
        query(关卡="测试关", 成员条件=[COND, COND | {"来源": "全队", "最少": 0, "最多": 0}]), context
    )
    assert contradiction.status == "澄清"
    unsupported = ir_exec.run(query(关卡="测试关", 成员条件=[COND], 仅持有=True), context)
    assert unsupported.status == "暂不支持"


def test_full_scope_correction_does_not_reapply_previous_conditions(context):
    previous = ir_exec.run(query(关卡="测试关", 成员条件=[COND]), context)
    # 规划层已明确替换为不限成员；从全关重筛，不局限旧 matched / shown。
    corrected = ir_exec.run(query(队伍范围="全关", 成员条件=[]), context, previous_result=previous.reference)
    assert len(corrected.reference["matched"]) == 6 > len(previous.reference["matched"])
    other = ir_exec.run(query(队伍范围="全关", 关卡="另一关"), context, previous_result=previous.reference)
    assert other.reference["quest"] == 2 and len(other.reference["matched"]) == 6
    wrong_scope = ir_exec.run(query(队伍范围="已展示", 关卡="另一关"), context, previous_result=previous.reference)
    assert wrong_scope.status == "澄清" and "上一轮不同" in wrong_scope.body["问题"]


@pytest.mark.skipif(
    not all(
        (Path(__file__).resolve().parents[1] / "server/data" / f).exists()
        for f in ("shared_teams.sqlite", "gamedata_CN.sqlite", "gamedata_JP.sqlite")
    ),
    reason="未构建本地共享队伍包或事实库",
)
def test_recorded_caster_quest_followup():
    from server.gamedata.runtime import get_query_context

    ctx = get_query_context()
    base = ir_exec.run(query(关卡="术阶戴冠战最终本"), ctx)
    rows = chaldea_teams.lookup(base.reference["quest"])
    ids = {t["team_no"]: sha256(t["share_data"].encode()).hexdigest() for t in rows}
    rec = query(
        队伍范围="全关",
        成员条件=[
            COND,
            COND | {"来源": "自备", "最少": 0, "最多": 0},
            COND | {"来源": "全队"},
            {"来源": "自备", "职责": "辅助"},
        ],
    )
    result = ir_exec.run(rec, ctx, previous_result=base.reference)
    assert ids[96332] in result.reference["matched"] and ids[94255] not in result.reference["matched"]
    assert all(any("自备辅助" in line and "技能" in line for line in p["匹配依据"]) for p in result.body["推荐编队"])


def test_first_turn_bond_rank_reads_all_candidates_before_selecting_winner(context):
    result = ir_exec.run(query(关卡="测试关", 成员条件=[COND], 比较共享队伍羁绊="当前关卡"), context)
    assert result.status == "结果"
    assert result.body["匹配队伍数"] == 3
    assert result.body["未证实队伍数"] == 1
    assert result.body["推荐编队"][0]["单场羁绊"]["合计"] == 6
    assert len(result.reference["shown"]) == 1
    assert "当前关卡" in result.body["结论"]
    assert "上一轮" not in result.body["结论"]


def test_bond_rank_requires_exact_np_in_one_recorded_slot(context, monkeypatch):
    from server.calc import team_slots

    context.stores["CN"] = SimpleNamespace(entities={})
    slots = {
        1: [{"svtId": 2, "supportType": "friend", "tdLv": 2}],
        2: [{"svtId": 2, "supportType": "none", "tdLv": 1}],
        3: [{"svtId": 2, "supportType": "friend", "tdLv": 2}],
        4: [{"svtId": 2, "supportType": "friend"}],
        5: [{"svtId": 2, "supportType": "friend", "tdLv": 5}, {"svtId": 2, "supportType": "none", "tdLv": 2}],
        6: [{"svtId": 2, "supportType": "friend", "tdLv": 5}, {"svtId": 3, "supportType": "friend", "tdLv": 2}],
    }

    def decode(n):
        score = int(n)
        return {"team": {"onFieldSvts": slots[score]}, "score": score}

    monkeypatch.setattr(team_slots, "match_team_slots", match_team_slots)
    monkeypatch.setattr(team_slots, "decode_share_link", decode)
    monkeypatch.setattr(share_link, "decode_share_link", decode)
    monkeypatch.setattr(share_link, "explain_share", lambda data, *a: {"单场羁绊": {"合计": data["score"]}})

    for source, count, points in [("全队", 3, 5), ("好友助战", 2, 3), ("自备", 1, 5)]:
        result = ir_exec.run(
            query(
                关卡="测试关",
                成员条件=[{"来源": source, "从者": "水梣", "宝具等级": 2}],
                比较共享队伍羁绊="当前关卡",
            ),
            context,
        )
        assert result.body["匹配队伍数"] == count
        assert result.body["推荐编队"][0]["单场羁绊"]["合计"] == points
        assert any("（2宝）" in line for line in result.body["推荐编队"][0]["匹配依据"])


@pytest.mark.parametrize("scope", [None, "当前关卡"])
def test_first_turn_caster_bond_rank_uses_shared_quest(scope):
    from server.gamedata.runtime import get_query_context

    ctx = get_query_context()
    if ctx is None or not chaldea_teams.PACKAGE.is_file():
        pytest.skip("缺少本地事实库或共享队伍包")
    rec = {"目标": "羁绊最大", "关卡": "术阶戴冠战"}
    if scope:
        rec["比较共享队伍羁绊"] = scope
    result = ir_exec.run(query(**rec), ctx)
    assert result.status == "结果"
    assert result.display["类型"] == "共享队伍"
    assert result.reference["quest"] == 94151247
    assert result.body["推荐编队"]
    assert any("单场羁绊" in team for team in result.body["推荐编队"])
    assert "单场合计最高" in result.body["结论"]
