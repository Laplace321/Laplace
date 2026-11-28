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
