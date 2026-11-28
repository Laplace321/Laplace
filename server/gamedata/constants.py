"""游戏常量与计算用关系表（R6.0）：L1 导出 → L2 事实。

来源（Atlas export）：
- ``NiceConstant.json``：数值常量（如羁绊倍率上限 ``MAX_FRIEND_SHIP_UP_RATIO``，单位 1/1000）
- ``NiceUserLevel.json``：御主等级 → COST 上限、体力上限
- ``NiceClassAttackRate.json``：职阶攻击补正（1/1000）
- ``NiceClassRelation.json``：职阶克制（攻击方 → 防御方 → 倍率，1/1000）
- ``NiceAttributeRelation.json``：属性克制（同上）

这些是游戏规则数据，计算层（L5）只读取、不硬编码。
"""

from __future__ import annotations

from dataclasses import dataclass, field

CONSTANT_FILES = (
    "NiceConstant.json",
    "NiceUserLevel.json",
    "NiceClassAttackRate.json",
    "NiceClassRelation.json",
    "NiceAttributeRelation.json",
)


@dataclass
class GameConstants:
    values: dict[str, int] = field(default_factory=dict)
    user_levels: dict[int, tuple[int, int]] = field(default_factory=dict)  # 等级 → (COST 上限, 体力上限)
    class_attack_rate: dict[str, int] = field(default_factory=dict)
    class_relation: dict[tuple[str, str], int] = field(default_factory=dict)
    attribute_relation: dict[tuple[str, str], int] = field(default_factory=dict)


def ingest_constants(raw: dict[str, object]) -> GameConstants:
    """raw：文件名 → 已解析 JSON。缺失的文件保持空表（由审计报出）。"""
    out = GameConstants()
    for key, value in (raw.get("NiceConstant.json") or {}).items():
        if isinstance(value, int | float) and not isinstance(value, bool):
            out.values[str(key)] = int(value)
    for lv, row in (raw.get("NiceUserLevel.json") or {}).items():
        if isinstance(row, dict):
            out.user_levels[int(lv)] = (int(row.get("maxCost", 0) or 0), int(row.get("maxAp", 0) or 0))
    for cls, rate in (raw.get("NiceClassAttackRate.json") or {}).items():
        out.class_attack_rate[str(cls)] = int(rate)
    for atk, row in (raw.get("NiceClassRelation.json") or {}).items():
        for dfn, rate in (row or {}).items():
            out.class_relation[(str(atk), str(dfn))] = int(rate)
    for atk, row in (raw.get("NiceAttributeRelation.json") or {}).items():
        for dfn, rate in (row or {}).items():
            out.attribute_relation[(str(atk), str(dfn))] = int(rate)
    return out
