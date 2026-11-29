"""R6.1 羁绊计算与最大羁绊求解（ADR-038）。

场景 × 缺陷：
- 正例：两次取整顺序与整数运算、前排 / 助战 / 羁绊 15、礼装全队 / 自身、接收者特性、活动限定、助战数值、
  倍率上限、数据错误修正、所需场次；求解结果与穷举一致且满足 COST / 必选 / 唯一礼装约束
- 反例：浮点误差导致少 1；助战获得羁绊；普通礼装在助战位生效；受限礼装重复；超出 COST；
  已达上限的成员仍计羁绊；导入备份带出账号名等无关字段
"""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace

import pytest

from server.calc.bond import BondError, BondMember, BondRules, ce_bond_effects, runs_needed, team_bond
from server.calc.bond_solver import Box, SolverError, solve_max_bond
from server.gamedata.constants import GameConstants
from server.gamedata.content import ContentIngestResult
from server.gamedata.ingest import ingest_equips, ingest_servants
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store
from server.userdata import session_box
from server.userdata.chaldea_backup import BackupError, parse_chaldea_backup
from tests.test_gamedata_query_ir import _catalog

FSN = 2883
RULES = BondRules(
    frontline_self_rate=200,
    frontline_support_team_rate=40,
    bond15_team_rate=250,
    unique_groups={"肖像": frozenset({9400970, 9401060})},
    unique_ids=frozenset({9403520}),
    scope_fixes={9401060: "ptFull"},
)


def _svt(sid, no, cost, traits=(), name=None):
    return {
        "id": sid,
        "collectionNo": no,
        "type": "normal",
        "name": name or f"S{sid}",
        "className": "saber",
        "rarity": 5,
        "cost": cost,
        "traits": [{"id": t} for t in traits],
        "bondGrowth": [1000 * (i + 1) for i in range(15)],
        "skills": [],
        "noblePhantasms": [],
        "classPassive": [],
        "appendPassive": [],
    }


def _ce(cid, no, cost, target, svals, follower=None, functvals=()):
    func = {
        "funcId": 1,
        "funcType": "servantFriendshipUp",
        "funcTargetType": target,
        "funcTargetTeam": "player",
        "buffs": [],
        "svals": [svals],
        "functvals": [{"id": t} for t in functvals],
    }
    if follower:
        func["followerVals"] = [follower]
    return {
        "id": cid,
        "collectionNo": no,
        "type": "servantEquip",
        "name": f"CE{cid}",
        "rarity": 4,
        "cost": cost,
        "skills": [{"id": cid * 10, "num": 1, "priority": 1, "name": "k", "condLimitCount": 0, "functions": [func]}],
    }


SERVANTS = [_svt(1, 1, 16, (FSN,)), _svt(2, 2, 12), _svt(3, 3, 7), _svt(4, 4, 4), _svt(5, 5, 3), _svt(6, 6, 3)]
CES = [
    _ce(
        9403520,
        910,
        12,
        "ptFull",
        {"Individuality": 0, "RateCount": 50},
        follower={"Individuality": 0, "RateCount": 150},
    ),
    _ce(9400970, 99, 5, "ptFull", {"Individuality": 0, "AddCount": 50}),
    _ce(9401060, 108, 5, "self", {"Individuality": 0, "AddCount": 50}),  # 数据错误：应为全队
    _ce(9308100, 1973, 9, "ptFull", {"Individuality": 0, "RateCount": 100}, functvals=(FSN,)),
    _ce(9500000, 2052, 12, "ptFull", {"Individuality": 0, "RateCount": 200}),  # 通用可重复
    _ce(9600000, 1841, 12, "self", {"Individuality": 1000, "EventId": 777, "RateCount": 2000}),  # 活动限定自身
]
CN_NAMES = {1: "甲", 2: "乙", 3: "丙", 4: "丁", 5: "戊", 6: "己"}


@pytest.fixture
def store(tmp_path):
    data = ingest_servants(SERVANTS, cn_names_by_id=CN_NAMES)
    ingest_equips(CES, cn_names_by_id={c["id"]: f"礼装{c['collectionNo']}" for c in CES}, result=data)
    content = ContentIngestResult()
    content.constants = GameConstants(values={"MAX_FRIEND_SHIP_UP_RATIO": 5000}, user_levels={200: (40, 150)})
    path = tmp_path / "cn.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}), None, content)
    st = FactStore(path)
    yield st
    st.close()


# ── 单场羁绊 ──────────────────────────────────────────────


def test_formula_integer_rounding(store):
    # 815 × 1.2 用浮点会得到 977.999…，整数运算得 978
    team = team_bond(store, 815, [BondMember(0, 2)], rules=RULES)
    m = team.members[0]
    assert (m.first, m.second, m.bond) == (978, 978, 978)


def test_front_support_and_follower_values(store):
    members = [
        BondMember(0, 2, ce_id=9403520),  # 自有佩戴午茶：全队 +5%
        BondMember(2, None, support=True, ce_id=9403520),  # 助战佩戴：全队 +15%，前排助战 +4%
        BondMember(3, 3),
    ]
    team = team_bond(store, 1000, members, rules=RULES)
    front, back = team.members
    assert front.applied_rate == 50 + 150 + 40
    assert front.first == 1200 and front.second == 1200 * 1240 // 1000
    assert back.front_rate == 0 and back.bond == 1000 * 1240 // 1000
    assert len(team.members) == 2  # 助战不获得羁绊


def test_ordinary_ce_on_support_has_no_effect(store):
    team = team_bond(store, 1000, [BondMember(0, 2), BondMember(2, None, support=True, ce_id=9500000)], rules=RULES)
    assert team.members[0].applied_rate == 40


def test_target_trait_and_scope_fix(store):
    members = [BondMember(0, 1, ce_id=9308100), BondMember(1, 2, ce_id=9401060)]
    team = team_bond(store, 1000, members, rules=RULES)
    fsn, other = team.members
    assert fsn.applied_rate == 100 and other.applied_rate == 0  # 只对 FSN 特性生效
    assert fsn.add == 50 and other.add == 50  # 大流士三世修正为全队 +50


def test_event_and_wearer_conditions(store):
    members = [BondMember(0, 2, ce_id=9600000)]
    assert team_bond(store, 1000, members, rules=RULES).members[0].applied_rate == 0  # 非活动关卡不生效
    assert team_bond(store, 1000, members, event_id=777, rules=RULES).members[0].applied_rate == 0  # 佩戴者无从者特性
    effects = ce_bond_effects(store, 9600000, True, RULES)
    assert effects[0].wearer_trait == 1000 and effects[0].event_id == 777 and not effects[0].team


def test_cap_and_bond15_and_capped_member(store):
    members = [BondMember(0, 2, ce_id=9500000, bond_level=15), BondMember(1, 3, bond_capped=True, ce_id=9500000)]
    team = team_bond(store, 1000, members, rules=RULES)
    a, b = team.members
    assert a.applied_rate == 200 + 200 + 250
    assert b.bond == 0 and a.second == 1200 * 1650 // 1000  # 达上限的成员不获得羁绊但礼装仍生效


def test_cap_limits_total_rate(store):
    rules = RULES
    team = team_bond(store, 1000, [BondMember(0, 2, ce_id=9500000)] * 1, rules=rules)
    assert team.cap == 5000
    many = [BondMember(i, 2 + (i % 4), ce_id=9500000) for i in range(6)]
    big = team_bond(store, 1000, [m for m in many if m.position != 2], rules=rules)
    assert all(m.applied_rate <= big.cap for m in big.members)


def test_zero_base_bond_is_reported(store):
    with pytest.raises(BondError):
        team_bond(store, 0, [BondMember(0, 2)], rules=RULES)


def test_runs_needed():
    growth = tuple(1000 * (i + 1) for i in range(15))
    r = runs_needed(growth, 9, 10, 300)
    assert (r.points_needed, r.runs, r.runs_with_teapot, r.assumed_progress) == (1000, 4, 2, True)
    r = runs_needed(growth, 9, 10, 300, points_into_level=400)
    assert r.points_needed == 600 and r.runs == 2 and not r.assumed_progress
    with pytest.raises(BondError):
        runs_needed(growth, 10, 9, 300)


# ── 求解：与穷举一致 ─────────────────────────────────────────


def _brute_force(store, base, budget, required=(), servants=None, ces=None):
    """穷举所有编队（前排 0、1 + 后排 3、4、5；助战在 2）× 礼装 × 助战礼装。"""
    svt_ids = servants or [1, 2, 4, 5]  # 精简规模：穷举仍覆盖 COST、特性、唯一礼装与必选约束
    costs = {s["id"]: s["cost"] for s in SERVANTS}
    ce_costs = {c["id"]: c["cost"] for c in CES}
    free_ces = ces or [9400970, 9401060, 9308100, 9500000]
    best = -1
    slots = [0, 1, 3, 4, 5]
    for n in range(1, 6):
        for chosen in itertools.permutations(svt_ids, n):
            if not set(required) <= set(chosen):
                continue
            for ce_pick in itertools.product([None, *free_ces], repeat=n):
                picked = [c for c in ce_pick if c]
                if sum(1 for c in picked if c in RULES.unique_groups["肖像"]) > 1:
                    continue
                if any(picked.count(c) > 1 for c in (9403520, 9308100)):
                    continue
                cost = sum(costs[s] for s in chosen) + sum(ce_costs[c] for c in picked)
                if cost > budget:
                    continue
                for sup in (None, 9403520):
                    members = [BondMember(slots[i], s, ce_id=ce_pick[i]) for i, s in enumerate(chosen)]
                    members.append(BondMember(2, None, support=True, ce_id=sup))
                    total = sum(m.bond for m in team_bond(store, base, members, rules=RULES).members)
                    best = max(best, total)
    return best


@pytest.mark.parametrize("budget,required", [(40, ()), (25, ()), (45, (1,))])
def test_solver_matches_brute_force(store, budget, required):
    box = Box(servants=frozenset({1, 2, 4, 5}), ces={c: True for c in (9400970, 9401060, 9308100, 9500000)})
    result = solve_max_bond(store, 1000, budget=budget, required=required, rules=RULES, box=box)
    assert result.proven_optimal
    assert result.total == _brute_force(store, 1000, budget, required)
    assert result.cost_used <= budget
    own = [m for m in result.members if not m.support]
    assert set(required) <= {m.entity_id for m in own}
    portraits = [m.ce_id for m in own if m.ce_id in RULES.unique_groups["肖像"]]
    assert len(portraits) <= 1


def test_solver_respects_box(store):
    box = Box(servants=frozenset({4, 5}), ces={9400970: True}, bond_levels={5: 10}, bond_limits={5: 10})
    result = solve_max_bond(store, 1000, budget=40, box=box, rules=RULES)
    own = [m for m in result.members if not m.support]
    assert {m.entity_id for m in own} == {4}  # 5 已达羁绊上限，不再入选
    assert {m.ce_id for m in own} <= {9400970, None}
    # 玩家明确要求的从者即使不在导入数据中也会带上（与 Chaldea「固定成员不受筛选」一致）
    forced = solve_max_bond(store, 1000, budget=40, box=box, required=(1,), rules=RULES)
    assert 1 in {m.entity_id for m in forced.members}
    with pytest.raises(SolverError):
        solve_max_bond(store, 1000, budget=10, box=box, required=(1,), rules=RULES)  # COST 不够


# ── 导入 Chaldea 备份 ─────────────────────────────────────────


def _backup(**overrides):
    user = {
        "name": "我的账号",
        "servants": {
            "1": {"cur": {"favorite": True, "bondLimit": 15}, "bond": 12},
            "2": {"cur": {"favorite": False}, "bond": 5},
            "3": {"cur": {"favorite": True}, "bond": 10},
            "999": {"cur": {"favorite": True}, "bond": 1},
        },
        "craftEssences": {
            "99": {"status": 2, "limitCount": 4},
            "910": {"status": 1},
            "1973": {"status": 2, "limitCount": 0},
        },
        "items": {"1": 999},
    }
    user.update(overrides)
    return json.dumps({"version": 1, "curUserKey": 0, "users": [user]}, ensure_ascii=False)


def test_backup_extracts_only_holdings(store):
    box, summary = parse_chaldea_backup(_backup(), store)
    assert box.servants == {1, 3}
    assert box.ces == {9400970: True, 9308100: False}
    assert box.bond_levels == {1: 12, 3: 10} and box.bond_limits == {1: 15, 3: 10}
    assert box.capped(3) and not box.capped(1)
    assert summary.unmatched == 1
    assert "我的账号" not in repr(box)  # 账号名等无关字段不保留


@pytest.mark.parametrize("raw", ["not json", json.dumps({"users": []}), json.dumps({"users": [{"servants": {}}]})])
def test_backup_errors_are_chinese(store, raw):
    with pytest.raises(BackupError):
        parse_chaldea_backup(raw, store)


def test_session_box_isolated_and_clearable():
    box = Box(servants=frozenset({1}))
    session_box.put("s1", box)
    assert session_box.get("s1") is box and session_box.get("s2") is None
    assert session_box.clear("s1") and session_box.get("s1") is None


# ── 上传接口与会话使用 ─────────────────────────────────────────


def test_import_endpoint_respects_flag_and_session(store, monkeypatch):
    from fastapi.testclient import TestClient

    from server.gamedata.ir_exec import QueryContext
    from server.main import app

    client = TestClient(app)
    assert client.get("/api/userdata/chaldea/status").json() == {"enabled": False, "imported": False}
    assert client.post("/api/userdata/chaldea?session_id=s", content=_backup()).status_code == 404

    assert client.get("/api/userdata/chaldea/status").json()["enabled"] is False  # 支线默认关闭（ADR-038 修订）
    assert client.post("/api/userdata/chaldea?session_id=s", content=_backup()).status_code == 404
    monkeypatch.setenv("LAPLACE_USERDATA_IMPORT", "1")
    ctx = QueryContext({"CN": store}, _catalog())
    monkeypatch.setattr("server.gamedata.runtime.get_query_context", lambda: ctx)
    res = client.post("/api/userdata/chaldea?session_id=imp-1", content=_backup().encode("utf-8"))
    assert res.status_code == 200 and res.json()["ok"] and "持有从者 2 名" in res.json()["message"]
    assert client.get("/api/userdata/chaldea/status?session_id=imp-1").json()["imported"] is True
    bad = client.post("/api/userdata/chaldea?session_id=imp-1", content=b"oops")
    assert bad.status_code == 400 and "Chaldea" in bad.json()["message"]
    assert client.request("DELETE", "/api/userdata/chaldea?session_id=imp-1").json() == {"ok": True}
    assert session_box.get("imp-1") is None


@pytest.mark.asyncio
async def test_query_node_uses_session_box(store, monkeypatch):
    from unittest.mock import patch

    from server.gamedata.ir_exec import QueryContext
    from server.graph.state import PipelineState
    from server.nodes.query_ir import query_ir_node

    seen = {}

    def fake_run(ir, ctx, box=None):
        seen["box"] = box
        from server.gamedata.ir_exec import Outcome

        return Outcome("结果", {"总数": 0})

    async def planner(**_kwargs):
        return {"对象": "从者", "意图": "计数", "条件": {"属性": {"稀有度": 5}}, "_model": "m", "_usage": {}}

    monkeypatch.setenv("LAPLACE_USERDATA_IMPORT", "1")
    box = Box(servants=frozenset({1}))
    session_box.put("sess-box", box)
    ctx = QueryContext({"CN": store}, _catalog())
    with (
        patch("server.nodes.query_ir.get_query_context", return_value=ctx),
        patch("server.nodes.query_ir.chat_completion", side_effect=planner),
        patch("server.nodes.query_ir.run", side_effect=fake_run),
    ):
        await query_ir_node(PipelineState(user_message="x", trace_id="t", session_id="sess-box"))
    assert seen["box"] is box
    session_box.clear("sess-box")


@pytest.mark.asyncio
async def test_query_node_ignores_player_data_by_default(store, monkeypatch):
    """v1 只给最优解，不使用玩家数据（ADR-038 修订）：即使会话里存在数据也不读取。"""
    from unittest.mock import patch

    from server.gamedata.ir_exec import Outcome, QueryContext
    from server.graph.state import PipelineState
    from server.nodes.query_ir import query_ir_node

    monkeypatch.delenv("LAPLACE_USERDATA_IMPORT", raising=False)
    seen = {}

    def fake_run(ir, ctx, box=None):
        seen["box"] = box
        return Outcome("结果", {"总数": 0})

    async def planner(**_kwargs):
        return {"对象": "从者", "意图": "计数", "条件": {"属性": {"稀有度": 5}}, "_model": "m", "_usage": {}}

    session_box.put("sess-off", Box(servants=frozenset({1})))
    with (
        patch("server.nodes.query_ir.get_query_context", return_value=QueryContext({"CN": store}, _catalog())),
        patch("server.nodes.query_ir.chat_completion", side_effect=planner),
        patch("server.nodes.query_ir.run", side_effect=fake_run),
    ):
        await query_ir_node(PipelineState(user_message="x", trace_id="t", session_id="sess-off"))
    assert seen["box"] is None
    session_box.clear("sess-off")


def test_solver_reports_equivalent_substitutes(store):
    result = solve_max_bond(store, 1000, budget=40, rules=RULES)
    chosen = {m.entity_id for m in result.members if m.entity_id}
    for svt, subs in result.substitutes.items():
        assert svt in chosen and not set(subs) & chosen
        cost = store.detail(svt).cost
        assert all(store.detail(s).cost == cost for s in subs)  # 等价替换：同 COST


# ── 「A 且 B」条件（检查报告 = 秩序且善；日服 overWriteTvalsList，国服 script.overwriteTvals） ──

LAWFUL, GOOD, NEUTRAL = 300, 303, 301


def _and_ce(cid, where):
    ce = _ce(cid, 1, 12, "ptFull", {"Individuality": 0, "RateCount": 200})
    func = ce["skills"][0]["functions"][0]
    groups = [[{"id": LAWFUL, "name": "alignmentLawful"}, {"id": GOOD, "name": "alignmentGood"}]]
    if where == "jp":
        func["overWriteTvalsList"] = groups
    else:
        func["overWriteTvalsList"] = []
        func["script"] = {"overwriteTvals": groups}
    return ce


@pytest.mark.parametrize("where", ["jp", "cn"])
def test_and_condition_only_for_receivers_with_all_traits(tmp_path, where):
    servants = [
        _svt(1, 1, 5, (LAWFUL, GOOD)),  # 秩序·善：吃到
        _svt(2, 2, 5, (LAWFUL, NEUTRAL)),  # 秩序·中庸：只有一半特性，不能吃到
        _svt(3, 3, 5, (GOOD,)),
    ]
    data = ingest_servants(servants, cn_names_by_id={1: "甲", 2: "乙", 3: "丙"})
    ingest_equips([_and_ce(9407850, where)], cn_names_by_id={9407850: "检查报告"}, result=data)
    content = ContentIngestResult()
    content.constants = GameConstants(values={"MAX_FRIEND_SHIP_UP_RATIO": 5000}, user_levels={200: (40, 150)})
    path = tmp_path / f"{where}.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}), None, content)
    st = FactStore(path)
    try:
        members = [BondMember(0, 1, ce_id=9407850), BondMember(1, 2), BondMember(2, 3)]
        team = team_bond(st, 1000, members, rules=RULES)
        rates = {m.entity_id: m.applied_rate for m in team.members}
        assert rates == {1: 200, 2: 0, 3: 0}
        assert [f.target_groups for f, _ in st.facts_of_entity(9407850)] == [((LAWFUL, GOOD),)]
    finally:
        st.close()


# ── 求解器不能卡死（2026-11-30：「千子村正不带羁绊礼装，带上双C呆」线上必现卡死） ──


def test_duplicate_required_fails_fast_not_hangs(store):
    """同一从者在「必须使用」里出现两次曾让求解器永远凑不齐必选集合，把几千种组合全算一遍。"""
    import time

    box = Box(servants=frozenset({1, 2, 4, 5}), ces={c: True for c in (9400970, 9308100, 9500000)})
    t = time.monotonic()
    with pytest.raises(SolverError, match="只能带一名"):
        solve_max_bond(store, 1000, budget=40, required=(1, 1), rules=RULES, box=box)
    assert time.monotonic() - t < 1


def test_required_cost_over_budget_fails_fast(store):
    t = __import__("time").monotonic()
    with pytest.raises(SolverError, match="COST"):
        solve_max_bond(store, 1000, budget=20, required=(1, 2), rules=RULES)  # 16 + 12 > 20
    assert __import__("time").monotonic() - t < 1


def test_time_limit_is_respected(store):
    """时间上限用完：返回目前最好的队伍（未证明最优）或明确报错，绝不无限等待。"""
    import time

    t = time.monotonic()
    try:
        result = solve_max_bond(store, 1000, budget=40, rules=RULES, time_limit=0.0)
        assert not result.proven_optimal
    except SolverError as exc:
        assert "超时" in str(exc)
    assert time.monotonic() - t < 2


def test_no_ce_member_does_not_wear_bond_ce(store):
    box = Box(servants=frozenset({1, 2, 4, 5}), ces={c: True for c in (9400970, 9308100, 9500000)})
    free = solve_max_bond(store, 1000, budget=45, required=(1,), rules=RULES, box=box)
    held = solve_max_bond(store, 1000, budget=45, required=(1,), rules=RULES, box=box, no_ce=frozenset({1}))
    me = next(m for m in held.members if m.entity_id == 1)
    assert me.ce_id is None  # 1 号从者不带羁绊礼装
    assert held.total <= free.total  # 少一个礼装位，只会更低或相等
    with pytest.raises(SolverError):
        solve_max_bond(store, 1000, budget=45, required=(2,), rules=RULES, box=box, no_ce=frozenset({1}))  # 不在必选里


def test_tighter_upper_bound_keeps_optimum(store):
    """更紧的上界只能加速，不能改变最优值：带必选 / 不带礼装的结果仍与暴力枚举一致。"""
    box = Box(servants=frozenset({1, 2, 4, 5}), ces={c: True for c in (9400970, 9401060, 9308100, 9500000)})
    for required in ((), (1,), (1, 2)):
        r = solve_max_bond(store, 1000, budget=45, required=required, rules=RULES, box=box)
        assert r.proven_optimal and r.total == _brute_force(store, 1000, 45, required)


def test_max_bond_view_double_means_own_plus_support(store, monkeypatch):
    """「双C呆」= 自己带一名 + 借一名同样的助战：不再把重复名字交给求解器。"""
    from server.calc import bond_view

    seen = {}

    def fake_solve(_store, base, **kw):
        seen.update(kw)
        raise SolverError("stop")

    monkeypatch.setattr(bond_view, "solve_max_bond", fake_solve)
    monkeypatch.setattr(bond_view, "resolve_bond_quest", lambda *_a: (SimpleNamespace(id=1), 1, 1000))
    monkeypatch.setattr(bond_view, "quest_event_id", lambda *_a: 0)
    monkeypatch.setattr(
        bond_view, "resolve_entity", lambda _s, name, **_k: SimpleNamespace(id={"甲": 1, "乙": 2}[name])
    )
    with pytest.raises(Exception, match="stop"):
        bond_view.max_bond_view(store, None, quest_name="x", required=["甲", "乙", "乙"], no_bond_ce=["甲"])
    assert seen["required"] == (1, 2) and seen["no_ce"] == frozenset({1})
    with pytest.raises(Exception, match="助战只能借一名"):
        bond_view.max_bond_view(store, None, quest_name="x", required=["甲", "甲", "乙", "乙"])


def test_required_front_puts_required_servants_in_front(store):
    box = Box(servants=frozenset({1, 2, 4, 5}), ces={c: True for c in (9400970, 9308100, 9500000)})
    r = solve_max_bond(store, 1000, budget=60, required=(5, 4), rules=RULES, box=box, required_front=True)
    front = {m.position: m.entity_id for m in r.members if not m.support and m.position in (0, 1, 2)}
    assert {5, 4} <= set(front.values())  # 5、4 号从者都在前排（自有前排只有 2 个位置）
    anywhere = solve_max_bond(store, 1000, budget=60, required=(5, 4), rules=RULES, box=box)
    assert r.total <= anywhere.total  # 固定站位只会更低或相等
