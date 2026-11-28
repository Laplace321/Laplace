"""Atlas 原始从者数据 → 原生事实。

原则：只做结构映射，不做业务解释。
- 同槽多个版本全部保留（旧逻辑按输入顺序覆盖，导致结果依赖数组顺序）
- 保留全部等级轴与原始整数
- 函数位置 position 只用于回查原始记录，业务选择不依赖顺序
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from server.gamedata.model import BuffRef, Entity, FuncFact, SkillVariant, SourceKind, TriggerRef
from server.gamedata.targets import is_player_visible, target_spec

PLAYABLE_SERVANT_TYPES = frozenset({"normal", "heroine"})
_NP_SVAL_KEYS = ("svals", "svals2", "svals3", "svals4", "svals5")


@dataclass
class IngestResult:
    entities: list[Entity] = field(default_factory=list)
    variants: list[SkillVariant] = field(default_factory=list)
    facts: list[FuncFact] = field(default_factory=list)
    missing_trigger_skills: set[int] = field(default_factory=set)


def _trait_ids(items: Iterable) -> tuple[int, ...]:
    return tuple(int(t["id"]) if isinstance(t, dict) else int(t) for t in items or ())


def _value_row(svals: list | None) -> tuple[int | None, ...]:
    return tuple(sv.get("Value") if isinstance(sv, dict) else None for sv in svals or ())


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
            ck_self=_trait_ids(b.get("ckSelfIndv")),
            ck_op=_trait_ids(b.get("ckOpIndv")),
            vals=_trait_ids(b.get("vals")),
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
        functvals=_trait_ids(func.get("functvals")),
        trait_vals=_trait_ids(func.get("traitVals")),
        values=tuple(_value_row(r) for r in raw_rows),
        trigger=trigger,
        svals_raw=tuple(tuple(r) for r in raw_rows),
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
        # 条件触发：Buff 的 Value 指向子技能，展开子技能的函数为独立事实（只展开一层）
        if fact.buff is None or fact.buff.type not in trigger_types or not raw_rows:
            continue
        child_ids = {sv.get("Value") for row in raw_rows for sv in row if isinstance(sv, dict) and sv.get("Value")}
        for child_id in sorted(child_ids):
            child = trigger_skills.get(int(child_id))
            if child is None:
                missing_triggers.add(int(child_id))
                continue
            for sub_pos, child_func in enumerate(child.get("functions", [])):
                yield _make_fact(
                    entity_id,
                    source,
                    owner_id,
                    position,
                    child_func,
                    _child_rows(raw_rows, child_id, child_func),
                    TriggerRef(buff_type=fact.buff.type, skill_id=int(child_id), sub_position=sub_pos),
                )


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
    )


def ingest_servants(
    raw_servants: Iterable[dict],
    cn_names: dict[str, str] | None = None,
    *,
    trigger_skills: dict[int, dict] | None = None,
    trigger_types: Iterable[str] = (),
) -> IngestResult:
    """把 Atlas nice_servant 导出转换为实体、技能版本与函数事实。

    trigger_skills: 条件触发子技能原始数据（id → nice skill）；trigger_types: 触发类 BuffType 集合。
    引用了但快照中缺失的子技能记入 missing_trigger_skills，不静默丢弃。
    """
    cn_names = cn_names or {}
    trigger_skills = trigger_skills or {}
    trigger_set = frozenset(trigger_types)
    result = IngestResult()
    for svt in raw_servants:
        if svt.get("type") not in PLAYABLE_SERVANT_TYPES or not svt.get("collectionNo"):
            continue
        entity_id = int(svt["id"])
        result.entities.append(
            Entity(
                id=entity_id,
                collection_no=int(svt["collectionNo"]),
                name=svt.get("name", ""),
                name_cn=cn_names.get(svt.get("originalName", "")),
                class_name=svt.get("className", ""),
                rarity=int(svt.get("rarity", 0)),
            )
        )
        groups: list[tuple[SourceKind, list[tuple[dict, int | None]]]] = [
            ("active", [(s, None) for s in svt.get("skills", [])]),
            ("np", [(n, None) for n in svt.get("noblePhantasms", [])]),
            ("passive", [(s, None) for s in svt.get("classPassive", [])]),
            ("append", [(a["skill"], a.get("num")) for a in svt.get("appendPassive", []) if a.get("skill")]),
        ]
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
    return result


def cn_name_map(mappings: dict) -> dict[str, str]:
    """从 knowledge/mappings.json 的 svt_names（日文原名 → 各区服名）提取中文名。"""
    return {jp: names["CN"] for jp, names in mappings.get("svt_names", {}).items() if names.get("CN")}
