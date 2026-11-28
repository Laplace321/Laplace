"""攻击时的 NP 获取（L5，R6.3d，ADR-039）。

每 Hit：
    NP = floor( 获取率 × [首卡加成 + 卡色补正 × 卡位补正 × (1 + 卡色性能 − 卡色耐性)]
                × 敌人 NP 补正 × (1 + NP 获取提升) × 暴击(2) × 过量击杀(1.5) )

- 卡色补正：Arts 3、Quick 1、Buster 0、Extra 1；卡位补正：第 1/2/3 张为 1 / 1.5 / 2，宝具与 Extra 为 1
- 首卡加成：首卡为 Arts（或 ABQ 链）时 +1；宝具不享受首卡加成与卡位补正
- 「1 + 卡色性能 − 卡色耐性」低于 0 时按 0
- 游戏以单精度逐项相乘（同伤害公式），先取整、再乘过量击杀 1.5 并再次取整；结果单位为 0.01%（10000 = 100% NP）

数值约定与伤害一致：卡色性能 / 耐性 / NP 获取提升为净值千分比（500 = +50%）；获取率与敌人补正为游戏原值
（获取率 51 = 0.51%，敌人补正 1200 = 1.2 倍）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from server.calc.damage import f32

CARD_NP_VALUE = {1: 3.0, 2: 0.0, 3: 1.0, 4: 1.0}  # Arts / Buster / Quick / Extra
POSITION_MOD = {1: 1.0, 2: 1.5, 3: 2.0}
ARTS = 1
OVERKILL = 1.5
CRITICAL = 2.0


@dataclass(frozen=True)
class NpGainInput:
    np_rate: int  # 从者对应卡色的 NP 获取率（宝具用 np 项）
    card_type: int  # 1 Arts / 2 Buster / 3 Quick / 4 Extra
    defender_rate: int = 1000  # 敌人 NP 补正（Atlas serverMod.tdRate）
    is_np: bool = False
    chain_pos: int = 1  # 指令卡位置 1–3；Extra 为 4
    first_card_arts: bool = False  # 首卡为 Arts，或为 ABQ 链（Mighty Chain）
    card_up: int = 0  # 卡色性能（净值 ‰）
    card_resist: int = 0  # 敌方卡色耐性（净值 ‰，降耐性为负）
    np_gain_up: int = 0  # NP 获取提升（净值 ‰）
    critical: bool = False
    overkill: bool = False


def hit_np_gain(p: NpGainInput) -> int:
    """单个 Hit 的 NP 获取（0.01% 单位）。"""
    performance = max(0.0, f32(1 + f32(p.card_up / 1000) - f32(p.card_resist / 1000)))
    if p.is_np:
        card_term = f32(CARD_NP_VALUE.get(p.card_type, 0.0) * performance)
    else:
        position = POSITION_MOD.get(p.chain_pos, 1.0) if p.card_type != 4 else 1.0
        first_bonus = 1.0 if p.first_card_arts else 0.0
        card_term = f32(first_bonus + f32(f32(CARD_NP_VALUE.get(p.card_type, 0.0) * position) * performance))
    value = f32(p.np_rate * card_term)
    value = f32(value * f32(p.defender_rate / 1000))
    value = f32(value * f32(1 + p.np_gain_up / 1000))
    if p.critical and not p.is_np:
        value = f32(value * CRITICAL)
    gain = int(value)
    if p.overkill:  # 先取整再乘过量击杀倍率（Chaldea 样本：183 → 274，而非 183.6 × 1.5 = 275）
        gain = int(f32(gain * OVERKILL))
    return gain


def split_hits(total_damage: int, distribution: tuple[int, ...]) -> list[int]:
    """按 Hit 分布（百分比，合计 100）把伤害拆到每一 Hit；最后一 Hit 补足取整差。"""
    if not distribution:
        return [total_damage]
    total_pct = sum(distribution) or 100
    parts = [total_damage * pct // total_pct for pct in distribution]
    parts[-1] += total_damage - sum(parts)
    return parts


def attack_np_gain(base: NpGainInput, enemy_hp: int, hit_damages: list[int]) -> tuple[int, int, list[bool]]:
    """对一个敌人逐 Hit 结算：打到 HP ≤ 0 的那一 Hit 及之后的 Hit 都算过量击杀（×1.5）。

    依据 Chaldea 整场样本：杨贵妃宝具（10/20/30/40）第 2 Hit 击杀时为「3 hits overkill」。

    返回 (NP 获取合计（0.01%）, 剩余 HP, 每 Hit 是否过量击杀)。
    """
    normal = hit_np_gain(replace(base, overkill=False))  # 每 Hit 获取只有「普通 / 过量」两种取值
    over = hit_np_gain(replace(base, overkill=True))
    hp = enemy_hp
    total = 0
    flags: list[bool] = []
    for dmg in hit_damages:
        hp -= dmg
        overkill = hp <= 0
        flags.append(overkill)
        total += over if overkill else normal
    return total, hp, flags
