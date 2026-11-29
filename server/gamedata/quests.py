"""关卡与敌人：Atlas nice_war（元数据）+ nice quest phase（敌人明细）→ 事实。

- 关卡元数据全量导入（约 1.6 万条），用于按名称/类型/战争检索
- 敌人明细只对同步范围内的关卡阶段拉取（server/config/quest_sync.json），按阶段缓存
- 多段血条：登场单位 enemyScript.shift 依次列出后续形态的 npcId，后续形态在 deck=shift 中
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from server.gamedata.ingest import trait_ids
from server.gamedata.model import Enemy, Quest, QuestPhase, QuestRestriction
from server.gamedata.quest_terms import matches


@dataclass
class QuestIngestResult:
    quests: list[Quest] = field(default_factory=list)
    phases: list[QuestPhase] = field(default_factory=list)
    restrictions: list[QuestRestriction] = field(default_factory=list)
    enemies: list[Enemy] = field(default_factory=list)
    missing_phases: list[tuple[int, int]] = field(default_factory=list)


def iter_war_quests(wars: Iterable[dict]) -> Iterable[tuple[dict, dict]]:
    """遍历 (war, quest)。同一关卡可能挂在多个地点，按 ID 去重。"""
    seen: set[int] = set()
    for war in wars:
        for spot in war.get("spots", []):
            for quest in spot.get("quests", []):
                if quest["id"] in seen:
                    continue
                seen.add(quest["id"])
                yield war, quest


def select_detail_phases(wars: Iterable[dict], config: dict, region: str | None = None) -> list[tuple[int, int]]:
    """按同步配置选出需要拉取敌人明细的 (quest_id, phase)。includeCategories 只对 includeCategoriesRegions 中的区服生效。"""
    name_parts = tuple(config.get("warNameContains", []))
    war_ids = set(config.get("warIds", []))
    quest_types = set(config.get("questTypes", []))
    quest_ids = set(config.get("questIds", []))
    category_regions = config.get("includeCategoriesRegions")
    use_categories = region is None or category_regions is None or region in category_regions
    categories = tuple(config.get("includeCategories", [])) if use_categories else ()
    ignore_flags = frozenset(config.get("includeCategoriesIgnoreFlags", []))
    selected: list[tuple[int, int]] = []
    for war, quest in iter_war_quests(wars):
        war_name = war.get("originalName", "") or war.get("name", "")
        hit = (
            war.get("id") in war_ids
            or quest["id"] in quest_ids
            or quest.get("type") in quest_types
            or any(part in war_name for part in name_parts)
        )
        if hit:
            selected.extend((quest["id"], phase) for phase in battle_phases(quest))
        elif categories and battle_phases(quest) and any(matches(quest, c, ignore_flags) for c in categories):
            selected.append((quest["id"], max(battle_phases(quest))))  # 周回的是最后一个阶段
    return sorted(set(selected))


def battle_phases(quest: dict) -> list[int]:
    """有战斗的阶段。国服导出缺 phasesWithEnemies 时，用 phases 减去 phasesNoBattle 推算。"""
    with_enemies = quest.get("phasesWithEnemies") or []
    if with_enemies:
        return list(with_enemies)
    no_battle = set(quest.get("phasesNoBattle") or [])
    return [p for p in quest.get("phases") or [] if p not in no_battle]


_PLACEHOLDER_NAMES = frozenset({"", "-", "－"})


def war_display_name(war: dict) -> str:
    """战争显示名：短名是占位符（如「-」）时用全名，仍是占位符则留空，避免把占位值当名称展示。"""
    for key in ("name", "longName"):
        name = (war.get(key) or "").replace("\n", " ").strip()
        if name not in _PLACEHOLDER_NAMES:
            return name
    return ""


def _quest(war: dict, quest: dict) -> Quest:
    return Quest(
        id=int(quest["id"]),
        name=quest.get("name", ""),
        original_name=quest.get("originalName", ""),
        type=quest.get("type", ""),
        war_id=int(quest.get("warId", war.get("id", 0))),
        war_name=war_display_name(war),
        spot_name=quest.get("spotName", ""),
        recommend_lv=str(quest.get("recommendLv", "")),
        phases=tuple(quest.get("phases", [])),
        phases_with_enemies=tuple(battle_phases(quest)),
        opened_at=int(quest.get("openedAt", 0)),
        closed_at=int(quest.get("closedAt", 0)),
        consume=int(quest.get("consume", 0) or 0),
        consume_type=quest.get("consumeType", "") or "",
        after_clear=quest.get("afterClear", "") or "",
        flags=tuple(quest.get("flags") or []),
    )


def _enemy(quest_id: int, phase: int, wave: int, raw: dict) -> Enemy:
    svt = raw.get("svt", {})
    skills_raw = raw.get("skills", {})
    skills = tuple(
        (int(skills_raw[f"skillId{i}"]), int(skills_raw.get(f"skillLv{i}", 0)))
        for i in (1, 2, 3)
        if skills_raw.get(f"skillId{i}")
    )
    np_raw = raw.get("noblePhantasm", {})
    noble_phantasm = (
        (int(np_raw["noblePhantasmId"]), int(np_raw.get("noblePhantasmLv", 0)))
        if np_raw.get("noblePhantasmId")
        else None
    )
    passives_raw = raw.get("classPassive", {})
    passive_ids = tuple(
        int(s["id"])
        for key in ("classPassive", "addPassive")
        for s in passives_raw.get(key, [])
        if isinstance(s, dict) and s.get("id")
    )
    return Enemy(
        quest_id=quest_id,
        phase=phase,
        wave=wave,
        unique_id=int(raw.get("uniqueId", 0)),
        deck=raw.get("deck", ""),
        deck_id=int(raw.get("deckId", 0)),
        npc_id=int(raw.get("npcId", 0)),
        svt_id=int(svt.get("id", 0)),
        name=raw.get("name", "") or svt.get("name", ""),
        class_name=svt.get("className", ""),
        attribute=svt.get("attribute", ""),
        lv=int(raw.get("lv", 0)),
        hp=int(raw.get("hp", 0)),
        atk=int(raw.get("atk", 0)),
        death_rate=int(raw.get("deathRate", 0)),
        charge_turn=int(raw.get("chargeTurn", 0)),
        role_type=raw.get("roleType", ""),
        traits=trait_ids(raw.get("traits")),
        shift_npc_ids=tuple(int(x) for x in (raw.get("enemyScript", {}) or {}).get("shift", []) or []),
        skills=skills,
        noble_phantasm=noble_phantasm,
        passive_ids=passive_ids,
        td_rate=int((raw.get("serverMod") or {}).get("tdRate", 1000) or 1000),
    )


def ingest_quests(
    wars: Iterable[dict],
    phase_details: Mapping[tuple[int, int], dict],
    expected_phases: Iterable[tuple[int, int]] = (),
) -> QuestIngestResult:
    """导入关卡元数据与已拉取的阶段明细。expected 中缺明细的阶段记入 missing_phases。"""
    result = QuestIngestResult()
    for war, quest in iter_war_quests(wars):
        result.quests.append(_quest(war, quest))
    for quest_id, phase in sorted(phase_details):
        detail = phase_details[(quest_id, phase)]
        result.phases.append(
            QuestPhase(
                quest_id=quest_id,
                phase=phase,
                field_traits=trait_ids(detail.get("individuality")),
                stage_count=len(detail.get("stages", [])),
                bond=int(detail.get("bond", 0) or 0),
                exp=int(detail.get("exp", 0) or 0),
            )
        )
        for item in detail.get("restrictions", []):
            r = item.get("restriction", {})
            result.restrictions.append(
                QuestRestriction(
                    quest_id=quest_id,
                    phase=phase,
                    restriction_id=int(r.get("id", 0)),
                    type=r.get("type", ""),
                    range_type=r.get("rangeType", ""),
                    target_vals=tuple(int(v) for v in r.get("targetVals", [])),
                    target_vals2=tuple(int(v) for v in r.get("targetVals2", [])),
                    name=(r.get("name", "") or "").replace("\n", ""),
                    notice=item.get("noticeMessage", "") or "",
                )
            )
        for stage in detail.get("stages", []):
            wave = int(stage.get("wave", 0))
            for raw in stage.get("enemies", []):
                result.enemies.append(_enemy(quest_id, phase, wave, raw))
    result.missing_phases = sorted(set(expected_phases) - set(phase_details))
    return result
