"""伤害计算（R6.3，ADR-034：按公开公式独立实现，以 Chaldea 测试样本作对照）。

公式（AGENTS.md「FGO 领域知识参考」，同一乘区内相加、不同乘区相乘）::

    宝具：ATK × 0.23 × 宝具倍率
          × [A] 卡色补正 × (1 + 卡色性能提升 − 卡色耐性)
          × 职阶攻击补正 × 职阶克制 × 属性克制
          × [B] (1 + 攻击力提升 − 防御力提升 − 特防)
          × [C] (1 + 特攻状态 − 特攻耐性 + 宝具威力提升 + 特殊威力)
          × [D] 宝具特攻倍率
          × 随机数 × Hit 合计 / 100
          ± 伤害附加 / 被伤害减免

    指令卡：ATK × 0.23
          × [A] (卡色补正 × 卡位 × (1 + 卡色性能提升 − 卡色耐性) + 首卡加成)
          × 职阶攻击补正 × 职阶克制 × 属性克制
          × [B] (1 + 攻击力提升 − 防御力提升 − 特防)
          × 暴击 (1 + 暴击补正)
          × [C] (1 + 特攻状态 − 特攻耐性 + 暴击威力提升 × 暴击补正)
          × Extra 补正 × 随机数 × Hit 合计 / 100
          ± 伤害附加 / 被伤害减免 + 红链加成（ATK × 0.2，仅红卡）

本模块只做公式本体：所有加成以「净值千分比」传入（500 = +50%，已按乘区合计），不读事实库；
Buff 归集（从技能、礼装、被动按 L3 语义汇总到各乘区）在 ``damage_buffs.py``。
每次计算返回各乘区数值，供分步依据与核对报告使用。

特殊威力提升（damageSpecial）并入 C 区（Laplace 2026-11-29 确认：除宝具自带特攻为 D 区外，威力提升类均为 C 区）。
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field

ARTS, BUSTER, QUICK, EXTRA = 1, 2, 3, 4
CARD_NAMES = {ARTS: "Arts", BUSTER: "Buster", QUICK: "Quick", EXTRA: "Extra"}
CARD_CORRECTION = {ARTS: 1.0, BUSTER: 1.5, QUICK: 0.8, EXTRA: 1.0}
FIRST_BUSTER_BONUS = 0.5
CHAIN_POSITION_STEP = 0.2  # 第 1/2/3 张：×1.0 / 1.2 / 1.4
EXTRA_MODIFIER = 2.0
EXTRA_BRAVE_SAME_COLOR = 3.5  # 同色链（红 / 蓝 / 绿）后的 Extra
BUSTER_CHAIN_ATK_RATE = 0.2
CRITICAL_MODIFIER = 1.0  # 暴击 ×(1 + 1)
SAME_COLOR_CHAINS = ("buster", "arts", "quick")
MULTIPLY_ORDER = (
    "ATK",
    "宝具倍率",
    "A 卡色补正",
    "职阶攻击补正",
    "职阶克制",
    "属性克制",
    "随机数",
    "0.23",
    "D 宝具特攻",
    "B 攻防",
    "C 威力",
    "暴击",
    "Extra 补正",
    "Hit 合计",
)


@dataclass(frozen=True)
class DamageInput:
    attack: int  # ATK（含芙芙与礼装）
    class_attack_rate: int = 1000  # 职阶攻击补正 ‰
    class_advantage: int = 1000  # 职阶克制 ‰
    attribute_advantage: int = 1000  # 属性克制 ‰
    is_np: bool = False
    np_rate: int = 1000  # 宝具倍率 ‰（如 4000 = 400%）
    np_special_rate: int = 1000  # [D] 宝具特攻倍率 ‰（Correction，如 1500）
    card_type: int = BUSTER
    first_card_type: int | None = None
    chain_pos: int = 1  # 1–3；Extra 为 4
    chain: str = "none"  # none / buster / arts / quick / mighty
    critical: bool = False
    total_hits: int = 100  # 各 Hit 百分比之和
    random: int = 1000  # 900–1099
    # 以下为净值千分比（同一乘区已合计）
    card_up: int = 0
    card_resist: int = 0
    atk_up: int = 0
    def_up: int = 0  # 防守方：防御力提升 − 防御力下降
    special_def: int = 0
    damage_up: int = 0  # 特攻状态（已按目标特性筛选）
    damage_def: int = 0  # 防守方特攻耐性
    np_damage_up: int = 0
    critical_damage_up: int = 0
    special_damage_up: int = 0  # 特殊威力（damageSpecial）：并入 C 区（Laplace 2026-11-29 确认；当前游戏数据中无实例）
    damage_add: int = 0  # 伤害附加（固定值）
    damage_receive: int = 0  # 防守方被伤害提升（负数为减免）


@dataclass
class DamageResult:
    total: int
    factors: dict[str, float] = field(default_factory=dict)  # 各乘区与修正，便于分步展示与核对
    raw: float = 0.0


def f32(x: float) -> float:
    """舍入到 IEEE 单精度。两个单精度数的乘积在双精度中是精确的，再舍入即等同单精度乘法（无需第三方库）。"""
    return struct.unpack("f", struct.pack("f", x))[0]


def _rate(value: int) -> float:
    return value / 1000


def calculate_damage(p: DamageInput) -> DamageResult:
    f: dict[str, float] = {}
    f["ATK×0.23"] = p.attack * 0.23
    card_mod = CARD_CORRECTION.get(p.card_type, 1.0)
    card_buff = 1 + _rate(p.card_up) - _rate(p.card_resist)
    if p.is_np:
        f["宝具倍率"] = _rate(p.np_rate)
        f["A 卡色补正"] = card_mod * card_buff
    else:
        pos = 1.0 if p.card_type == EXTRA else 1 + CHAIN_POSITION_STEP * (min(max(p.chain_pos, 1), 3) - 1)
        first = FIRST_BUSTER_BONUS if (p.first_card_type == BUSTER or p.chain == "mighty") else 0.0
        f["A 卡色补正"] = card_mod * pos * card_buff + first
    f["职阶攻击补正"] = _rate(p.class_attack_rate)
    f["职阶克制"] = _rate(p.class_advantage)
    f["属性克制"] = _rate(p.attribute_advantage)
    f["B 攻防"] = max(0.0, 1 + _rate(p.atk_up) - _rate(p.def_up) - _rate(p.special_def))
    crit = CRITICAL_MODIFIER if (p.critical and not p.is_np) else 0.0
    if not p.is_np:
        f["暴击"] = 1 + crit
    c_bucket = 1 + _rate(p.damage_up) - _rate(p.damage_def) + _rate(p.special_damage_up)
    c_bucket += _rate(p.np_damage_up) if p.is_np else _rate(p.critical_damage_up) * crit
    f["C 威力"] = max(0.0, c_bucket)
    if p.is_np:
        f["D 宝具特攻"] = _rate(p.np_special_rate)
    if p.card_type == EXTRA and not p.is_np:
        f["Extra 补正"] = EXTRA_BRAVE_SAME_COLOR if p.chain in SAME_COLOR_CHAINS else EXTRA_MODIFIER
    f["随机数"] = _rate(p.random)
    f["Hit 合计"] = p.total_hits / 100
    # 游戏以单精度浮点逐项相乘，顺序会影响末位取整；顺序由 Chaldea 47 条样本反推确定（核对报告第三节）
    values = {"ATK": float(p.attack), "0.23": 0.23, **{k: v for k, v in f.items() if k != "ATK×0.23"}}
    acc = f32(1.0)
    for name in MULTIPLY_ORDER:
        if name in values:
            acc = f32(acc * f32(values[name]))
    if not p.is_np and p.chain == "buster" and p.card_type == BUSTER:
        f["红链加成"] = p.attack * BUSTER_CHAIN_ATK_RATE
        acc = f32(acc + f32(f["红链加成"]))
    raw = float(acc)
    total = max(0, math.floor(raw + p.damage_add + p.damage_receive))
    return DamageResult(total=total, factors=f, raw=raw)
