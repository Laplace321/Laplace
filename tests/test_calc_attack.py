"""R6.3b：编队 Buff 归集 → 宝具伤害，对照 Chaldea 联动样本（battle_test.dart，只取输入与期望值）。

样本敌人为天属性术阶（无特性），Chaldea 固定随机数 0.9，对应本项目的最低值。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.calc.attack import EnemyTarget, SkillUse, buff_actions, fighter_from_spec, np_damage, prepare_attack
from server.gamedata.store import FactStore

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"
CASES = json.loads((ROOT / "tests" / "fixtures" / "damage_integration_chaldea.json").read_text(encoding="utf-8"))
SKY_CASTER = EnemyTarget("天属性术阶", "caster", "sky", frozenset(), (100000,))

needs_db = pytest.mark.skipif(not (REAL_DB.exists() and buff_actions()), reason="未构建本地事实库")


@pytest.fixture(scope="module")
def store():
    st = FactStore(REAL_DB)
    yield st
    st.close()


@needs_db
@pytest.mark.parametrize("case", CASES, ids=[c["名称"] for c in CASES])
def test_chaldea_integration(store, case):
    team = [fighter_from_spec(s) for s in case["编队"]]
    setup = prepare_attack(store, team, skills_used=[SkillUse(a, n) for a, n in case["技能"]])
    result = np_damage(store, setup, [SKY_CASTER])[0]
    assert result.low == case["期望"]


@needs_db
def test_conditional_buffs_are_not_applied(store):
    """缺陷类别：条件不满足的 Buff 被计入（如术阶阿尔托莉雅技能3对特定特性的效果、对魔力的特攻条件）。"""
    case = next(c for c in CASES if c["名称"] == "杨贵妃 + 双术阶阿尔托莉雅")
    team = [fighter_from_spec(s) for s in case["编队"]]
    setup = prepare_attack(store, team, skills_used=[SkillUse(a, n) for a, n in case["技能"]])
    r = np_damage(store, setup, [SKY_CASTER])[0]
    assert any("对方特性不符" in s for s in r.skipped)
    assert not any("特攻" in a and "阿尔托莉雅·卡斯特" in a for a in r.applied)


@needs_db
def test_caps_truncate_net_value(store):
    """缺陷类别：超过规则表上限仍按原值计算。卡色性能上限 +400%。"""
    case = next(c for c in CASES if c["名称"] == "阿国 + 双术阶斯卡蒂")
    team = [fighter_from_spec(s) for s in case["编队"]]
    uses = [SkillUse(a, n) for a, n in case["技能"]] * 5  # 同一技能重复 5 次，卡色性能远超上限
    setup = prepare_attack(store, team, skills_used=uses)
    r = np_damage(store, setup, [SKY_CASTER])[0]
    assert any("超过上限" in a for a in r.applied)


@needs_db
def test_kill_verdict(store):
    case = CASES[0]
    setup = prepare_attack(store, [fighter_from_spec(s) for s in case["编队"]], skills_used=[])
    weak = EnemyTarget("弱", "caster", "sky", frozenset(), (10000,))
    strong = EnemyTarget("强", "caster", "sky", frozenset(), (16000,))
    edge = EnemyTarget("边缘", "caster", "sky", frozenset(), (13500,))
    assert np_damage(store, setup, [weak])[0].verdict == "稳定击破"
    assert np_damage(store, setup, [strong])[0].verdict == "打不穿"
    assert np_damage(store, setup, [edge])[0].verdict.startswith("看随机数")


# ── 逐波视图（R6.3b-2）────────────────────────────────────

CN_DB = ROOT / "server" / "data" / "gamedata_CN.sqlite"
SKADI = "斯卡哈·斯卡蒂（术阶）"


@pytest.fixture(scope="module")
def cn_ctx():
    if not (CN_DB.exists() and REAL_DB.exists() and buff_actions()):
        pytest.skip("未构建本地事实库")
    from server.gamedata.runtime import get_query_context

    return get_query_context()


def test_wave_view_borrows_jp_enemies(cn_ctx):
    """缺陷类别：国服导出没有敌人明细时逐波结果为空却给出结论。"""
    from server.calc.damage_view import np_damage_view

    v = np_damage_view(
        cn_ctx.stores["CN"],
        cn_ctx.namings["CN"],
        servants=["千子村正", SKADI, SKADI],
        ces=["万华镜"],
        quest="冻土的试炼",
        enemy_store=cn_ctx.stores["JP"],
    )
    assert v["关卡"]["敌人数据"].startswith("取自日服")
    assert v["逐波结果"] and all(w["敌人"] for w in v["逐波结果"])
    for wave in v["逐波结果"]:
        for row in wave["敌人"]:
            assert row["结论"] in ("稳定击破", "看随机数（可能击破）", "打不穿", "未知血量")


def test_view_states_assumptions_and_skips(cn_ctx):
    """缺陷类别：养成假设与未计入的增益没有告诉玩家。"""
    from server.calc.damage_view import np_damage_view

    v = np_damage_view(
        cn_ctx.stores["CN"], cn_ctx.namings["CN"], servants=["千子村正", SKADI, SKADI], enemy_class="狂阶"
    )
    assert any("芙芙 +1000" in n for n in v["说明"])
    assert any("原初之卢恩" in s for s in v["未计入"])  # 斯卡蒂技能1只加绿卡，村正宝具为蓝卡
    assert any("冰冻暴风雪" in a for a in v["计入的增益"])


def test_class_advantage_changes_damage(cn_ctx):
    from server.calc.damage_view import np_damage_view

    st, nm = cn_ctx.stores["CN"], cn_ctx.namings["CN"]
    neutral = np_damage_view(st, nm, servants=["千子村正"])
    berserker = np_damage_view(st, nm, servants=["千子村正"], enemy_class="狂阶")
    low = lambda v: int(v["伤害"].split(" ~ ")[0].replace(",", ""))  # noqa: E731
    assert low(berserker) >= 2 * low(neutral) - 1
