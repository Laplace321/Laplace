"""Query IR 编译与执行（ADR-037）。

编译：IR（玩家用语）→ 条件树节点（L4 调用参数，内部键只在这里出现）。同一 IR 永远编译出同一计划。
执行：按节点调用 L4（find_entities / filter_entities / get_entity / 内容域查询），集合运算后渲染为全中文结果。

结果状态：
- 结果：正常返回
- 澄清：说法对应多个对象 / 效果，附候选，由 L6 追问玩家
- 暂不支持：IR 合法但能力尚未实现（关系型问题、推荐等），如实告知，不编造
- 无法执行：取值无法识别等，附中文原因，供大模型修正后重试
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import ValidationError

from server.gamedata.catalog import AmbiguousEffectName, EffectCatalog
from server.gamedata.content_query import (
    NEVER_CLOSES,
    drop_locations,
    find_events,
    find_gachas,
    find_items,
    format_time,
    get_event_shop,
    item_usage,
    materials_for,
)
from server.gamedata.entity_view import (
    entity_label,
    filter_entities,
    get_entity,
    is_transformed_np,
    np_attributes_match,
    np_form_label,
    resolve_entity,
    target_condition_text,
)
from server.gamedata.ir import AttrCond, Clause, EffectCond, Params, Query, explain_errors, parse_query
from server.gamedata.model import Entity, SkillVariant
from server.gamedata.naming import Naming
from server.gamedata.progress import PillarNotSpecified
from server.gamedata.query import (
    AmbiguousQuery,
    Evidence,
    NotFound,
    QueryError,
    choose_candidate,
    find_entities,
    find_quests,
    get_quest_phase,
    select_np_variants,
)
from server.gamedata.store import FactStore

Status = Literal["结果", "澄清", "暂不支持", "无法执行"]

REGION_KEY = {"国服": "CN", "日服": "JP"}
KIND_KEY = {"从者": "servant", "礼装": "ce"}
BENEFICIARY_KEY = {"不限": "any", "自身": "self", "其他队友": "other_ally", "全体队友": "all_allies", "敌方": "enemy"}
SOURCE_KEY = {"技能": "active", "宝具": "np", "职阶技能": "passive", "附加技能": "append", "礼装效果": "equip"}
AGGREGATE_KEY = {"取最大": "max", "多项相加": "sum"}
SOURCE_LABEL = {"active": "技能", "np": "宝具", "passive": "职阶技能", "append": "附加技能", "equip": "礼装效果"}
DEFAULT_DETAIL_SECTIONS = ("基础", "技能", "宝具", "职阶技能", "附加技能")
DEFAULT_COMPARE_SECTIONS = ("基础", "技能", "宝具")
MAX_EVIDENCE_LINES = 4


class Unsupported(Exception):
    """IR 合法，但该能力尚未实现。"""


@dataclass(frozen=True)
class Outcome:
    status: Status
    body: dict
    display: dict | None = None
    reference: dict | None = None
    selection: tuple[str, str, list[tuple[str, str]]] | None = None

    def to_dict(self) -> dict:
        return {"状态": self.status, **self.body}


@dataclass
class QueryContext:
    stores: dict[str, FactStore]  # "CN" / "JP"
    catalog: EffectCatalog
    namings: dict[str, Naming] = field(default_factory=dict)
    now: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        for region, store in self.stores.items():
            if region not in self.namings:
                ents = store.entities
                self.namings[region] = Naming.load_default(lambda i, e=ents: e[i].name_cn if i in e else None)


# ── 编译 ────────────────────────────────────────────────────


@dataclass(frozen=True)
class EffectNode:
    kwargs: dict
    label: str


@dataclass(frozen=True)
class AttrNode:
    kwargs: dict
    label: str


@dataclass(frozen=True)
class NPNode:
    card: str | None
    target: str | None
    effects: tuple[EffectNode, ...]
    label: str
    params: Params


@dataclass(frozen=True)
class BoolNode:
    op: Literal["and", "or", "not"]
    children: tuple


Node = EffectNode | AttrNode | NPNode | BoolNode


def level_kwargs(params: Params, kind: str) -> dict:
    limit_count = params.ascension if kind == "servant" else (0 if params.mlb is False else None)
    return {
        "level": params.level,
        "np_level": params.np_level,
        "overcharge": params.overcharge // 100,
        "variant": "latest" if params.version == "强化后" else "base",
        "limit_count": limit_count,
    }


def _compile_effect(cond: EffectCond, kind: str, params: Params, catalog: EffectCatalog) -> EffectNode:
    if cond.group is not None:
        raise Unsupported(f"按效果分组（「{cond.group}」）查询暂不支持，请改用具体效果名")
    if cond.beneficiary is not None and not isinstance(cond.beneficiary, str):
        raise Unsupported("按指定从者判断效果是否适用（如「能给某从者增伤」）暂不支持")
    if cond.opponent is not None:
        raise Unsupported("按指定敌人或关卡判断特攻是否命中暂不支持")
    try:
        definition, preset = catalog.resolve_query(cond.name)  # 一词多义抛 AmbiguousEffectName
    except AmbiguousEffectName:
        raise
    except KeyError as exc:
        raise QueryError(_unknown_effect_message(cond.name, catalog)) from exc
    if definition.value_kind in ("none", "reference") and (cond.min_value is not None or cond.max_value is not None):
        raise QueryError(f"「{cond.name}」没有数值，不能设置「最小值」「最大值」，请删除这两项")
    kwargs: dict = {"effect": cond.name, "kind": kind, **level_kwargs(params, kind)}
    if cond.beneficiary is not None:
        kwargs["beneficiary"] = BENEFICIARY_KEY[cond.beneficiary]
    if cond.sources:
        kwargs["sources"] = tuple(SOURCE_KEY[s] for s in cond.sources)
    if cond.aggregate:
        kwargs["aggregate"] = AGGREGATE_KEY[cond.aggregate]
    if cond.min_value is not None:
        kwargs["min_value"] = cond.min_value
    if cond.max_value is not None:
        kwargs["max_value"] = cond.max_value
    if not cond.include_triggered:
        kwargs["include_triggered"] = False
    if preset.get("kind") and preset["kind"] != kind:
        raise QueryError(f"「{cond.name}」只适用于{'礼装' if preset['kind'] == 'ce' else '从者'}")
    name = definition.display_name or definition.name_zh
    parts = [f"受益者：{cond.beneficiary}"] if cond.beneficiary else []
    if cond.sources:
        parts.append("来源：" + "、".join(cond.sources))
    if cond.aggregate:
        parts.append(cond.aggregate)
    if cond.min_value is not None:
        parts.append(f"不低于 {cond.min_value:g}")
    if cond.max_value is not None:
        parts.append(f"不高于 {cond.max_value:g}")
    label = f"效果「{cond.name}」" + (f"（{name}；{'，'.join(parts)}）" if parts or name != cond.name else "")
    return EffectNode(kwargs, label)


def _unknown_effect_message(name: str, catalog: EffectCatalog) -> str:
    """效果名不在目录中：给出最接近的可用名称，便于大模型修正。"""
    import difflib

    from server.gamedata.ir import effect_vocabulary

    vocab = effect_vocabulary(catalog)
    close = difflib.get_close_matches(name, vocab, n=5, cutoff=0.3)
    contains = [w for w in vocab if w in name or name in w][:5]
    hints = list(dict.fromkeys([*contains, *close]))[:5]
    return f"效果目录中没有「{name}」" + (f"，可用的相近说法：{'、'.join(hints)}" if hints else "")


def _compile_attr(cond: AttrCond, kind: str) -> AttrNode:
    kwargs: dict = {"kind": kind}
    parts = []
    for attr, key, word in (
        ("class_name", "class_name", "职阶"),
        ("rarity", "rarity", "稀有度"),
        ("np_card", "np_card", "宝具卡色"),
        ("np_target", "np_target", "宝具范围"),
        ("min_np_forms", "min_np_forms", "最少可切换宝具数"),
        ("attribute", "attribute", "属性"),
        ("gender", "gender", "性别"),
    ):
        value = getattr(cond, attr)
        if value is not None:
            kwargs[key] = value
            parts.append(f"{word}：{value}{'星' if attr == 'rarity' else ''}")
    if cond.traits:
        kwargs["traits"] = tuple(cond.traits)
        parts.append("特性：" + "、".join(cond.traits))
    return AttrNode(kwargs, "，".join(parts))


def compile_clause(clause: Clause, kind: str, params: Params, catalog: EffectCatalog) -> Node:
    if clause.effect is not None:
        return _compile_effect(clause.effect, kind, params, catalog)
    if clause.attr is not None:
        node = _compile_attr(clause.attr, kind)
        if clause.attr.np_card or clause.attr.np_target or clause.attr.min_np_forms:
            lv = level_kwargs(params, kind)
            node.kwargs.update(variant=lv["variant"], limit_count=lv["limit_count"])
        return node
    if clause.np is not None:
        if kind != "servant":
            raise QueryError("「同一宝具」只适用于从者")
        cond = clause.np
        effects = tuple(
            _compile_effect(e.model_copy(update={"sources": ["宝具"]}), kind, params, catalog) for e in cond.effects
        )
        parts = [
            f"宝具卡色：{cond.np_card}" if cond.np_card else "",
            f"宝具范围：{cond.np_target}" if cond.np_target else "",
        ]
        label = "同一宝具（" + "；".join([*(p for p in parts if p), *(e.label for e in effects)]) + "）"
        return NPNode(cond.np_card, cond.np_target, effects, label, params)
    if clause.all_of is not None:
        return BoolNode("and", tuple(compile_clause(c, kind, params, catalog) for c in clause.all_of))
    if clause.any_of is not None:
        return BoolNode("or", tuple(compile_clause(c, kind, params, catalog) for c in clause.any_of))
    children = tuple(compile_clause(c, kind, params, catalog) for c in clause.none_of or ())
    return BoolNode("not", children)


def describe_node(node: Node) -> str:
    if isinstance(node, EffectNode | AttrNode | NPNode):
        return node.label
    inner = [describe_node(c) for c in node.children]
    if node.op == "and":
        return "；".join(inner) if len(inner) > 1 else inner[0]
    if node.op == "or":
        return "满足其一：" + " / ".join(inner)
    return "排除：" + " / ".join(inner)


# ── 执行：条件树 ──────────────────────────────────────────────


@dataclass(frozen=True)
class Hit:
    score: float | None = None
    evidence: tuple[Evidence, ...] = ()
    forms: tuple[SkillVariant, ...] = ()


Hits = dict[int, Hit]


def _effect_matches(node: EffectNode, store: FactStore, ctx: QueryContext):
    matches = find_entities(store, ctx.catalog, **node.kwargs)
    if not matches and ("min_value" in node.kwargs or "max_value" in node.kwargs):
        _check_threshold_applies(node, store, ctx)
    return matches


def _combine(hits: list[Hit], *, highest: bool = False) -> Hit:
    scores = [hit.score for hit in hits if hit.score is not None]
    return Hit(
        (max(scores) if highest else scores[0]) if scores else None,
        tuple(e for hit in hits for e in hit.evidence),
        tuple(dict.fromkeys(f for hit in hits for f in hit.forms)),
    )


def _eval_np(node: NPNode, store: FactStore, ctx: QueryContext, naming: Naming) -> Hits:
    if not node.effects:
        return _eval(_compile_np_attr(node), store, ctx, naming, "servant")
    # 先保留 (从者, 形态) 作为连接键；全部谓词满足后才投影回从者。
    parts = [
        {
            (m.entity.id, ev.form): Hit(ev.score, ev.evidence, (ev.form,))
            for m in _effect_matches(effect, store, ctx)
            for ev in m.np_matches
        }
        for effect in node.effects
    ]
    by_entity: dict[int, list[Hit]] = defaultdict(list)
    for key in parts[0]:
        entity_id, form = key
        if np_attributes_match(form, node.card, node.target) and all(key in p for p in parts[1:]):
            by_entity[entity_id].append(_combine([p[key] for p in parts]))
    return {entity_id: _combine(forms, highest=True) for entity_id, forms in by_entity.items()}


def _compile_np_attr(node: NPNode) -> AttrNode:
    lv = level_kwargs(node.params, "servant")
    return AttrNode(
        {
            "kind": "servant",
            "np_card": node.card,
            "np_target": node.target,
            "variant": lv["variant"],
            "limit_count": lv["limit_count"],
        },
        node.label,
    )


def _eval(node: Node, store: FactStore, ctx: QueryContext, naming: Naming, kind: str) -> Hits:
    if isinstance(node, EffectNode):
        return {
            m.entity.id: Hit(m.score, m.evidence, tuple(ev.form for ev in m.np_matches))
            for m in _effect_matches(node, store, ctx)
        }
    if isinstance(node, NPNode):
        return _eval_np(node, store, ctx, naming)
    if isinstance(node, AttrNode):
        try:
            attrs = dict(node.kwargs)
            card, target = attrs.pop("np_card", None), attrs.pop("np_target", None)
            mode, limit_count = attrs.pop("variant", "latest"), attrs.pop("limit_count", None)
            min_forms = attrs.pop("min_np_forms", None)
            if min_forms is not None:
                if kind != "servant":
                    raise Unsupported("可切换宝具数只适用于从者")
                if mode != "latest":
                    raise Unsupported("可切换宝具数按当前可用形态统计，请使用强化后版本")
                if not store.has_canonical_np_variants:
                    raise Unsupported("此区服的资料尚未更新到可统计宝具形态的版本")
            entities = filter_entities(store, naming, limit=1_000_000, **attrs)
            if not (card or target or min_forms):
                return {e.id: Hit() for e in entities}
            hits = {}
            for entity in entities:
                forms = tuple(
                    f
                    for f in select_np_variants(store, entity.id, mode, limit_count)
                    if np_attributes_match(f, card, target)
                )
                if len(forms) >= (min_forms or 1):
                    hits[entity.id] = Hit(forms=forms)
            return hits
        except QueryError as exc:
            hint = _misplaced_traits(node.kwargs.get("traits", ()), store, naming)
            raise QueryError(f"{exc}；{hint}" if hint else str(exc)) from exc
    parts = [_eval(c, store, ctx, naming, kind) for c in node.children]
    if node.op == "and":
        keys = set(parts[0]).intersection(*parts[1:])
        return {k: _combine([p[k] for p in parts]) for k in keys}
    union: dict[int, list[Hit]] = defaultdict(list)
    for p in parts:
        for k, hit in p.items():
            union[k].append(hit)
    if node.op == "or":
        return {k: _combine(hits, highest=True) for k, hits in union.items()}
    return {e.id: Hit() for e in store.entities.values() if e.kind == kind and e.id not in union}


def _check_threshold_applies(node: EffectNode, store: FactStore, ctx: QueryContext) -> None:
    """阈值条件下无结果时：若该效果本身没有数值（如闪避、无敌），说明阈值写错而不是「没有」。"""
    loose = {k: v for k, v in node.kwargs.items() if k not in ("min_value", "max_value")}
    matches = find_entities(store, ctx.catalog, **loose)
    if matches and all(m.score is None for m in matches):
        raise QueryError(f"「{node.kwargs['effect']}」没有数值，不能设置「最小值」「最大值」，请删除这两项")


def _misplaced_traits(words, store: FactStore, naming: Naming) -> str:
    """把职阶、性别、属性写进了「特性」时，指出应写的字段（词表来自命名规则，不硬编码）。"""
    owners: dict[str, str] = {}
    for key in {e.class_name for e in store.entities.values()}:
        name = naming.class_name(key)
        if name:
            owners[name] = owners[name.rstrip("阶")] = "职阶"
    for kind, field_name in (("gender", "性别"), ("attribute", "属性")):
        for key in naming.enum_keys(kind):
            name = naming.enum(kind, key)
            if name:
                owners[name] = field_name
    hints = [f"「{w}」应写在「{owners[w]}」中" for w in words if w in owners]
    return "；".join(hints)


# ── 渲染 ────────────────────────────────────────────────────


def _value_text(value: float | None, is_percent: bool) -> str | None:
    if value is None:
        return None
    return f"{value:g}%" if is_percent else f"{value:g}"


def _skill_ref(ev: Evidence) -> str:
    label = SOURCE_LABEL.get(ev.source, "效果")
    if ev.source in ("active", "append"):
        label += str(ev.skill_num)
    name = ev.skill_name if ev.skill_name and not ev.skill_name.isascii() else None
    return f"{label}「{name}」" if name else label


def evidence_line(ev: Evidence, catalog: EffectCatalog, naming: Naming, np_label: str | None = None) -> str:
    eff = catalog.effects[ev.effect_key]
    source = f"宝具「{np_label}」" if np_label else _skill_ref(ev)
    parts = [f"{source}：{eff.display_name or eff.name_zh}"]
    value = _value_text(ev.value, ev.is_percent)
    if value:
        parts[0] += f" {value}"
    parts.append(f"对象：{naming.target(ev.target_type) or '特定对象'}")
    if ev.target_traits or ev.target_groups:
        parts.append(f"仅对{target_condition_text(naming, ev.target_traits, ev.target_groups)}生效")
    if ev.turns and ev.turns > 0:
        parts.append(f"{ev.turns}回合")
    if ev.count and ev.count > 0:
        parts.append(f"{ev.count}次")
    if ev.trigger_type:
        timing = naming.trigger(ev.trigger_type) or "满足条件时发动"
        window = ev.trigger_window_turns
        parts.append(f"触发：{timing}" + (f"（{window}回合内）" if window and window > 0 else ""))
    return "，".join(parts)


def _servant_facts(entity: Entity, store, naming: Naming, *, matched_np: bool) -> dict:
    """列表中从者的客观定位：宝具卡色与范围、打手 / 辅助、在共享队伍中的出场支数（不含主观评价）。"""
    from server.calc.roles import SUPPORT_MIN_SCORE, profile
    from server.gamedata.chaldea_teams import usage_counts

    out: dict = {}
    prof = None
    if not matched_np:
        try:
            prof = profile(store, entity.id)
        except Exception:  # noqa: BLE001 — 资料不全时只少这几项
            pass
    if prof is not None and prof.np_card:
        card = naming.card(prof.np_card) or ""
        out["宝具"] = f"{card}{'全体' if prof.aoe else '单体'}" if prof.deals_damage else f"{card}辅助"
        helps = bool(prof.support) and max(prof.support.values()) >= SUPPORT_MIN_SCORE
        if prof.is_attacker:
            out["定位"] = "打手（兼有队友增益）" if helps else "打手"
        elif helps:
            out["定位"] = "辅助"
    used = usage_counts().get(entity.id)
    if used:
        out["共享队伍出场"] = f"{used} 支"
    return out


def _entity_row(entity: Entity, hit: Hit, ctx: QueryContext, naming: Naming, store=None) -> dict:
    row: dict = {"名称": entity_label(entity, naming), "稀有度": f"{entity.rarity}星"}
    if store is not None and entity.kind == "servant":
        row |= _servant_facts(entity, store, naming, matched_np=bool(hit.forms))
    labels = {
        f.id: np_form_label(f, naming, transformed=store is not None and is_transformed_np(store, f)) for f in hit.forms
    }
    if labels:
        row["命中的宝具"] = list(dict.fromkeys(labels.values()))
    if hit.score is not None and hit.evidence:
        row["数值"] = _value_text(hit.score, hit.evidence[0].is_percent)
    if hit.evidence:
        lines = list(
            dict.fromkeys(
                evidence_line(e, ctx.catalog, naming, labels.get(e.skill_id) if e.source == "np" else None)
                for e in hit.evidence
            )
        )
        row["依据"] = lines[:MAX_EVIDENCE_LINES]
        if len(lines) > MAX_EVIDENCE_LINES:
            row["依据"].append(f"另有{len(lines) - MAX_EVIDENCE_LINES}条")
    return row


def _conditions_note(params: Params, kind: str, region_note: str) -> str:
    if kind == "ce":
        level = "满破" if params.mlb is not False else "未满破"
    else:
        level = f"技能{params.level}级，宝具等级{params.np_level}、充能{params.overcharge}%，{params.version}版本"
        if params.ascension is not None:
            level += f"，灵基不超过第{params.ascension}阶段"
    return f"{level}；{region_note}"


# ── 入口 ────────────────────────────────────────────────────


def _store_for(ctx: QueryContext, params: Params) -> tuple[str, FactStore, str]:
    wanted = "JP" if params.cn_unreleased else REGION_KEY[params.region]
    label = "日服" if params.cn_unreleased else params.region
    if wanted in ctx.stores:
        return wanted, ctx.stores[wanted], f"{label}数据"
    other = next(iter(ctx.stores))
    return other, ctx.stores[other], f"{params.region}数据暂不可用，以下为{'国服' if other == 'CN' else '日服'}数据"


def run(raw: dict | str | Query, ctx: QueryContext, box=None, *, previous_result: dict | None = None) -> Outcome:
    """校验并执行一份 IR，返回中文结果。不会抛出 L4 异常。box 为会话内导入的玩家持有数据（可选）。"""
    try:
        query = raw if isinstance(raw, Query) else parse_query(raw)
    except ValidationError as exc:
        return Outcome("无法执行", {"原因": explain_errors(exc)})
    try:
        return _dispatch(query, ctx, box, previous_result)
    except Unsupported as exc:
        return Outcome("暂不支持", {"原因": str(exc)})
    except AmbiguousEffectName as exc:
        return Outcome(
            "澄清",
            {"问题": f"「{exc.name}」可能指以下几种效果，想查哪一种？", "候选": [c.name_zh for c in exc.candidates]},
            selection=("effect", exc.name, [(c.key, c.name_zh) for c in exc.candidates]),
        )
    except NotFound as exc:
        if exc.suggestions:  # 找不到但有相近的真实名称：请玩家确认，而不是让大模型猜
            return Outcome("澄清", {"问题": f"{exc}，你是不是想找：", "候选": exc.suggestions})
        return Outcome("无法执行", {"原因": [str(exc)]})
    except AmbiguousQuery as exc:
        return Outcome(
            "澄清",
            {"问题": f"{exc}，想查哪一个？", "候选": [label for _, label in exc.candidates]},
            selection=(*exc.selection, exc.candidates) if exc.selection else None,
        )
    except PillarNotSpecified as exc:
        return Outcome(
            "澄清",
            {"问题": f"{exc.group}要查哪一根柱子？", "候选": [label for _, label in exc.candidates]},
            selection=("pillar", exc.query, [(str(key), label) for key, label in exc.candidates]),
        )
    except (QueryError, KeyError) as exc:
        return Outcome("无法执行", {"原因": [str(exc).strip("'\"")]})


def _dispatch(q: Query, ctx: QueryContext, box=None, previous_result: dict | None = None) -> Outcome:
    region, store, region_note = _store_for(ctx, q.params)
    naming = ctx.namings[region]
    if q.intent == "计算" and q.calc is not None:
        if q.calc.kind == "首回合NP":
            return _np_calc(q, store, naming, region_note)
        if q.calc.kind == "伤害":
            return _damage_calc(q, ctx, region, store, naming, region_note)
        if q.calc.kind == "周回":
            return _farm_calc(q, ctx, region, store, naming, region_note)
        if q.calc.bond_equipment_followup:
            return _compare_bond_equipment(q, ctx, box, previous_result)
        return _bond_calc(q, store, naming, region_note, box)
    if q.intent == "推荐" or q.recommend is not None:
        rec = q.recommend
        if rec is not None:
            # 兼容旧规划：戴冠战首问最高羁绊应比较共享队伍的实际配置。
            legacy_coronation_rank = (
                rec.goal == "羁绊最大"
                and not rec.bond_scope
                and rec.quest
                and any(word in rec.quest for word in ("戴冠", "冠位战"))
                and not (rec.no_bond_ce or rec.cost_cap is not None or rec.teapot)
            )
            if rec.bond_scope == "当前关卡" or legacy_coronation_rank:
                if not (rec.quest or rec.event):
                    return Outcome("澄清", {"问题": "请告诉我要比较哪个关卡的共享队伍。", "候选": []})
                if rec.no_bond_ce or rec.cost_cap is not None or rec.teapot or q.conditions is not None:
                    raise Unsupported("暂不能在共享队伍羁绊排名中核验这些额外限制")
                rec = rec.model_copy(update={"bond_scope": "当前关卡"})
                return _farm_recommend(q.model_copy(update={"recommend": rec}), ctx, region, store, naming, region_note)
        if rec is not None and (
            rec.bond_scope
            or rec.team_scope == "已展示"
            or ((rec.team_scope or rec.member_conditions) and not (rec.quest or rec.event))
        ):
            if not previous_result or "matched" not in previous_result:
                return Outcome("澄清", {"问题": "请先告诉我要查哪个关卡的共享队伍。", "候选": []})
            if rec.bond_scope == "范围待确认":
                scope = choose_candidate(
                    "team_scope",
                    rec.bond_scope,
                    "要比较全部匹配的队伍，还是只比较刚才展示的队伍",
                    [("全部匹配", "全部匹配"), ("已展示", "已展示")],
                )
                rec = rec.model_copy(update={"bond_scope": scope})
                q = q.model_copy(update={"recommend": rec})
            old_region = previous_result["region"]
            if ("region" in q.params.model_fields_set or q.params.cn_unreleased) and region != old_region:
                return Outcome("澄清", {"问题": "区服与上一轮不同，请先查询该区服的共享队伍。", "候选": []})
            if old_region not in ctx.stores:
                return Outcome("澄清", {"问题": "上一轮的区服数据暂不可用，请重新查询队伍。", "候选": []})
            old_note = "日服数据" if old_region == "JP" else "国服数据"
            try:
                return _farm_recommend(
                    q, ctx, old_region, ctx.stores[old_region], ctx.namings[old_region], old_note, previous_result
                )
            except QueryError as exc:
                return Outcome("澄清", {"问题": str(exc), "候选": []})
        if rec is not None and rec.goal == "羁绊最大":
            return _bond_max(q, store, naming, region_note, box)
        if rec is not None and (rec.quest or rec.event) and (rec.goal == "通关" or rec.turns):
            return _farm_recommend(q, ctx, region, store, naming, region_note)
        raise Unsupported("请告诉我要在哪个关卡通关（周回本），我会推荐能 3T 的编队；也可以给出你的编队让我验证")
    if q.target_kind in KIND_KEY:
        kind = KIND_KEY[q.target_kind]
        if q.intent == "详情":
            return _entity_detail(q, ctx, region, store, naming, kind, region_note)
        if q.intent == "对比":
            return _entity_compare(q, ctx, store, naming, kind, region_note)
        return _entity_list(q, ctx, store, naming, kind, region_note)
    handler = {"关卡": _quests, "活动": _events, "卡池": _gachas, "道具": _items}[q.target_kind]
    return handler(q, ctx, region, store, naming, region_note)


def _entity_compare(q: Query, ctx: QueryContext, store, naming, kind, region_note) -> Outcome:
    entities = [resolve_entity(store, name, kind=kind, naming=naming) for name in q.names]
    views = [_get_view(q, ctx, store, naming, kind, e.id, DEFAULT_COMPARE_SECTIONS) for e in entities]
    conditions = _conditions_note(q.params, kind, region_note)
    body = {
        "查询": "对比：" + "、".join(entity_label(e, naming) for e in entities),
        "对比": views,
        "条件": conditions,
    }
    display = None
    if kind == "servant":
        cards = [
            {k: v for k, v in view.items() if k in ("名称", "技能", "宝具")}
            | {
                "头像": _face_url(e, store),
                "职阶": naming.class_name(e.class_name) or "特殊职阶",
                "稀有度": f"{e.rarity}星",
            }
            for e, view in zip(entities, views, strict=True)
        ]
        display = {"类型": "从者对比", "项目": cards, "条件": conditions}
    elif kind == "ce":
        cards = [
            {k: v for k, v in view.items() if k in ("名称", "基础", "礼装效果")} | {"头像": _face_url(e, store)}
            for e, view in zip(entities, views, strict=True)
        ]
        display = {"类型": "礼装对比", "项目": cards, "条件": conditions}
    return Outcome("结果", body, display)


def _get_view(q: Query, ctx: QueryContext, store, naming, kind, name, sections) -> dict:
    lv = level_kwargs(q.params, kind)
    wanted = tuple(s for s in (q.sections or sections) if s in DEFAULT_DETAIL_SECTIONS) or ("基础",)
    return get_entity(store, ctx.catalog, naming, name, kind=kind, sections=wanted, **lv)


def _entity_detail(q: Query, ctx: QueryContext, region, store, naming, kind, region_note) -> Outcome:
    name = q.names[0]
    note = region_note
    try:
        entity = resolve_entity(store, name, kind=kind, naming=naming)
    except AmbiguousQuery:
        raise
    except QueryError:
        other = "JP" if region == "CN" else "CN"
        if other not in ctx.stores:
            raise
        entity = resolve_entity(ctx.stores[other], name, kind=kind, naming=ctx.namings[other])
        store, naming = ctx.stores[other], ctx.namings[other]
        note = f"{q.params.region}尚未实装，以下为{'日服' if other == 'JP' else '国服'}数据"
    view = _get_view(q, ctx, store, naming, kind, entity.id, DEFAULT_DETAIL_SECTIONS)
    if q.sections and "素材" in q.sections and kind == "servant":
        mats, qp = materials_for(store, entity.id)
        _, qp_asc = materials_for(store, entity.id, skill_to=1)
        _, qp_skill = materials_for(store, entity.id, ascension=False)
        view["素材"] = {
            "道具": [{"名称": m.item_name, "数量": m.amount} for m in mats],
            "QP": {"合计": qp, "其中灵基再临": qp_asc, "其中三个技能 1→10 级": qp_skill},
            "范围": "灵基再临全部 + 三个技能 1→10 级",
        }
    if kind == "servant":
        from server.gamedata.chaldea_teams import team_total, usage_counts

        used, total = usage_counts().get(entity.id, 0), team_total()
        if total:
            view["社区共享队伍出场"] = (
                f"在已收录的 {total} 支 Chaldea 共享队伍（冠位戴冠战与活动最终本）中出现 {used} 支"
            )
    view["数据说明"] = note
    card_type = {"servant": "从者", "ce": "礼装"}.get(kind)
    display = {"类型": card_type, "项目": [view | {"头像": _face_url(entity, store)}]} if card_type else None
    return Outcome("结果", view, display)


def _face_url(entity: Entity, store: FactStore) -> str:
    region = "JP" if store.snapshot().get("region") == "JP" else "CN"
    return f"https://static.atlasacademy.io/{region}/Faces/f_{entity.id}0.png"


MAX_INTRO_CARDS = 3  # 列表带详情的上限：卡片要展开技能与宝具，数量多了篇幅失控


def _intro_details(q: Query, ctx: QueryContext, store, naming, kind, entity: Entity) -> dict:
    """列表中的一项补上详情分组（技能、宝具等），沿用详情卡片的展示字段。"""
    # 「介绍」给全部分组，不依赖规划写了哪几项
    lv = level_kwargs(q.params, kind)
    view = get_entity(store, ctx.catalog, naming, entity.id, kind=kind, sections=DEFAULT_DETAIL_SECTIONS, **lv)
    return {k: v for k, v in view.items() if k in DEFAULT_DETAIL_SECTIONS}


def _entity_list(q: Query, ctx: QueryContext, store, naming, kind, region_note) -> Outcome:
    entities = store.entities
    if q.conditions is not None:
        node = compile_clause(q.conditions, kind, q.params, ctx.catalog)
        hits = _eval(node, store, ctx, naming, kind)
        query_desc = describe_node(node)
    else:  # 只按「国服未实装」列出
        hits = {k: Hit() for k, e in entities.items() if e.kind == kind and e.collection_no > 0}
        query_desc = "全部"
    if q.params.cn_unreleased:
        cn = ctx.stores.get("CN")
        if cn is None:
            raise Unsupported("国服数据暂不可用，无法判断哪些尚未实装")
        hits = {k: v for k, v in hits.items() if k not in cn.entities}
        query_desc += "；日服已实装、国服尚未实装"
    rows = [(entities[k], h) for k, h in hits.items() if k in entities and entities[k].kind == kind]
    has_effect = q.conditions is not None and bool(q.conditions.effects())
    by = q.sort.by if q.sort else ("效果数值" if has_effect else "图鉴编号")
    order = (q.sort.order if q.sort else None) or ("升序" if by == "图鉴编号" else "降序")
    desc = order == "降序"
    if by == "效果数值":
        rows.sort(key=lambda r: (r[1].score is None, (r[1].score or 0) * (-1 if desc else 1), r[0].collection_no))
    elif by == "稀有度":
        rows.sort(key=lambda r: (-r[0].rarity if desc else r[0].rarity, r[0].collection_no))
    else:
        rows.sort(key=lambda r: -r[0].collection_no if desc else r[0].collection_no)
    body: dict = {
        "查询": query_desc,
        "条件": _conditions_note(q.params, kind, region_note),
        "总数": len(rows),
    }
    if q.verify_servant is not None:
        entity = resolve_entity(store, q.verify_servant, kind="servant", naming=naming)
        hit = hits.get(entity.id)
        body["点名核对"] = (
            {**_entity_row(entity, hit, ctx, naming, store), "符合条件": "是"}
            if hit is not None
            else {"名称": entity_label(entity, naming), "符合条件": "否"}
        )
    display = None
    if q.intent == "列表":
        body["结果"] = [_entity_row(e, h, ctx, naming, store) for e, h in rows[: q.limit]]
        if kind == "servant":
            from server.gamedata.chaldea_teams import team_total

            cards = [
                # 卡片另有职阶一栏，名称不再带「（剑阶）」；同名从者靠职阶栏区分
                row
                | {
                    "名称": entity.name_cn or row["名称"],
                    "头像": _face_url(entity, store),
                    "职阶": naming.class_name(entity.class_name),
                }
                for (entity, _), row in zip(rows[: q.limit], body["结果"], strict=True)
            ]
            if q.sections and q.limit <= MAX_INTRO_CARDS:  # 「最新的从者介绍」：卡片带可展开的技能、宝具
                for (entity, _), card, result in zip(rows[: q.limit], cards, body["结果"], strict=True):
                    details = _intro_details(q, ctx, store, naming, kind, entity)
                    card.update(details)
                    result.update(details)  # 回答也要能介绍技能与宝具
            display = {"类型": "从者列表", "项目": cards, "总数": len(rows), "条件": body["条件"]}
            total = team_total()
            if total:
                body["共享队伍出场说明"] = (
                    f"在已收录的 {total} 支 Chaldea 共享队伍（冠位戴冠战与活动最终本）中出现的支数"
                )
        elif kind == "ce":
            cards = [
                # 礼装名称不再带「（概念礼装）」；日服尚无中文名时回退日文原名
                row | {"名称": entity.name_cn or entity.name or row["名称"], "头像": _face_url(entity, store)}
                for (entity, _), row in zip(rows[: q.limit], body["结果"], strict=True)
            ]
            display = {"类型": "礼装列表", "项目": cards, "总数": len(rows), "条件": body["条件"]}
        if len(rows) > q.limit:
            body["说明"] = f"共{len(rows)}个，按{by}{'降序' if desc else '升序'}列出前{q.limit}个"
    else:
        body["示例"] = [entity_label(e, naming) for e, _ in rows[:5]]
    return Outcome("结果", body, display)


# ── 内容域 ──────────────────────────────────────────────────


def _pick(target: str, name: str, candidates: list, label: Callable, exact: Callable) -> object:
    """名称检索结果 → 唯一对象；完全匹配优先；多个候选抛 AmbiguousQuery；没有抛 NotFound。"""
    if not candidates:
        raise NotFound(f"没有找到「{name}」")
    exact_hits = [c for c in candidates if exact(c)]
    pool = exact_hits or candidates
    distinct = {}
    for candidate in pool:
        distinct.setdefault(label(candidate), candidate)
    if len(distinct) > 1:
        choices = [(str(obj.id), label) for label, obj in list(distinct.items())[:10]]
        key = choose_candidate(target, name, f"「{name}」对应多个对象", choices)
        return next(obj for obj in pool if str(obj.id) == key)
    return pool[0]


def _quests(q: Query, ctx: QueryContext, region, store, naming, region_note) -> Outcome:
    keyword = q.names[0] if q.names else None
    if q.quest_category:
        from server.gamedata.quest_terms import matches, resolve_term

        category = resolve_term(q.quest_category)
        if category is None:
            raise NotFound(f"不认识的关卡类别「{q.quest_category}」")
        quests = [x for x in find_quests(store, name_contains=keyword, limit=100000) if matches(x, category)]
        rows = [
            {"名称": x.name, "所属": x.war_name, "推荐等级": x.recommend_lv, "体力": x.consume}
            for x in sorted(quests, key=lambda x: -x.opened_at)
        ]
        cond = f"类别：{category}；{region_note}"
        return Outcome("结果", {"总数": len(rows), "结果": rows[: q.limit], "条件": cond})
    if q.intent in ("列表", "计数"):
        quests = find_quests(store, name_contains=keyword, limit=max(q.limit, 50) if q.intent == "计数" else q.limit)
        if not quests and keyword:
            raise NotFound(f"没有找到名称含「{keyword}」的关卡", _quest_suggestions(store, keyword))
        rows = [{"名称": x.name, "所属": x.war_name, "体力": x.consume} for x in quests]
        return Outcome("结果", {"总数": len(rows), "结果": rows[: q.limit], "条件": region_note})
    quests = find_quests(store, name_contains=keyword, limit=30)
    if not quests and keyword:
        from server.gamedata.coronation import resolve_coronation

        cq = resolve_coronation(store, naming, keyword)  # 「冠位戴冠战狂阶最终本」等说法
        if cq is not None:
            quests, keyword = [cq], cq.name
    if not quests:
        raise NotFound(f"没有找到关卡「{keyword}」", _quest_suggestions(store, keyword))
    quest = _pick("quest", keyword, quests, lambda x: f"{x.name}（{x.war_name}）", lambda x: x.name == keyword)
    phases = quest.phases_with_enemies or quest.phases
    phase = q.phase or (max(phases) if phases else 1)
    note = region_note
    try:
        view = get_quest_phase(store, quest.id, phase)
    except QueryError:
        if region == "CN" and "JP" in ctx.stores:  # 国服导出没有敌人明细，关卡 ID 与日服一致
            view = get_quest_phase(ctx.stores["JP"], quest.id, phase)
            store, naming = ctx.stores["JP"], ctx.namings["JP"]
            note = "国服数据未提供敌人明细，以下敌人为日服数据"
        else:
            raise
    waves = []
    for i, wave in enumerate(view.waves, 1):
        members = []
        for ev in wave:
            e = ev.enemy
            servant = store.entities.get(e.svt_id)
            named = [n for n in (naming.trait(t) for t in e.traits) if n]
            members.append(
                {
                    "名称": (servant.name_cn if servant and servant.name_cn else e.name),
                    "职阶": naming.class_name(e.class_name) or "特殊职阶",
                    "HP": "→".join(str(h) for h in ev.hp_bars),
                    "特性": list(dict.fromkeys(named))[:12],
                }
            )
        waves.append({"波次": i, "敌人": members})
    body = {
        "关卡": quest.name,
        "所属": quest.war_name,
        "阶段": phase,
        "体力": quest.consume,
        "场地特性": [n for n in (naming.trait(t) for t in view.field_traits) if n],
        "编队限制": [r.name or r.notice for r in view.restrictions if r.name or r.notice],
        "波次": waves,
        "数据说明": note,
    }
    return Outcome("结果", body)


def _quest_suggestions(store: FactStore, keyword: str, limit: int = 8) -> list[str]:
    """关卡名找不到时逐步缩短关键词再检索（玩家常把关卡名说成「某某战剑阶关卡」），返回真实关卡名。"""
    for size in range(len(keyword) - 1, 1, -1):
        found = find_quests(store, name_contains=keyword[:size], limit=limit)
        if found:
            return list(dict.fromkeys(q.name for q in found))[:limit]
    return []


def _time_kwargs(q: Query, ctx: QueryContext) -> dict:
    if q.time is None:
        return {}
    if q.time.ongoing:
        return {"active_at": int(ctx.now())}
    if q.time.ongoing is False:
        raise Unsupported("「已结束」的时间筛选暂不支持，请改用月份")
    return {"year_month": q.time.month}


EVENT_QUEST_TYPES = ("eventQuest", "warBoard")


def _events(q: Query, ctx: QueryContext, region, store, naming, region_note) -> Outcome:
    keyword = q.names[0] if q.names else None
    kind = q.event_kind or ("全部" if keyword else "活动")
    found = find_events(store, name_contains=keyword, limit=1000, **_time_kwargs(q, ctx))
    if kind == "活动":
        found = [e for e in found if e.type in EVENT_QUEST_TYPES]
    elif kind == "宣传":
        found = [e for e in found if e.type not in EVENT_QUEST_TYPES]
    if q.time is not None and q.time.ongoing:
        found = [e for e in found if e.ended_at < NEVER_CLOSES]  # 常驻内容（主线、进阶关卡）不是「当前活动」
    events = found
    if q.intent == "详情":
        event = _pick("event", keyword, events, lambda e: e.name, lambda e: e.name == keyword)
        shop = get_event_shop(store, event.id)
        items = [
            {
                "兑换": "、".join(s.targets) or s.name,
                "消耗": f"{s.cost_item or '道具'}×{s.cost_amount}",
                "限购": s.limit_num or "不限",
            }
            for s in shop[:30]
        ]
        body = {
            "活动": event.name,
            "开始": format_time(store, event.started_at),
            "结束": format_time(store, event.ended_at),
            "商店": items,
            "数据说明": region_note,
        }
        if len(shop) > 30:
            body["说明"] = f"商店共{len(shop)}项，列出前30项"
        return Outcome("结果", body)
    rows = [
        {"名称": e.name, "开始": format_time(store, e.started_at), "结束": format_time(store, e.ended_at)}
        for e in events
    ]
    note = region_note + ("；只列可参与的活动，不含登录奖励与体力减半等宣传" if kind == "活动" else "")
    return Outcome("结果", {"总数": len(rows), "结果": rows[: q.limit], "条件": note})


def _gachas(q: Query, ctx: QueryContext, region, store, naming, region_note) -> Outcome:
    featured_id = None
    if q.featured:
        featured_id = resolve_entity(store, q.featured, kind="servant", naming=naming).id
    gachas = find_gachas(
        store,
        featured_entity_id=featured_id,
        name_contains=q.names[0] if q.names else None,
        limit=max(q.limit, 30),
        **_time_kwargs(q, ctx),
    )
    rows = []
    for g in gachas:
        up = [entity_label(store.entities[i], naming) for i in g.featured_svt_ids if i in store.entities]
        rows.append(
            {
                "名称": g.name,
                "开始": format_time(store, g.opened_at),
                "结束": format_time(store, g.closed_at),
                "UP从者": up,
            }
        )
    return Outcome("结果", {"总数": len(rows), "结果": rows[: q.limit], "条件": region_note})


def _items(q: Query, ctx: QueryContext, region, store, naming, region_note) -> Outcome:
    keyword = q.names[0] if q.names else ""
    if not keyword:
        raise QueryError("道具查询需要在「名称」中给出道具名")
    items = find_items(store, keyword, limit=20)
    if q.intent in ("列表", "计数"):
        rows = [{"名称": i.name_cn or i.name} for i in items]
        return Outcome("结果", {"总数": len(rows), "结果": rows[: q.limit], "条件": region_note})
    item = _pick("item", keyword, items, lambda i: i.name_cn or i.name, lambda i: keyword in (i.name, i.name_cn))
    sections = q.sections or ["掉落", "用途"]
    body: dict = {"道具": item.name_cn or item.name}
    if "掉落" in sections:
        drops = drop_locations(store, item.id, limit=q.limit)
        body["掉落"] = [
            {
                "关卡": d.quest_name,
                "所属": d.war_name,
                "体力": d.ap,
                "每个道具约需体力": d.ap_per_item,
                "样本场次": d.runs,
                "统计来源": "日服" if d.source_region == "JP" else "国服",
            }
            for d in drops
        ]
    if "用途" in sections:
        usage = item_usage(store, item.id, limit=q.limit)
        body["用途"] = [{"从者": entity_label(e, naming), "需求合计": sum(k.values())} for e, k in usage]
    body["数据说明"] = region_note
    return Outcome("结果", body)


# ── 计算（羁绊，ADR-038） ─────────────────────────────────────


def _bond_calc(q: Query, store, naming, region_note: str, box) -> Outcome:
    from server.calc.bond import BondError
    from server.calc.bond_view import servant_bond_view

    c = q.calc
    try:
        view = servant_bond_view(
            store,
            naming,
            servants=c.servants,
            quest_name=c.quest,
            ces=c.ces,
            current_level=c.current_level,
            target_level=c.target_level,
            teapot=c.teapot,
            box=box,
        )
    except BondError as exc:
        raise QueryError(str(exc)) from exc
    view["数据说明"] = region_note
    reference = {
        "bond_query": q.model_dump(mode="json", by_alias=True, exclude_none=True),
        "bond_total": view["合计单场羁绊"],
        "bond_quest": view["关卡"]["名称"],
    }
    return Outcome("结果", view, reference=reference)


def _compare_bond_equipment(q: Query, ctx: QueryContext, box, reference: dict | None) -> Outcome:
    old = (reference or {}).get("bond_query")
    if not old:
        return Outcome("澄清", {"问题": "请先告诉我想在哪一关、给哪位从者算羁绊。", "候选": []})
    if q.calc.bond_equipment_followup == "待确认礼装" or not any(q.calc.ces):
        total = reference["bond_total"]
        quest = reference["bond_quest"]
        return Outcome(
            "澄清",
            {"问题": f"上一轮在「{quest}」一场合计 {total:,} 羁绊。你想让谁带哪张礼装？", "候选": []},
        )
    base = parse_query(old)
    if any(q.calc.ces[len(base.calc.servants) :]):
        return Outcome("澄清", {"问题": "请确认上一轮队伍中由谁佩戴这张礼装。", "候选": []})
    equipment = list(base.calc.ces)
    equipment += [""] * (len(q.calc.ces) - len(equipment))
    for index, ce in enumerate(q.calc.ces):
        if ce:
            equipment[index] = ce
    calc = base.calc.model_copy(update={"ces": equipment})
    base = base.model_copy(update={"calc": calc})
    region, store, note = _store_for(ctx, base.params)
    try:
        outcome = _bond_calc(base, store, ctx.namings[region], note, box)
    except QueryError as exc:
        return Outcome("澄清", {"问题": f"{exc}。请确认礼装名称和谁佩戴。", "候选": []})
    previous = reference["bond_total"]
    current = outcome.body["合计单场羁绊"]
    outcome.body["新旧单场羁绊"] = {"原值": previous, "新值": current, "差值": current - previous}
    return outcome


def _bond_max(q: Query, store, naming, region_note: str, box) -> Outcome:
    from server.calc.bond_view import max_bond_view

    rec = q.recommend
    if not rec.quest:
        raise QueryError("请告诉我要在哪个关卡挂羁绊")
    view = max_bond_view(
        store,
        naming,
        quest_name=rec.quest,
        required=rec.must_use,
        budget=rec.cost_cap,
        teapot=rec.teapot,
        box=box,
        no_bond_ce=rec.no_bond_ce,
    )
    view["数据说明"] = region_note
    return Outcome("结果", view)


def _damage_calc(q: Query, ctx: QueryContext, region: str, store, naming, region_note: str) -> Outcome:
    from server.calc.damage_view import np_damage_view

    c = q.calc
    view = np_damage_view(
        store,
        naming,
        servants=c.servants,
        ces=c.ces,
        attacker=c.attacker,
        quest=c.quest,
        phase=q.phase,
        enemy_class=c.enemy_class,
        mystic_code=c.mystic_code,
        mystic_code_level=c.mystic_code_level,
        np_level=c.np_level,
        overcharge=c.overcharge,
        fou=c.fou,
        level=c.level,
        skill_level=c.skill_level,
        enemy_store=ctx.stores.get("JP") if region != "JP" else None,
        class_board=c.class_board,
        grand=c.grand,
        defeated=c.defeated,
    )
    view["数据说明"] = region_note
    return Outcome("结果", view)


def _farm_calc(q: Query, ctx: QueryContext, region: str, store, naming, region_note: str) -> Outcome:
    from server.calc.farm_view import farm_view

    c = q.calc
    jp = ctx.stores.get("JP") if region != "JP" else None
    if c.event and not c.quest:
        quest, event_note = _event_quest(store, jp, c.event, None)
    else:
        quest, event_note = c.quest, None
    view = farm_view(
        store,
        naming,
        servants=c.servants,
        quest=quest,
        ces=c.ces,
        mystic_code=c.mystic_code,
        mystic_code_level=c.mystic_code_level,
        np_level=c.np_level,
        phase=q.phase,
        fou=c.fou,
        enemy_store=ctx.stores.get("JP") if region != "JP" else None,
        class_board=c.class_board,
        grand=c.grand,
    )
    if event_note:
        view["活动"] = event_note
    view["数据说明"] = region_note
    return Outcome("结果", view)


def _event_quest(store, jp_store, event_text: str, level: str | None) -> tuple[int, dict]:
    """活动名 / 简称 → 该活动的周回本（默认最终本：等级最高者）。多个活动对应时追问。"""
    from server.gamedata.event_names import farming_quests, resolve_event

    event, others = resolve_event(store, event_text, jp_store=jp_store)
    if event is None:
        if others:
            choices = [(str(o.event_id), o.name) for o in others]
            key = choose_candidate("farming_event", event_text, f"「{event_text}」对应多个活动", choices)
            event = next(o for o in others if str(o.event_id) == key)
    if event is None:
        raise NotFound(f"没有找到活动「{event_text}」，或该活动没有周回本")
    quests = farming_quests([store, jp_store], event)
    chosen = next((x for x in quests if x.recommend_lv == level), None) if level else quests[0]
    if chosen is None:
        raise NotFound(f"活动「{event.name}」没有推荐等级为 {level} 的周回本", [x.recommend_lv for x in quests][:6])
    note = {
        "名称": event.name,
        "关卡": f"{chosen.name or chosen.spot_name}（推荐等级 {chosen.recommend_lv}）"
        + ("" if level else "，活动最终本"),
    }
    if event.name_jp and event.name_jp != event.name:
        note["日服名称"] = event.name_jp
        note["名称说明"] = "国服与日服是同一活动；国服约晚一年开放，活动名中的年份可能不同"
    if store.quest(chosen.id) is None:
        note["说明"] = "本服尚未开放这个活动，关卡与敌人按日服数据"
    return chosen.id, note


def _farm_recommend(
    q: Query, ctx: QueryContext, region: str, store, naming, region_note: str, previous_result: dict | None = None
) -> Outcome:
    from server.calc.farm_view import farm_recommend_view

    rec = q.recommend
    jp = ctx.stores.get("JP") if region != "JP" else None
    if previous_result is not None and not (rec.quest or rec.event):
        quest, event_note = previous_result["quest"], None
    elif rec.event and not rec.quest:
        quest, event_note = _event_quest(store, jp, rec.event, rec.quest_level)
    else:
        quest, event_note = rec.quest, None
    reference = dict(previous_result) if previous_result is not None else {"region": region}
    # 规划层已合并或替换条件，不能把明确改掉的旧限制再追加回来。
    # 单纯比较上一轮羁绊时，队伍范围由引用固定，恢复逐槽条件以重验并显示证据。
    constraints = (
        [tuple(c) for c in reference.get("member_conditions", [])]
        if rec.bond_scope and not (rec.team_scope or rec.member_conditions)
        else []
    )
    for c in rec.member_conditions:
        sid = resolve_entity(store, c.servant, kind="servant", naming=naming).id if c.servant is not None else None
        condition = (c.source, sid, c.role, c.minimum, c.maximum)
        if c.np_level is not None:
            condition += (c.np_level, c.np_level)
        if condition not in constraints:
            constraints.append(condition)
    if constraints and q.conditions is not None:
        raise Unsupported("共享队伍暂不能同时按这些从者属性或效果筛选，未放宽条件推荐")
    if constraints and ((rec.owned_only and not rec.player_servants) or rec.cost_cap is not None or rec.no_bond_ce):
        raise Unsupported("共享队伍暂不能同时核验持有情况、队伍费用或羁绊礼装限制，未放宽条件推荐")
    reference["member_conditions"] = constraints
    view = farm_recommend_view(
        store,
        naming,
        quest=quest,
        must_use=rec.must_use,
        player_servants=rec.player_servants,
        preferences=rec.preferences,
        owned_only=rec.owned_only,
        exclude=rec.exclude,
        constraints=constraints,
        member_scope=rec.team_scope,
        phase=q.phase or (previous_result["phase"] if previous_result is not None else None),
        enemy_store=jp,
        reference=reference,
        bond_scope=rec.bond_scope,
    )
    if event_note:
        view["活动"] = event_note
    if constraints and rec.turns and rec.turns != view["关卡"].get("波数"):
        raise Unsupported(f"无法在这些成员条件下核验 {rec.turns} 回合通关，未放宽条件推荐")
    if rec.turns and view["关卡"].get("波数") and rec.turns != view["关卡"]["波数"]:
        view["说明"].append(f"目前按「一回合一面」模拟（{view['关卡']['波数']} 回合），暂不支持指定 {rec.turns} 回合")
    view["数据说明"] = region_note
    # 只有共享队伍有完整的回放字段，预算及现场验证沿用原答复。
    display = {"类型": "共享队伍", **view} if "匹配队伍数" in view else None
    return Outcome("结果", view, display, reference if "matched" in reference else None)


def _np_calc(q: Query, store, naming, region_note: str) -> Outcome:
    from server.calc.np_view import first_turn_np_view

    c = q.calc
    view = first_turn_np_view(
        store,
        naming,
        servants=c.servants,
        ces=c.ces,
        attacker=c.attacker,
        mystic_code=c.mystic_code,
        mystic_code_level=c.mystic_code_level,
        append2_level=c.append2_level,
        skill_level=c.skill_level,
    )
    view["数据说明"] = region_note
    return Outcome("结果", view)
