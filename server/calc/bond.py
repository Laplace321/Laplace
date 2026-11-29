"""羁绊计算（R6.1，ADR-038）：单场羁绊（分步依据）与所需场次。

每名产出羁绊的自有成员（按公开规则独立实现）::

    first  = floor(基础羁绊 × (1000 + 前排自身倍率) / 1000)
    second = floor(first × (1000 + min(全部倍率, 上限)) / 1000)
    羁绊   = second + 固定加值          （茶壶再乘倍数）

倍率来源：前排自有从者自身 +20%、每名前排助战给全队 +4%、羁绊 15 成员给全队 +25%、礼装（全队或自身，
可带佩戴者 / 接收者特性条件、活动限定）；上限来自事实库常量 ``MAX_FRIEND_SHIP_UP_RATIO``。
助战不产出羁绊；助战礼装只按其「助战数值」（followerVals）生效。
v1 未计入：从者活动被动、活动 campaign、冠位从者与第三礼装（ADR-038），回答中写明。
整数运算替代浮点，避免 1.2 等倍率的二进制误差影响取整。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from server.gamedata.model import FuncFact
from server.gamedata.query import _selected_variants
from server.gamedata.store import FactStore

RULES_PATH = Path(__file__).resolve().parents[1] / "config" / "bond_rules.json"
BOND_FUNC = "servantFriendshipUp"
FRONT_POSITIONS = (0, 1, 2)
DEFAULT_BOND_CAP = 5000


class BondError(ValueError):
    """输入不可计算（如关卡没有基础羁绊）；消息为面向玩家的中文。"""


@dataclass(frozen=True)
class BondRules:
    frontline_self_rate: int
    frontline_support_team_rate: int
    bond15_team_rate: int
    unique_groups: dict[str, frozenset[int]]
    unique_ids: frozenset[int]
    scope_fixes: dict[int, str]

    @classmethod
    def load(cls, path: Path = RULES_PATH) -> BondRules:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            frontline_self_rate=int(raw["frontline_self_rate"]),
            frontline_support_team_rate=int(raw["frontline_support_team_rate"]),
            bond15_team_rate=int(raw["bond15_team_rate"]),
            unique_groups={k: frozenset(int(i) for i in v) for k, v in raw.get("unique_groups", {}).items()},
            unique_ids=frozenset(int(i) for i in raw.get("unique_ids", [])),
            scope_fixes={int(k): v for k, v in raw.get("scope_fixes", {}).items()},
        )


@lru_cache(maxsize=1)
def default_rules() -> BondRules:
    return BondRules.load()


# ── 礼装羁绊效果（L3 语义：从 L2 事实解释） ─────────────────────────


@dataclass(frozen=True)
class BondEffect:
    team: bool  # True 全队；False 仅佩戴者
    rate: int  # 千分比
    add: int  # 固定加值
    support_rate: int | None  # 助战佩戴时的倍率（None：助战佩戴不生效）
    support_add: int | None
    wearer_trait: int  # 0 = 无条件
    target_traits: tuple[tuple[int, ...], ...]  # 接收者条件：空 = 不限；多组满足其一，组内须全部满足；负数为「不具有」
    event_id: int  # 0 = 不限活动

    @property
    def has_target_condition(self) -> bool:
        return bool(self.target_traits)


def _first(rows) -> dict:
    return (rows[0][0] if rows and rows[0] else {}) or {}


def ce_bond_effects(
    store: FactStore, ce_id: int, limit_break: bool, rules: BondRules | None = None
) -> tuple[BondEffect, ...]:
    """礼装（满破 / 未满破版本）的羁绊效果。事实库只读，结果按库缓存。"""
    rules = rules or default_rules()
    cache = store.__dict__.setdefault("_bond_effect_cache", {})
    key = (ce_id, limit_break, id(rules))
    if key in cache:
        return cache[key]
    allowed = _selected_variants(store, "latest", None if limit_break else 0)
    effects = []
    for fact, _tags in store.facts_of_entity(ce_id):
        if fact.func_type != BOND_FUNC or (fact.entity_id, fact.source, fact.owner_id) not in allowed:
            continue
        effects.append(_effect(fact, rules))
    cache[key] = tuple(effects)
    return cache[key]


def _effect(fact: FuncFact, rules: BondRules) -> BondEffect:
    sv = _first(fact.svals_raw)
    follower = _first(fact.follower_svals) if fact.follower_svals else None
    scope = fact.target.raw
    if scope == "self" and rules.scope_fixes.get(fact.entity_id) == "ptFull":
        scope = "ptFull"
    return BondEffect(
        team=scope != "self",
        rate=int(sv.get("RateCount", 0) or 0),
        add=int(sv.get("AddCount", 0) or 0),
        support_rate=int(follower.get("RateCount", 0) or 0) if follower else None,
        support_add=int(follower.get("AddCount", 0) or 0) if follower else None,
        wearer_trait=int(sv.get("Individuality", 0) or 0),
        target_traits=target_condition(fact),
        event_id=int(sv.get("EventId", 0) or 0),
    )


def target_condition(fact: FuncFact) -> tuple[tuple[int, ...], ...]:
    """作用对象条件归一为「多组满足其一、组内全部满足」：functvals 的每个特性各成一组（满足其一），
    overWriteTvalsList 的每个列表成一组（如「秩序且善」= 秩序 与 善 同时具有）。"""
    return tuple((t,) for t in fact.functvals) + tuple(g for g in fact.target_groups if g)


def _traits_match(required: tuple[tuple[int, ...], ...], traits: frozenset[int]) -> bool:
    """多组满足其一，组内全部满足；负数表示「不具有该特性」。"""
    if not required:
        return True
    return any(all((t > 0 and t in traits) or (t < 0 and -t not in traits) for t in group) for group in required)


# ── 编队与结果 ─────────────────────────────────────────────


@dataclass(frozen=True)
class BondMember:
    position: int  # 0–2 前排、3–5 后排
    entity_id: int | None  # None：空位（或无从者的助战位）
    support: bool = False
    ce_id: int | None = None
    ce_limit_break: bool = True
    bond_level: int | None = None  # 已知时用于羁绊 15 加成
    bond_capped: bool = False  # 已达羁绊上限：不再获得羁绊，但仍提供全队效果


@dataclass(frozen=True)
class RateSource:
    label: str
    rate: int = 0
    add: int = 0


@dataclass
class MemberBond:
    position: int
    entity_id: int
    base: int
    front_rate: int
    sources: list[RateSource]
    total_rate: int
    applied_rate: int
    add: int
    first: int
    second: int
    bond: int  # 未乘茶壶
    capped_level: bool = False


@dataclass
class TeamBond:
    base: int
    cap: int
    teapot: int
    members: list[MemberBond] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(m.bond for m in self.members) * self.teapot


def quest_event_id(store: FactStore, quest_id: int) -> int:
    quest = store.quest(quest_id)
    if quest is None:
        return 0
    row = store._conn.execute("SELECT event_id FROM war WHERE id=?", (quest.war_id,)).fetchone()
    return int(row[0]) if row and row[0] else 0


def team_bond(
    store: FactStore,
    quest_bond: int,
    members: list[BondMember],
    *,
    event_id: int = 0,
    teapot: int = 1,
    frontline_bonus: bool = True,
    rules: BondRules | None = None,
    ce_label=lambda ce_id: "礼装",
) -> TeamBond:
    """按编队计算每名自有成员的单场羁绊。quest_bond 为关卡阶段基础羁绊；event_id 为关卡所属活动（礼装活动限定用）。"""
    rules = rules or default_rules()
    if quest_bond <= 0:
        raise BondError("这个关卡没有基础羁绊数据（多为剧情或特殊关卡），无法计算")
    cap = store.constant("MAX_FRIEND_SHIP_UP_RATIO") or DEFAULT_BOND_CAP
    result = TeamBond(base=quest_bond, cap=cap, teapot=max(1, teapot))
    traits: dict[int, frozenset[int]] = {}
    for m in members:
        if m.entity_id is not None and not m.support:
            detail = store.detail(m.entity_id)
            traits[m.position] = frozenset(detail.traits if detail else ())

    # 全队来源（对每名接收者分别判断目标条件）
    team_sources: list[tuple[RateSource, tuple[int, ...]]] = []
    self_sources: dict[int, list[RateSource]] = {}
    for m in members:
        if frontline_bonus and m.support and m.position in FRONT_POSITIONS:
            team_sources.append((RateSource("前排助战", rate=rules.frontline_support_team_rate), ()))
        if m.bond_level is not None and m.bond_level >= 15 and not m.support and m.entity_id is not None:
            team_sources.append((RateSource("羁绊 15 成员", rate=rules.bond15_team_rate), ()))
        if not m.ce_id:
            continue
        wearer = frozenset() if m.support else traits.get(m.position, frozenset())
        label = ce_label(m.ce_id) + ("（助战）" if m.support else "")
        for eff in ce_bond_effects(store, m.ce_id, m.ce_limit_break, rules):
            if eff.event_id and eff.event_id != event_id:
                continue
            if eff.wearer_trait and eff.wearer_trait not in wearer:
                continue
            if m.support:
                if eff.support_rate is None or not eff.team:
                    continue
                rate, add = eff.support_rate, eff.support_add or 0
            else:
                rate, add = eff.rate, eff.add
            source = RateSource(label, rate=rate, add=add)
            if eff.team:
                team_sources.append((source, eff.target_traits))
            elif m.entity_id is not None:
                self_sources.setdefault(m.position, []).append(source)

    for m in members:
        if m.entity_id is None or m.support:
            continue
        front = rules.frontline_self_rate if frontline_bonus and m.position in FRONT_POSITIONS else 0
        recv = traits.get(m.position, frozenset())
        sources = [s for s, req in team_sources if _traits_match(req, recv)] + self_sources.get(m.position, [])
        total_rate = sum(s.rate for s in sources)
        applied = min(total_rate, cap)
        add = sum(s.add for s in sources)
        first = quest_bond * (1000 + front) // 1000
        second = first * (1000 + applied) // 1000
        bond = 0 if m.bond_capped else second + add
        result.members.append(
            MemberBond(
                position=m.position,
                entity_id=m.entity_id,
                base=quest_bond,
                front_rate=front,
                sources=sources,
                total_rate=total_rate,
                applied_rate=applied,
                add=add,
                first=first,
                second=second,
                bond=bond,
                capped_level=m.bond_capped,
            )
        )
    if any(mb.total_rate > cap for mb in result.members):
        result.notes.append(f"部分成员的加成合计超过上限，按上限 +{cap / 10:g}% 计算")
    return result


# ── 所需场次 ───────────────────────────────────────────────


@dataclass(frozen=True)
class RunsNeeded:
    from_level: int
    to_level: int
    points_needed: int
    runs: int
    runs_with_teapot: int
    assumed_progress: bool  # 未给出当前进度时按「刚升到该级」计算


def runs_needed(
    bond_growth: tuple[int, ...],
    current_level: int,
    target_level: int,
    per_run: int,
    *,
    points_into_level: int | None = None,
    teapot: int = 2,
) -> RunsNeeded:
    """bond_growth[i] 为升到 i+1 级所需的累计羁绊；per_run 为单场羁绊（未乘茶壶）。"""
    if per_run <= 0:
        raise BondError("单场羁绊为 0，无法估算场次")
    max_level = len(bond_growth)
    if not 0 <= current_level < target_level <= max_level:
        raise BondError(f"羁绊等级应满足 0 ≤ 当前 < 目标 ≤ {max_level}")
    have = (bond_growth[current_level - 1] if current_level > 0 else 0) + (points_into_level or 0)
    need = max(bond_growth[target_level - 1] - have, 0)
    return RunsNeeded(
        from_level=current_level,
        to_level=target_level,
        points_needed=need,
        runs=math.ceil(need / per_run),
        runs_with_teapot=math.ceil(need / (per_run * teapot)),
        assumed_progress=points_into_level is None,
    )
