"""通用效果查询。

一个入口覆盖所有效果：效果名、来源、受益者、数值阈值、等级与版本都是参数。
单位换算只来自效果目录，阈值统一用百分数（非百分比效果用原始数值）。
每个命中都带证据：哪个技能/宝具版本、第几个函数、原始值、换算值、作用对象。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from server.gamedata.catalog import AmbiguousEffectName, EffectCatalog
from server.gamedata.model import (
    DEFAULT_SOURCES,
    SOURCE_KINDS,
    Enemy,
    Entity,
    EntityKind,
    FuncFact,
    Quest,
    QuestRestriction,
    SourceKind,
)
from server.gamedata.store import FactStore

Beneficiary = Literal["any", "self", "other_ally", "all_allies", "enemy"]
VariantMode = Literal["latest", "base", "all"]
Aggregate = Literal["max", "sum"]


class QueryError(ValueError):
    """查询参数不合法（由上层转换成澄清）。"""


class AmbiguousQuery(QueryError):
    """说法对应多个效果，需要澄清；candidates 为 (效果键, 中文名)。"""

    def __init__(self, message: str, candidates: list[tuple[str, str]]):
        super().__init__(message)
        self.candidates = candidates


class NotFound(QueryError):
    """找不到对象；suggestions 为相近的真实名称（可作为澄清选项）。"""

    def __init__(self, message: str, suggestions: list[str] | None = None):
        super().__init__(message)
        self.suggestions = suggestions or []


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
    turns: int | None = None  # 持续回合（-1 不限；None 无此概念）
    count: int | None = None  # 生效次数（-1 不限）
    trigger_window_turns: int | None = None  # 条件触发的生效窗口回合（如「3 回合内出卡后」）
    target_traits: tuple[int, ...] = ()  # 作用对象的特性筛选（如梅芙「仅男性队友」；负数为不具有该特性）
    target_groups: tuple[tuple[int, ...], ...] = ()  # 作用对象须同时具有的特性组（如「秩序且善」）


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


def _selected_variants(
    store: FactStore, mode: VariantMode, limit_count: int | None = None
) -> set[tuple[int, str, int]]:
    """按版本策略选出技能版本。

    limit_count：只保留解锁条件 cond_limit_count ≤ 该值的版本（从者为灵基 0–4，礼装 0=未满破、4=满破）；
    None 表示不限制（满灵基 / 满破）。随后 latest 取每个槽位最高 priority，base 取最低。
    """
    candidates = {
        key: v for key, v in store.variants.items() if limit_count is None or v.cond_limit_count <= limit_count
    }
    if mode == "all":
        return set(candidates)
    best: dict[tuple[int, str, int], int] = {}
    for v in candidates.values():
        slot = (v.entity_id, v.source, v.num)
        cur = best.get(slot)
        if cur is None or (v.priority > cur if mode == "latest" else v.priority < cur):
            best[slot] = v.priority
    return {key for key, v in candidates.items() if best[(v.entity_id, v.source, v.num)] == v.priority}


def find_entities(
    store: FactStore,
    catalog: EffectCatalog,
    effect: str,
    *,
    kind: EntityKind | None = None,
    sources: tuple[SourceKind, ...] | None = None,
    beneficiary: Beneficiary | None = None,
    min_value: float | None = None,
    max_value: float | None = None,
    level: int = 10,
    np_level: int = 1,
    overcharge: int = 1,
    variant: VariantMode = "latest",
    limit_count: int | None = None,
    aggregate: Aggregate | None = None,
    include_unknown_target: bool = False,
    include_triggered: bool = True,
) -> list[Match]:
    """按效果筛选实体。

    参数优先级：调用方显式传入 > 查询预设（如「自充」）> 默认值。

    Args:
        effect: 效果键、中文别名或查询预设名（composite 自动展开）
        kind: servant 从者（默认）/ ce 概念礼装
        sources: 技能 active / 宝具 np / 职阶技能 passive / 附加技能 append / 礼装 equip；默认按 kind 取
        beneficiary: 受益者——self 持有者本人可受益；other_ally 其他队友可受益；
            all_allies 作用于全体队友；enemy 作用于敌方
        min_value / max_value: 阈值（百分数；非百分比效果为原始值）。缺值的证据不满足阈值。
        level: 技能等级（1–10）；np_level / overcharge: 宝具等级与 OC（1–5）
        variant: latest 强化后版本；base 强化前版本；all 全部版本
        limit_count: 灵基（从者 0–4）或满破（礼装 0 未满破 / 4 满破）上限；None 不限制
        aggregate: max 取单条最大值比较阈值；sum 将多条直接效果相加（如多个技能合计充能，不含条件触发）
        include_unknown_target: 是否纳入作用对象未知的函数（默认排除并由构建诊断上报）
        include_triggered: 是否纳入条件触发子技能的效果（如「攻击后获得 NP」）
    """
    try:
        definition, preset = catalog.resolve_query(effect)
    except AmbiguousEffectName as exc:
        raise AmbiguousQuery(str(exc), [(c.key, c.name_zh) for c in exc.candidates]) from exc
    except KeyError as exc:
        raise QueryError(str(exc)) from exc
    kind = kind or preset.get("kind", "servant")
    if kind not in DEFAULT_SOURCES:
        raise QueryError(f"未知的实体类型: {kind}")
    sources = tuple(sources or preset.get("sources") or DEFAULT_SOURCES[kind])
    # L3 语义：减益（眩晕、魅惑、封技等）默认指作用于敌方；施加在自身的同类效果是副作用，不算「有这个效果」
    beneficiary = beneficiary or preset.get("beneficiary") or ("enemy" if definition.category == "debuff" else "any")
    aggregate = aggregate or preset.get("aggregate", "max")
    unknown_sources = set(sources) - set(SOURCE_KINDS)
    if unknown_sources:
        raise QueryError(f"未知的来源: {sorted(unknown_sources)}")
    if not (1 <= level <= 10 and 1 <= np_level <= 5 and 1 <= overcharge <= 5):
        raise QueryError("等级参数越界：技能 1–10，宝具等级与 OC 1–5")
    if limit_count is not None and not 0 <= limit_count <= 4:
        raise QueryError("灵基 / 满破参数越界：0–4")
    leaves = catalog.expand(definition.key)
    allowed_variants = _selected_variants(store, variant, limit_count)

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
        lv = {"level": level, "np_level": np_level, "overcharge": overcharge}
        for key in sorted(tags & leaves):
            raw = fact.field_at(catalog.effects[key].value_field, **lv)
            by_entity[fact.entity_id].append(
                Evidence(
                    effect_key=key,
                    source=fact.source,
                    skill_id=fact.owner_id,
                    skill_num=sv.num,
                    skill_name=sv.name_cn or sv.name,
                    strength_status=sv.strength_status,
                    position=fact.position,
                    func_type=fact.func_type,
                    buff_type=fact.buff.type if fact.buff else None,
                    target_type=fact.target.raw,
                    includes_self=fact.target.includes_self,
                    raw_value=raw,
                    value=catalog.value_of(key, fact, **lv),
                    is_percent=catalog.value_unit(key, fact) == "percent",
                    trigger_type=fact.trigger.buff_type if fact.trigger else None,
                    turns=fact.turn_at(level=level, np_level=np_level, overcharge=overcharge),
                    count=fact.count_at(level=level, np_level=np_level, overcharge=overcharge),
                    trigger_window_turns=fact.trigger_window_at(level=level, np_level=np_level, overcharge=overcharge),
                    target_traits=fact.functvals,
                    target_groups=fact.target_groups,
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
        if entity is None or entity.kind != kind:
            continue
        ordered = tuple(sorted(evidence, key=lambda e: (e.source, e.skill_num, e.position)))
        matches.append(Match(entity=entity, score=score, evidence=ordered))
    matches.sort(key=lambda m: (-(m.score or 0), m.entity.collection_no))
    return matches


# ── 关卡与敌人（R2） ─────────────────────────────────────────


@dataclass(frozen=True)
class EnemyView:
    """一个登场敌人及其多段血条（hp_bars[0] 为首段，后续为 shift 形态）。"""

    enemy: Enemy
    hp_bars: tuple[int, ...]
    forms: tuple[Enemy, ...]

    @property
    def total_hp(self) -> int:
        return sum(self.hp_bars)


@dataclass(frozen=True)
class QuestPhaseView:
    quest: Quest
    phase: int
    field_traits: tuple[int, ...]
    restrictions: tuple[QuestRestriction, ...]
    waves: tuple[tuple[EnemyView, ...], ...]
    unresolved_shift_npc_ids: tuple[int, ...] = ()


def find_quests(
    store: FactStore,
    *,
    name_contains: str | None = None,
    quest_type: str | None = None,
    war_id: int | None = None,
    with_detail_only: bool = False,
    limit: int = 50,
) -> list[Quest]:
    """按名称（关卡/战争，含日文原名）、类型、战争检索关卡。"""
    if limit < 1:
        raise QueryError("limit 必须为正数")
    return store.quests(
        name_contains=name_contains,
        quest_type=quest_type,
        war_id=war_id,
        with_detail_only=with_detail_only,
        limit=limit,
    )


def get_quest_phase(store: FactStore, quest_id: int, phase: int) -> QuestPhaseView:
    """取某关卡阶段的编队限制、场地特性与按波次排列的敌人（含多段血条）。

    阶段未拉取明细时抛出 QueryError（由上层转为「资料不足」），不返回空敌人列表冒充无敌人。
    """
    quest = store.quest(quest_id)
    if quest is None:
        raise QueryError(f"没有关卡 {quest_id}")
    detail = store.quest_phase(quest_id, phase)
    if detail is None:
        raise QueryError(f"关卡 {quest.name} 第 {phase} 阶段尚未同步敌人明细")
    enemies = store.enemies(quest_id, phase)
    if detail.stage_count > 0 and not enemies:
        # 国服 Atlas 导出只有关卡结构没有敌人；不能以空列表冒充「没有敌人」
        raise QueryError(f"关卡 {quest.name} 第 {phase} 阶段：该区服数据未提供敌人明细")
    by_wave: dict[int, list[Enemy]] = defaultdict(list)
    for e in enemies:
        by_wave[e.wave].append(e)
    unresolved: list[int] = []
    waves: list[tuple[EnemyView, ...]] = []
    for wave in sorted(by_wave):
        members = by_wave[wave]
        shift_by_npc = {e.npc_id: e for e in members if e.deck == "shift"}
        views = []
        for e in sorted((m for m in members if m.deck != "shift"), key=lambda m: m.deck_id):
            forms = [e]
            for npc in e.shift_npc_ids:
                nxt = shift_by_npc.get(npc)
                if nxt is None:
                    unresolved.append(npc)
                    continue
                forms.append(nxt)
            views.append(EnemyView(enemy=e, hp_bars=tuple(f.hp for f in forms), forms=tuple(forms)))
        waves.append(tuple(views))
    return QuestPhaseView(
        quest=quest,
        phase=phase,
        field_traits=detail.field_traits,
        restrictions=tuple(store.restrictions(quest_id, phase)),
        waves=tuple(waves),
        unresolved_shift_npc_ids=tuple(unresolved),
    )
