"""关卡类别的玩家用语（L3）：「周回本」「自由本」「种火本」「90++」「高难」等 → 关卡判定。

规则在 server/config/quest_terms.json（可运营配置，依据 Mooncell 词条）。同一套判定用于：
- L1 同步范围（周回本需要拉取敌人明细，ADR-039）
- L4 关卡查询与计算（「XX 活动的周回本」「90++ 本」）
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "quest_terms.json"


@lru_cache(maxsize=1)
def quest_terms() -> dict[str, dict]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["categories"]


def resolve_term(word: str) -> str | None:
    """玩家用语 → 类别名（含别名，忽略大小写与空格）。"""
    key = word.strip().lower().replace(" ", "")
    for name, rule in quest_terms().items():
        if key in {name.lower(), *(a.lower() for a in rule.get("aliases", []))}:
            return name
    return None


def _fields(quest) -> dict:
    """Quest 模型或 Atlas 原始 dict → 判定所需字段。"""
    if isinstance(quest, dict):
        return {
            "type": quest.get("type", ""),
            "afterClear": quest.get("afterClear", ""),
            "consumeType": quest.get("consumeType", ""),
            "flags": set(quest.get("flags") or []),
            "names": (quest.get("name", ""), quest.get("originalName", "") or ""),
            "recommendLv": str(quest.get("recommendLv", "")),
        }
    return {
        "type": quest.type,
        "afterClear": quest.after_clear,
        "consumeType": quest.consume_type,
        "flags": set(quest.flags),
        "names": (quest.name, quest.original_name),
        "recommendLv": quest.recommend_lv,
    }


def matches(quest, category: str, ignore_flags: frozenset[str] = frozenset()) -> bool:
    """quest 是否属于该类别。ignore_flags：判断时不计这些排除标记（如同步敌人明细时不排除「只有首次掉落」的关卡）。"""
    rule = quest_terms()[category]
    if rule.get("base") and not matches(quest, rule["base"], ignore_flags):
        return False
    f = _fields(quest)
    name_text = " ".join(f["names"])
    checks = (
        ("types", lambda v: f["type"] in v),
        ("afterClear", lambda v: f["afterClear"] in v),
        ("consumeTypes", lambda v: f["consumeType"] in v),
        ("recommendLv", lambda v: f["recommendLv"] in v),
        ("flags", lambda v: bool(f["flags"] & set(v))),
        ("excludeFlags", lambda v: not f["flags"] & (set(v) - ignore_flags)),
        ("excludeNameContains", lambda v: not any(w in name_text for w in v)),
    )
    if not all(test(rule[key]) for key, test in checks if key in rule):
        return False
    # nameContains 与 flagsAny 为「任一满足」：高难 = 名称含高难度 或 带 superBoss 标记
    any_rules = [k for k in ("nameContains", "flagsAny") if k in rule]
    if any_rules:
        return ("nameContains" in rule and any(w in name_text for w in rule["nameContains"])) or (
            "flagsAny" in rule and bool(f["flags"] & set(rule["flagsAny"]))
        )
    return True


def categories_of(quest) -> list[str]:
    return [name for name in quest_terms() if matches(quest, name)]
