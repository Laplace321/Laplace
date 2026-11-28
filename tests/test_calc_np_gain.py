"""R6.3d：攻击时 NP 获取，对照 Chaldea battle_utils_test 的 calculateAttackNpGain 样本（只取输入与期望值）。

样本的卡色性能 / 耐性 / NP 获取提升在 Chaldea 中带 1000 基数（1500 = +50%），此处已换算为净值。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.calc.np_gain import NpGainInput, attack_np_gain, hit_np_gain, split_hits

CASES = json.loads((Path(__file__).parent / "fixtures" / "np_gain_chaldea.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["名称"] for c in CASES])
def test_chaldea_np_gain(case):
    assert hit_np_gain(NpGainInput(**case["输入"])) == case["期望"]


def test_split_hits_keeps_total():
    parts = split_hits(10001, (16, 33, 51))
    assert sum(parts) == 10001 and parts[0] == 1600


def test_overkill_includes_the_killing_hit():
    """缺陷类别：敌人未死就按过量计算，或漏算击杀那一 Hit（Chaldea：第 2 Hit 击杀 = 3 hits overkill）。"""
    base = NpGainInput(np_rate=51, card_type=1, defender_rate=1200, is_np=True)
    total, hp, flags = attack_np_gain(base, 2500, [1000, 1000, 1000, 1000])
    assert flags == [False, False, True, True]  # 第 3 Hit 打到 -500（击杀）起算过量
    assert total == 183 * 2 + 274 * 2 and hp == -1500
