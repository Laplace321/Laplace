"""Atlas 原始从者数据 → 原生事实。

原则：只做结构映射，不做业务解释。
- 同槽多个版本全部保留（旧逻辑按输入顺序覆盖，导致结果依赖数组顺序）
- 保留全部等级轴与原始整数
- 函数位置 position 只用于回查原始记录，业务选择不依赖顺序
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

from server.gamedata.model import (
    BuffRef,
    Entity,
    EntityDetail,
    EventBonus,
    FuncFact,
    SkillVariant,
    SourceKind,
    TraitAdd,
    TriggerRef,
)
from server.gamedata.mooncell import MooncellNames
from server.gamedata.np_variants import reachable_nps
from server.gamedata.targets import is_player_visible, target_spec

PLAYABLE_SERVANT_TYPES = frozenset({"normal", "heroine"})
_NP_SVAL_KEYS = ("svals", "svals2", "svals3", "svals4", "svals5")


@dataclass
class IngestResult:
    entities: list[Entity] = field(default_factory=list)
    variants: list[SkillVariant] = field(default_factory=list)
    facts: list[FuncFact] = field(default_factory=list)
    missing_trigger_skills: set[int] = field(default_factory=set)
    aliases: list[tuple[int, str, str]] = field(default_factory=list)  # (entity_id, 别名, 来源)
    details: list[EntityDetail] = field(default_factory=list)
    event_bonuses: list[EventBonus] = field(default_factory=list)
    query_np_variants: list[SkillVariant] = field(default_factory=list)
    query_np_form_facts: list[FuncFact] = field(default_factory=list)


def trait_ids(items: Iterable) -> tuple[int, ...]:
    """特性列表 → 带符号的特性 ID：Atlas 以 negative=true 表示「不具有该特性」，记为负数（与游戏内部约定一致）。"""
    out = []
    for t in items or ():
        if isinstance(t, dict):
            out.append(-int(t["id"]) if t.get("negative") else int(t["id"]))
        else:
            out.append(int(t))
    return tuple(out)


def _target_groups(func: dict) -> tuple[tuple[int, ...], ...]:
    """作用对象的「同时具有」特性组：日服在 overWriteTvalsList，国服该字段为空、同一内容在 script.overwriteTvals。"""
    raw = func.get("overWriteTvalsList") or (func.get("script") or {}).get("overwriteTvals") or []
    return tuple(trait_ids(g) for g in raw if g)


def _value_row(svals: list | None, key: str = "Value") -> tuple[int | None, ...]:
    return tuple(sv.get(key) if isinstance(sv, dict) else None for sv in svals or ())


def _make_fact(
    entity_id: int,
    source: SourceKind,
    owner_id: int,
    position: int,
    func: dict,
    raw_rows: list[list[dict]],
    trigger: TriggerRef | None = None,
) -> FuncFact:
    func_type = func.get("funcType", "")
    target_raw = func.get("funcTargetType", "")
    team = func.get("funcTargetTeam", "")
    buffs = func.get("buffs") or []
    buff = None
    if buffs:
        b = buffs[0]
        buff = BuffRef(
            id=int(b.get("id", 0)),
            type=b.get("type", ""),
            ck_self=trait_ids(b.get("ckSelfIndv")),
            ck_op=trait_ids(b.get("ckOpIndv")),
            vals=trait_ids(b.get("vals")),
        )
    return FuncFact(
        entity_id=entity_id,
        source=source,
        owner_id=owner_id,
        position=position,
        func_id=int(func.get("funcId", 0)),
        func_type=func_type,
        target=target_spec(target_raw),
        team=team,
        player_visible=is_player_visible(func_type, team, target_raw),
        buff=buff,
        functvals=trait_ids(func.get("functvals")),
        trait_vals=trait_ids(func.get("traitVals")),
        values=tuple(_value_row(r) for r in raw_rows),
        target_groups=_target_groups(func),
        trigger=trigger,
        turns=tuple(_value_row(r, "Turn") for r in raw_rows),
        counts=tuple(_value_row(r, "Count") for r in raw_rows),
        svals_raw=tuple(tuple(r) for r in raw_rows),
        follower_svals=(tuple(func.get("followerVals") or ()),) if func.get("followerVals") else (),
        quest_traits=tuple(
            int(t["id"]) for t in func.get("funcquestTvals") or [] if isinstance(t, dict) and t.get("id")
        ),
    )


def _child_rows(parent_rows: list[list[dict]], child_id: int, child_func: dict) -> list[list[dict]]:
    """父函数每一级的 Value2 指定子技能等级，据此逐级取子函数数值。

    与父函数等级一一对齐；该级未引用此子技能或子技能缺级时为空 dict（值为 None）。
    """
    child_svals = child_func.get("svals") or []
    rows: list[list[dict]] = []
    for row in parent_rows:
        out: list[dict] = []
        for sval in row:
            if not isinstance(sval, dict) or sval.get("Value") != child_id:
                out.append({})
                continue
            lv = sval.get("Value2") or 1
            out.append(child_svals[lv - 1] if 1 <= lv <= len(child_svals) else {})
        rows.append(out)
    return rows


MAX_TRIGGER_DEPTH = 3


def _expand_triggers(
    parent: FuncFact,
    raw_rows: list[list[dict]],
    trigger_skills: dict[int, dict],
    trigger_types: frozenset[str],
    missing_triggers: set[int],
    depth: int,
    path: int,
) -> Iterator[FuncFact]:
    """条件触发：Buff 的 Value 指向子技能，逐层展开子技能函数为独立事实（最多 MAX_TRIGGER_DEPTH 层）。

    sub_position 用十进制路径编码各层位置（第 1 层 p1；第 2 层 (p1+1)*1000+p2 ...），保证唯一。
    """
    if depth > MAX_TRIGGER_DEPTH or parent.buff is None or parent.buff.type not in trigger_types or not raw_rows:
        return
    child_ids = {sv.get("Value") for row in raw_rows for sv in row if isinstance(sv, dict) and sv.get("Value")}
    for child_id in sorted(child_ids):
        child = trigger_skills.get(int(child_id))
        if child is None:
            missing_triggers.add(int(child_id))
            continue
        for sub_pos, child_func in enumerate(child.get("functions", [])):
            child_rows = _child_rows(raw_rows, child_id, child_func)
            code = sub_pos if depth == 1 else (path + 1) * 1000 + sub_pos
            fact = _make_fact(
                parent.entity_id,
                parent.source,
                parent.owner_id,
                parent.position,
                child_func,
                child_rows,
                TriggerRef(
                    buff_type=parent.buff.type,
                    skill_id=int(child_id),
                    sub_position=code,
                    depth=depth,
                    window_turns=parent.turns,
                ),
            )
            yield fact
            yield from _expand_triggers(
                fact, child_rows, trigger_skills, trigger_types, missing_triggers, depth + 1, code
            )


def _func_facts(
    entity_id: int,
    source: SourceKind,
    owner_id: int,
    functions: list[dict],
    trigger_skills: dict[int, dict],
    trigger_types: frozenset[str],
    missing_triggers: set[int],
) -> Iterator[FuncFact]:
    for position, func in enumerate(functions or ()):
        if source == "np":
            raw_rows = [func.get(k) for k in _NP_SVAL_KEYS if func.get(k)]
        else:
            raw_rows = [func.get("svals")] if func.get("svals") else []
        fact = _make_fact(entity_id, source, owner_id, position, func, raw_rows)
        yield fact
        yield from _expand_triggers(fact, raw_rows, trigger_skills, trigger_types, missing_triggers, 1, 0)


def _variant(entity_id: int, source: SourceKind, skill: dict, num: int | None = None) -> SkillVariant:
    return SkillVariant(
        entity_id=entity_id,
        source=source,
        id=int(skill["id"]),
        num=int(num if num is not None else skill.get("num", 0)),
        priority=int(skill.get("priority", 0)),
        strength_status=int(skill.get("strengthStatus", 0)),
        cond_quest_id=int(skill.get("condQuestId", 0)),
        cond_quest_phase=int(skill.get("condQuestPhase", 0)),
        cond_lv=int(skill.get("condLv", 0)),
        cond_limit_count=int(skill.get("condLimitCount", 0)),
        name=skill.get("name", ""),
        cooldown=tuple(int(c) for c in skill.get("coolDown", []) or []),
        td_card=str(skill.get("card", "")) if source == "np" else "",
        td_effect_flags=tuple(skill.get("effectFlags", []) or []) if source == "np" else (),
        td_distribution=tuple(int(h) for h in skill.get("npDistribution", []) or []) if source == "np" else (),
        td_np_gain=tuple((k, int(v[0])) for k, v in (skill.get("npGain") or {}).items() if v) if source == "np" else (),
        td_rank=skill.get("rank", "") if source == "np" else "",
        td_type=skill.get("type", "") if source == "np" else "",
    )


def _ingest_skills(
    result: IngestResult,
    entity_id: int,
    groups: list[tuple[SourceKind, list[tuple[dict, int | None]]]],
    trigger_skills: dict[int, dict],
    trigger_set: frozenset[str],
) -> None:
    seen: set[tuple[str, int]] = set()
    for source, skills in groups:
        for skill, num in skills:
            # 同一技能 ID 在一个来源里重复出现时只保留一次（主键唯一）
            if (source, int(skill["id"])) in seen:
                continue
            seen.add((source, int(skill["id"])))
            result.variants.append(_variant(entity_id, source, skill, num))
            result.facts.extend(
                _func_facts(
                    entity_id,
                    source,
                    int(skill["id"]),
                    skill.get("functions", []),
                    trigger_skills,
                    trigger_set,
                    result.missing_trigger_skills,
                )
            )


def ingest_servants(
    raw_servants: Iterable[dict],
    cn_names: dict[str, str] | None = None,
    *,
    trigger_skills: dict[int, dict] | None = None,
    trigger_types: Iterable[str] = (),
    cn_names_by_id: dict[int, str] | None = None,
    result: IngestResult | None = None,
    mooncell: MooncellNames | None = None,
) -> IngestResult:
    """把 Atlas nice_servant 导出转换为实体、技能版本与函数事实。

    trigger_skills: 条件触发子技能原始数据（id → nice skill）；trigger_types: 触发类 BuffType 集合。
    引用了但快照中缺失的子技能记入 missing_trigger_skills，不静默丢弃。
    中文名优先级：国服官方名（cn_names_by_id，按游戏 ID）> Mooncell（按图鉴编号）> mappings（按日文原名）。
    Mooncell 社区昵称写入 result.aliases。
    """
    cn_names = cn_names or {}
    cn_by_id = cn_names_by_id or {}
    trigger_skills = trigger_skills or {}
    trigger_set = frozenset(trigger_types)
    result = result if result is not None else IngestResult()
    servants = {int(svt["id"]): svt for svt in raw_servants if svt.get("type") in PLAYABLE_SERVANT_TYPES}
    for svt in servants.values():
        if not svt.get("collectionNo"):
            continue
        entity_id = int(svt["id"])
        result.entities.append(
            Entity(
                id=entity_id,
                collection_no=int(svt["collectionNo"]),
                name=svt.get("name", ""),
                name_cn=cn_by_id.get(entity_id)
                or _mooncell_name(mooncell, "servant", int(svt["collectionNo"]))
                or cn_names.get(svt.get("originalName", "")),
                class_name=svt.get("className", ""),
                rarity=int(svt.get("rarity", 0)),
                kind="servant",
                subtype=svt.get("type", ""),
            )
        )
        _add_aliases(result, mooncell, "servant", entity_id, int(svt["collectionNo"]))
        result.details.append(_detail(entity_id, svt))
        groups: list[tuple[SourceKind, list[tuple[dict, int | None]]]] = [
            ("active", [(s, None) for s in svt.get("skills", [])]),
            ("np", [(n, None) for n in svt.get("noblePhantasms", [])]),
            ("passive", [(s, None) for s in svt.get("classPassive", [])]),
            ("append", [(a["skill"], a.get("num")) for a in svt.get("appendPassive", []) if a.get("skill")]),
        ]
        _ingest_skills(result, entity_id, groups, trigger_skills, trigger_set)
        local_np_ids = {n["id"] for n in svt.get("noblePhantasms", [])}
        for np_id, (np, availability) in sorted(reachable_nps(svt, servants, trigger_skills, trigger_set).items()):
            result.query_np_variants.append(
                replace(_variant(entity_id, "np", np), np_form_availability=tuple(sorted(availability)))
            )
            if np_id not in local_np_ids:
                result.query_np_form_facts.extend(
                    _func_facts(
                        entity_id,
                        "np",
                        np_id,
                        np["functions"],
                        trigger_skills,
                        trigger_set,
                        result.missing_trigger_skills,
                    )
                )
        result.event_bonuses += event_bonuses(entity_id, svt)
    return result


EVENT_BONUS_FUNCS = ("addState", "addStateShort", "gainNp")


def event_bonuses(entity_id: int, svt: dict) -> list[EventBonus]:
    """extraPassive 中带活动编号的伤害 / 充能加成（活动特攻）；掉落、点数、羁绊加成不在此列。"""
    out: list[EventBonus] = []
    for sk in svt.get("extraPassive") or []:
        conds = sk.get("extraPassive") or []
        event_id = next((int(c.get("eventId") or 0) for c in conds if c.get("eventId")), 0)
        if not event_id:
            continue
        started = min((int(c.get("startedAt") or 0) for c in conds), default=0)
        ended = max((int(c.get("endedAt") or 0) for c in conds), default=0)
        slot = next((int(c.get("num") or 0) for c in conds if c.get("eventId")), 0)
        rank = min((int(c.get("condFriendshipRank") or 0) for c in conds if c.get("eventId")), default=0)
        for f in sk.get("functions") or []:
            if f.get("funcType") not in EVENT_BONUS_FUNCS:
                continue
            sv = (f.get("svals") or [{}])[0]
            buffs = f.get("buffs") or [{}]
            out.append(
                EventBonus(
                    entity_id=entity_id,
                    skill_id=int(sk.get("id", 0)),
                    name=sk.get("name", "") or "",
                    event_id=event_id,
                    func_type=f["funcType"],
                    buff_type=buffs[0].get("type", "") if f["funcType"] != "gainNp" else "",
                    value=int(sv.get("Value", 0) or 0),
                    quest_traits=tuple(
                        int(t["id"]) for t in f.get("funcquestTvals") or [] if isinstance(t, dict) and t.get("id")
                    ),
                    ck_op=trait_ids(buffs[0].get("ckOpIndv")) if f["funcType"] != "gainNp" else (),
                    started_at=started,
                    ended_at=ended,
                    slot=slot,
                    friendship_rank=rank,
                )
            )
    return out


def ingest_equips(
    raw_equips: Iterable[dict],
    *,
    cn_names_by_id: dict[int, str] | None = None,
    trigger_skills: dict[int, dict] | None = None,
    trigger_types: Iterable[str] = (),
    result: IngestResult | None = None,
    mooncell: MooncellNames | None = None,
) -> IngestResult:
    """把 Atlas nice_equip 导出转换为礼装实体与技能版本（满破 / 未满破为独立版本，来源 equip）。"""
    cn_by_id = cn_names_by_id or {}
    result = result if result is not None else IngestResult()
    trigger_set = frozenset(trigger_types)
    for ce in raw_equips:
        if ce.get("type") != "servantEquip" or not ce.get("collectionNo"):
            continue
        entity_id = int(ce["id"])
        result.entities.append(
            Entity(
                id=entity_id,
                collection_no=int(ce["collectionNo"]),
                name=ce.get("name", ""),
                name_cn=cn_by_id.get(entity_id) or _mooncell_name(mooncell, "ce", int(ce["collectionNo"])),
                class_name="",
                rarity=int(ce.get("rarity", 0)),
                kind="ce",
                subtype=ce.get("flag", ""),
            )
        )
        _add_aliases(result, mooncell, "ce", entity_id, int(ce["collectionNo"]))
        result.details.append(_detail(entity_id, ce))
        groups: list[tuple[SourceKind, list[tuple[dict, int | None]]]] = [
            ("equip", [(s, None) for s in ce.get("skills", [])])
        ]
        _ingest_skills(result, entity_id, groups, trigger_skills or {}, trigger_set)
    return result


def _detail(entity_id: int, raw: dict) -> EntityDetail:
    trait_adds = tuple(
        TraitAdd(
            traits=trait_ids(t.get("trait")),
            limit_count=int(t.get("limitCount", -1)),
            cond_type=t.get("condType", ""),
            cond_id=int(t.get("condId", 0) or 0),
            event_id=int(t.get("eventId", 0) or 0),
            started_at=int(t.get("startedAt", 0) or 0),
            ended_at=int(t.get("endedAt", 0) or 0),
        )
        for t in raw.get("traitAdd", []) or []
    )
    return EntityDetail(
        entity_id=entity_id,
        atk_base=int(raw.get("atkBase", 0) or 0),
        atk_max=int(raw.get("atkMax", 0) or 0),
        hp_base=int(raw.get("hpBase", 0) or 0),
        hp_max=int(raw.get("hpMax", 0) or 0),
        lv_max=int(raw.get("lvMax", 0) or 0),
        cost=int(raw.get("cost", 0) or 0),
        cards=tuple(str(c) for c in raw.get("cards", []) or []),
        attribute=raw.get("attribute", "") or "",
        gender=raw.get("gender", "") or "",
        traits=trait_ids(raw.get("traits")),
        trait_adds=trait_adds,
        star_gen=int(raw.get("starGen", 0) or 0),
        star_absorb=int(raw.get("starAbsorb", 0) or 0),
        instant_death_chance=int(raw.get("instantDeathChance", 0) or 0),
        bond_growth=tuple(int(x) for x in raw.get("bondGrowth", []) or []),
        atk_growth=tuple(int(x) for x in raw.get("atkGrowth", []) or []),
        hits_distribution=tuple(
            (str(card), tuple(int(h) for h in hits))
            for card, hits in sorted((raw.get("hitsDistribution") or {}).items())
        ),
    )


def _mooncell_name(mooncell: MooncellNames | None, kind: str, collection_no: int) -> str | None:
    if mooncell is None:
        return None
    return mooncell.names.get(kind, {}).get(collection_no)


def _add_aliases(result: IngestResult, mooncell: MooncellNames | None, kind: str, entity_id: int, no: int) -> None:
    if mooncell is None:
        return
    for alias in mooncell.aliases.get(kind, {}).get(no, []):
        result.aliases.append((entity_id, alias, "mooncell"))


def add_manual_aliases(result: IngestResult, table: dict) -> list[str]:
    """可运营配置的手工昵称（昵称 → 图鉴编号）写入 result.aliases（来源 manual）。返回无法对应的条目。"""
    by_no = {(e.kind, e.collection_no): e.id for e in result.entities}
    missing = []
    for kind in ("servant", "ce"):
        for alias, no in (table.get(kind) or {}).items():
            entity_id = by_no.get((kind, int(no)))
            if entity_id is None:
                missing.append(f"{kind}:{alias}→{no}")
            else:
                result.aliases.append((entity_id, alias, "manual"))
    return missing


def cn_name_map(mappings: dict) -> dict[str, str]:
    """从 knowledge/mappings.json 的 svt_names（日文原名 → 各区服名）提取中文名。"""
    return {jp: names["CN"] for jp, names in mappings.get("svt_names", {}).items() if names.get("CN")}
