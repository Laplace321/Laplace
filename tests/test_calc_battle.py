"""R6.3e 多回合模拟：对照 Chaldea 整场测试（battle_test.dart，只取编队、操作与期望值），并检验 3T 搜索。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.calc.attack import Fighter
from server.calc.battle import Simulator, TurnPlan, replay
from server.calc.damage_view import quest_waves
from server.calc.farm_view import start_np

ROOT = Path(__file__).resolve().parents[1]
JP_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"
CN_DB = ROOT / "server" / "data" / "gamedata_CN.sqlite"


@pytest.fixture(scope="module")
def jp():
    from server.gamedata.store import FactStore

    if not JP_DB.exists():
        pytest.skip("未构建本地事实库")
    st = FactStore(JP_DB)
    if st.snapshot().get("parser_version", "") < "2026.11.29-r6f":
        pytest.skip("本地事实库需按 r6f 重建")
    yield st
    st.close()


def _waves(st):
    w = quest_waves(st, 93000406, 3)  # 王室の狩場：第 1 波 2 号位为天属性术阶
    return [w[k] for k in sorted(w)]


def _castoria(pos, ranks=(None, None, None)):
    return Fighter(pos, 504500, level=90, skill_ranks=ranks, np_rank=1 if ranks[0] else None)


def test_yang_guifei_refund_matches_chaldea(jp):
    """单体宝具击杀后 NP：Chaldea 期望 3227（第 2 Hit 击杀，3 Hit 过量）。"""
    yuyu = Fighter(0, 2500400, level=90, atk_fou=1000, skill_ranks=(2, 1, 1), np_level=5, np_rank=1)
    sim = Simulator(jp, [yuyu, _castoria(1, (1, 1, 1)), _castoria(2, (1, 1, 1))], _waves(jp), start_np={0: 10000})
    skills = tuple(("svt", (p, n), 0) for p in (1, 2) for n in (1, 2, 3))
    logs, state = replay(sim, [TurnPlan(skills=skills, nps=(0,), target=1)])
    assert logs[0].nps[0].damages[0][3] is True
    assert state.units[0].np == 3227


def test_kama_aoe_damage_matches_chaldea(jp):
    """全体宝具对每个敌人的伤害：Chaldea 期望 82618。NP 回收因 Chaldea 测试的关卡数据版本不同（第 2 波敌人编号不一致）不作断言。"""
    kama = Fighter(
        0, 1101100, level=120, atk_fou=2000, np_level=5, append_levels=(10, 10, 10, 0, 0), ce_id=9401850, ce_level=100
    )
    sim = Simulator(jp, [kama, _castoria(1), _castoria(2)], _waves(jp), start_np={0: start_np(jp, kama)})
    assert sim.start_np[0] == 7000  # 礼装满破 50% + 魔力装填 20%
    skills = (("svt", (0, 1), None), ("svt", (1, 2), 0), ("svt", (1, 3), 0), ("svt", (2, 2), 0), ("svt", (2, 3), 0))
    logs, state = replay(sim, [TurnPlan(skills=skills, nps=(0,), target=1)])
    assert [d for _, d, _, _ in logs[0].nps[0].damages] == [82618, 82618, 82618]
    assert logs[0].cleared
    assert state.units[0].np == logs[0].np_after[0] + 380  # 回合末「自我回复（魔力）」+3.8%


def test_ce_event_slot_does_not_hide_main_effect(jp):
    """缺陷类别：礼装带活动加成技能槽时只取到活动槽，主效果（NP 获取 +30%）丢失。"""
    from server.calc.attack import ce_variants

    names = {v.id for v in ce_variants(jp, 9401850, True)}
    assert 990521 in names  # 满破主效果


@pytest.mark.skipif(not CN_DB.exists(), reason="未构建本地事实库")
def test_three_turn_search_finds_plan_and_reports_failure():
    from server.calc.farm_view import farm_view
    from server.gamedata.runtime import get_query_context

    ctx = get_query_context()
    st, nm = ctx.stores["CN"], ctx.namings["CN"]
    team = ["千子村正", "术呆", "术呆", "梅林"]
    ok = farm_view(
        st,
        nm,
        servants=team,
        ces=["黑杯"],
        quest="王室的狩猎场",
        mystic_code="魔术礼装·迦勒底战斗服",
        enemy_store=ctx.stores["JP"],
    )
    assert ok["结论"].startswith("可以稳定 3T")
    assert [t["本回合"] for t in ok["每回合"]] == ["清场"] * 3
    assert ok["关卡"]["敌人数据"].startswith("取自日服")
    bad = farm_view(
        st,
        nm,
        servants=team,
        ces=["黑杯"],
        quest="大堡礁之卵",
        mystic_code="魔术礼装·迦勒底战斗服",
        enemy_store=ctx.stores["JP"],
    )
    assert bad["结论"].startswith("无法 3T") and "时间上限" not in bad["结论"]
