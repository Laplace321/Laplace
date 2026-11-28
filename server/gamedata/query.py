"""通用效果查询。

一个入口覆盖所有效果：效果名、来源、受益者、数值阈值、等级与版本都是参数。
单位换算只来自效果目录，阈值统一用百分数（非百分比效果用原始数值）。
每个命中都带证据：哪个技能/宝具版本、第几个函数、原始值、换算值、作用对象。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from server.gamedata.catalog import EffectCatalog
from server.gamedata.model import SOURCE_KINDS, Entity, FuncFact, SourceKind
from server.gamedata.store import FactStore

Beneficiary = Literal["any", "self", "other_ally", "all_allies", "enemy"]
VariantMode = Literal["latest", "base", "all"]
Aggregate = Literal["max", "sum"]


class QueryError(ValueError):
    """查询参数不合法（由上层转换成澄清）。"""


@dataclass(frozen=True)
class Evidence:
    effect_key: str
    source: SourceKind
    skill_id: int
    skill_num: int
    skill_name: str
    strength_status: int
    position: int
    func_type: str
    buff_type: str | None
    target_type: str
    includes_self: bool | None
    raw_value: int | None
    value: float | None
    is_percent: bool
    trigger_type: str | None = None  # 条件触发时机（如 commandattackAfterFunction），直接效果为 None


@dataclass(frozen=True)
class Match:
    entity: Entity
    score: float | None
    evidence: tuple[Evidence, ...]


def _beneficiary_ok(fact: FuncFact, beneficiary: Beneficiary, include_unknown: bool) -> bool:
    t = fact.target
    if not t.known:
        return include_unknown
    if beneficiary == "any":
        return True
    if beneficiary == "self":
        return bool(t.includes_self)
    if beneficiary == "other_ally":
        return t.side == "ally" and bool(t.includes_others)
    if beneficiary == "all_allies":
        return t.side == "ally" and t.scope == "all" and bool(t.includes_others)
    if beneficiary == "enemy":
        return t.side == "enemy"
    raise QueryError(f"未知的受益者参数: {beneficiary}")


def _selected_variants(store: FactStore, mode: VariantMode) -> set[tuple[int, str, int]]:
    """按版本策略选出技能版本。latest=每个槽位最高 priority；base=最低 priority。"""
    if mode == "all":
        return set(store.variants)
    best: dict[tuple[int, str, int], int] = {}
    for v in store.variants.values():
        slot = (v.entity_id, v.source, v.num)
        cur = best.get(slot)
        if cur is None or (v.priority > cur if mode == "latest" else v.priority < cur):
            best[slot] = v.priority
    return {key for key, v in store.variants.items() if best[(v.entity_id, v.source, v.num)] == v.priority}


def find_entities(
    store: FactStore,
    catalog: EffectCatalog,
    effect: str,
    *,
    sources: tuple[SourceKind, ...] = ("active", "np", "passive"),
    beneficiary: Beneficiary = "any",
    min_value: float | None = None,
    max_value: float | None = None,
    level: int = 10,
    np_level: int = 1,
    overcharge: int = 1,
    variant: VariantMode = "latest",
    aggregate: Aggregate = "max",
    include_unknown_target: bool = False,
    include_triggered: bool = True,
) -> list[Match]:
    """按效果筛选实体。

    Args:
        effect: 效果键或中文别名（composite 自动展开）
        sources: 技能 active / 宝具 np / 职阶技能 passive / 附加技能 append
        beneficiary: 受益者——self 持有者本人可受益；other_ally 其他队友可受益；
            all_allies 作用于全体队友；enemy 作用于敌方
        min_value / max_value: 阈值（百分数；非百分比效果为原始值）。缺值的证据不满足阈值。
        level: 技能等级（1–10）；np_level / overcharge: 宝具等级与 OC（1–5）
        variant: latest 强化后版本；base 强化前版本；all 全部版本
        aggregate: max 取单条最大值比较阈值；sum 将多条直接效果相加（如多个技能合计充能，不含条件触发）
        include_unknown_target: 是否纳入作用对象未知的函数（默认排除并由构建诊断上报）
        include_triggered: 是否纳入条件触发子技能的效果（如「攻击后获得 NP」）
    """
    unknown_sources = set(sources) - set(SOURCE_KINDS)
    if unknown_sources:
        raise QueryError(f"未知的来源: {sorted(unknown_sources)}")
    if not (1 <= level <= 10 and 1 <= np_level <= 5 and 1 <= overcharge <= 5):
        raise QueryError("等级参数越界：技能 1–10，宝具等级与 OC 1–5")
    try:
        definition = catalog.resolve(effect)
    except KeyError as exc:
        raise QueryError(str(exc)) from exc
    leaves = catalog.expand(definition.key)
    allowed_variants = _selected_variants(store, variant)

    by_entity: dict[int, list[Evidence]] = defaultdict(list)
    for fact, tags in store.facts_for_effects(leaves):
        if fact.source not in sources or not fact.player_visible:
            continue
        if fact.trigger is not None and not include_triggered:
            continue
        sv = store.variants.get((fact.entity_id, fact.source, fact.owner_id))
        if sv is None or (fact.entity_id, fact.source, fact.owner_id) not in allowed_variants:
            continue
        if not _beneficiary_ok(fact, beneficiary, include_unknown_target):
            continue
        raw = fact.value_at(level=level, np_level=np_level, overcharge=overcharge)
        for key in sorted(tags & leaves):
            by_entity[fact.entity_id].append(
                Evidence(
                    effect_key=key,
                    source=fact.source,
                    skill_id=fact.owner_id,
                    skill_num=sv.num,
                    skill_name=sv.name,
                    strength_status=sv.strength_status,
                    position=fact.position,
                    func_type=fact.func_type,
                    buff_type=fact.buff.type if fact.buff else None,
                    target_type=fact.target.raw,
                    includes_self=fact.target.includes_self,
                    raw_value=raw,
                    value=catalog.to_percent(fact, raw),
                    is_percent=catalog.is_percent(fact),
                    trigger_type=fact.trigger.buff_type if fact.trigger else None,
                )
            )

    has_threshold = min_value is not None or max_value is not None
    matches: list[Match] = []
    for entity_id, evidence in by_entity.items():
        values = [e.value for e in evidence if e.value is not None]
        if aggregate == "sum":
            # 合计只累加直接效果；条件触发效果按次发动，与立即生效的数值不能相加
            direct = [e.value for e in evidence if e.value is not None and e.trigger_type is None]
            score = sum(direct) if direct else None
        else:
            score = max(values) if values else None
        if has_threshold:
            if score is None:
                continue
            if min_value is not None and score < min_value:
                continue
            if max_value is not None and score > max_value:
                continue
        entity = store.entities.get(entity_id)
        if entity is None:
            continue
        ordered = tuple(sorted(evidence, key=lambda e: (e.source, e.skill_num, e.position)))
        matches.append(Match(entity=entity, score=score, evidence=ordered))
    matches.sort(key=lambda m: (-(m.score or 0), m.entity.collection_no))
    return matches
