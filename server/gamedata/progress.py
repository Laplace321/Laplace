"""活动进度关卡的说法解析与规则说明（L3，配置：``server/config/progress_effects.json``）。

第二部终章「支柱七树战」：玩家说「终章柱子战」「决断战」「Lb4 柱子」「第三根柱子」「追忆战 α」等，
解析到具体关卡（决断战 = 活动期、随击破进度变弱；追忆战 = 常驻复刻、难度固定 ζ→α）。
「终章柱子战」默认指第二部终章（Laplace 2026-11-30）。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "progress_effects.json"
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8}
_GREEK = {"zeta": "ζ", "epsilon": "ε", "delta": "δ", "gamma": "γ", "beta": "β", "alpha": "α"}


class PillarNotSpecified(ValueError):
    """说了活动但没说是哪个据点。candidates：(关卡 ID, 说明)。"""

    def __init__(self, group: str, candidates: list[tuple[int, str]], *, query: str = ""):
        super().__init__(f"「{group}」共有 {len(candidates)} 个关卡")
        self.query = query
        self.group = group
        self.candidates = candidates


@lru_cache(maxsize=1)
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict)}


def group_config(group: str) -> dict:
    return load_config().get(group, {})


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "").replace("Ｍ", "M").replace("・", "·").lower()


def _match_group(text: str) -> str | None:
    t = _norm(text)
    for group, cfg in load_config().items():
        if any(_norm(w) in t for w in cfg.get("说法") or []):
            return group
    return None


def _pillar_number(text: str, cfg: dict) -> int | None:
    t = _norm(text)
    m = re.search(r"lb\s*([1-7])", t)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*([1-8一二三四五六七八])\s*(柱|根|个|座)", t)
    if m:
        d = m.group(1)
        return int(d) if d.isdigit() else _CN_DIGITS[d]
    for p in cfg.get("据点") or []:
        words = [p.get("敌人", "")] + [w for w in p.get("说法") or [] if not w.lower().startswith("lb")]
        if any(w and len(_norm(w)) > 1 and _norm(w) in t for w in words):
            return int(p["编号"])
    # 玩家实际问法：按职阶问柱子（「如何打狂阶柱子」）；一句话里提了多个职阶（如「术阶和杀阶」）时不猜
    hits = [int(p["编号"]) for p in cfg.get("据点") or [] if any(_norm(w) in t for w in p.get("职阶说法") or [])]
    return hits[0] if len(hits) == 1 else None


def _tier(text: str, cfg: dict) -> str | None:
    t = _norm(text)
    if "追忆" not in t and "追憶" not in t and "复刻" not in t and "常驻" not in t:
        return None
    for latin, greek in _GREEK.items():
        if greek in text or latin in t:
            return greek
    return next(iter(cfg.get("追忆战难度") or {"ζ": ""}))  # 未说难度：最低难度


def resolve_progress_quest(text: str) -> tuple[str, int] | None:
    """说法 → (组名, 关卡 ID)。不是活动说法时返回 None；没说据点时抛 PillarNotSpecified。"""
    group = _match_group(text)
    if group is None:
        return None
    cfg = group_config(group)
    num = _pillar_number(text, cfg)
    pillars = {int(p["编号"]): p for p in cfg.get("据点") or []}
    tier = _tier(text, cfg)
    if num is None or num not in pillars:
        cands = [
            (int(p["追忆战"][tier]) if tier else int(p["决断战"]), pillar_label(p, tier)) for p in pillars.values()
        ]
        from server.gamedata.selection import selected_key

        key = selected_key("pillar", text, [(str(key), label) for key, label in cands])
        if key is not None:
            return group, int(key)
        raise PillarNotSpecified(group, cands, query=text)
    p = pillars[num]
    return group, int(p["追忆战"][tier]) if tier else int(p["决断战"])


def pillar_label(p: dict, tier: str | None = None) -> str:
    head = f"第{p['编号']}柱（Lb{p['编号']}）" if int(p["编号"]) <= 7 else "M 柱"
    return f"{head} {p.get('敌人', '')} " + (f"追忆战{tier}" if tier else "决断战")


def quest_label(quest_id: int) -> tuple[str, str] | None:
    """活动进度关卡 → (中文标签, 所属)；国服正式译名公布前用于展示（保留日文原名在括号中由调用方处理）。"""
    for group, cfg in load_config().items():
        for p in cfg.get("据点") or []:
            if int(p["决断战"]) == quest_id:
                return pillar_label(p), cfg.get("所属", group)
            for tier, qid in (p.get("追忆战") or {}).items():
                if int(qid) == quest_id:
                    return pillar_label(p, tier), cfg.get("所属", group)
    return None


def team_tier(group: str) -> str:
    """共享队伍所在的追忆战难度：配置中最高的一档（当前 α，120★★★）。"""
    tiers = list((group_config(group).get("追忆战难度") or {"α": ""}).keys())
    return tiers[-1]


def teams_quest(quest_id: int) -> tuple[int, str | None]:
    """关卡 ID → (共享队伍所在的关卡 ID, 说明)。决断战没有共享队伍，改用同一柱子的最高难度追忆战；其他关卡原样返回。"""
    for group, cfg in load_config().items():
        for p in cfg.get("据点") or []:
            if int(p["决断战"]) == quest_id:
                tier = team_tier(group)
                return int(p["追忆战"][tier]), (
                    f"决断战本身没有共享队伍，这里给的是同一根柱子的常驻复刻最高难度（追忆战{tier}，"
                    f"{(cfg.get('追忆战难度') or {}).get(tier, '')}）的社区队伍；决断战每击破一根柱子敌人就变弱，实际会比追忆战更容易"
                )
    return quest_id, None


def max_count(group: str) -> int:
    return int(group_config(group).get("上限") or 7)


def rule_notes(group: str, count: int) -> list[str]:
    """已击破 count 个据点时额外生效的规则（数据中没有直接对应技能的部分）。"""
    rules = group_config(group).get("规则说明") or {}
    return [f"已击破 {k} 柱起：{v}" for k, v in sorted(rules.items(), key=lambda kv: int(kv[0])) if count >= int(k)]


def pending_rules(group: str, count: int) -> list[str]:
    rules = group_config(group).get("规则说明") or {}
    return [f"击破 {k} 柱后：{v}" for k, v in sorted(rules.items(), key=lambda kv: int(kv[0])) if count < int(k)]


def source(group: str) -> str:
    return group_config(group).get("来源", "")
