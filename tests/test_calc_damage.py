"""R6.3 伤害公式（ADR-034）：以 Chaldea 测试样本为黄金样本逐条核对，并检验乘区性质。

缺陷导向：参数基数换算错误（曾把宝具威力 950 当成 −5%）、双精度与游戏单精度末位不一致、
同乘区误相乘 / 异乘区误相加、宝具误吃首卡 / 卡位 / 红链、下限不截断。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.calc.damage import BUSTER, EXTRA, DamageInput, calculate_damage, f32

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "damage_golden_chaldea.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", GOLDEN, ids=[f"{c['分组'][:10]}·{c['名称'][:24]}" for c in GOLDEN])
def test_matches_chaldea(case):
    assert calculate_damage(DamageInput(**case["参数"])).total == case["期望"]


BASE = DamageInput(attack=10000, is_np=True, np_rate=4000, card_type=BUSTER, random=1000)


def test_same_bucket_adds_and_buckets_multiply():
    a = calculate_damage(BASE).raw
    # A 区内相加：卡色 +20% 与 +30% 等于 +50%
    assert calculate_damage(DamageInput(**{**BASE.__dict__, "card_up": 500})).raw == pytest.approx(a * 1.5, rel=1e-6)
    # 不同乘区相乘：卡色 +50% 与攻击 +50% 为 ×2.25，而非 ×2.0
    both = calculate_damage(DamageInput(**{**BASE.__dict__, "card_up": 500, "atk_up": 500})).raw
    assert both == pytest.approx(a * 2.25, rel=1e-6)
    # C 区：特攻 +20% 与宝具威力 +30% 相加为 ×1.5
    c = calculate_damage(DamageInput(**{**BASE.__dict__, "damage_up": 200, "np_damage_up": 300})).raw
    assert c == pytest.approx(a * 1.5, rel=1e-6)


def test_np_ignores_card_position_and_chain():
    a = calculate_damage(BASE).total
    for extra in (
        {"chain_pos": 3},
        {"first_card_type": BUSTER},
        {"chain": "buster"},
        {"chain": "mighty"},
        {"critical": True},
    ):
        assert calculate_damage(DamageInput(**{**BASE.__dict__, **extra})).total == a


def test_lower_bounds():
    assert calculate_damage(DamageInput(**{**BASE.__dict__, "special_def": 1500})).total == 0
    assert calculate_damage(DamageInput(**{**BASE.__dict__, "damage_receive": -(10**9)})).total == 0


def test_extra_does_not_get_buster_chain_bonus():
    card = DamageInput(attack=10000, card_type=EXTRA, chain_pos=4, first_card_type=BUSTER, random=1000)
    plain = calculate_damage(card)
    brave = calculate_damage(DamageInput(**{**card.__dict__, "chain": "buster"}))
    assert "红链加成" not in brave.factors
    assert brave.raw == pytest.approx(plain.raw * 3.5 / 2.0, rel=1e-6)


def test_f32_rounding():
    assert f32(0.1) != 0.1 and abs(f32(0.1) - 0.1) < 1e-8
    assert f32(3.0) == 3.0
