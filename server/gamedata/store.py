"""SQLite 事实库。

一份数据库对应一个快照：来源元数据、实体、技能版本、函数事实和效果标签。
效果标签由效果目录在构建时物化，查询按标签索引取候选，再由 query 层按等级/对象/阈值精筛。
构建写入临时文件后原子替换，构建失败不影响正在服务的旧库。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from dataclasses import asdict, astuple
from itertools import chain
from pathlib import Path

from server.gamedata.catalog import EffectCatalog
from server.gamedata.content import ContentIngestResult
from server.gamedata.ingest import IngestResult
from server.gamedata.model import (
    BuffRef,
    Enemy,
    Entity,
    EntityDetail,
    FuncFact,
    NpFormAvailability,
    Quest,
    QuestPhase,
    QuestRestriction,
    SkillVariant,
    TraitAdd,
    TriggerRef,
)
from server.gamedata.quests import QuestIngestResult
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.targets import target_spec

# 解析/建模逻辑变化时递增：同步发现现有库版本不同会强制重建（代码与数据一致）
PARSER_VERSION = "2026.11.30-r6p"

_SCHEMA = """
CREATE TABLE snapshot (
    region TEXT, provider TEXT, info_hash TEXT, data_ver INTEGER, fetched_at TEXT,
    files TEXT, parser_version TEXT, built_stats TEXT
);
CREATE TABLE entity (
    id INTEGER PRIMARY KEY, collection_no INTEGER, name TEXT, name_cn TEXT,
    class_name TEXT, rarity INTEGER, kind TEXT, subtype TEXT
);
CREATE TABLE entity_alias (entity_id INTEGER, alias TEXT, source TEXT, PRIMARY KEY (entity_id, alias));
CREATE INDEX idx_alias ON entity_alias (alias);
CREATE TABLE skill_variant (
    entity_id INTEGER, source TEXT, id INTEGER, num INTEGER, priority INTEGER,
    strength_status INTEGER, cond_quest_id INTEGER, cond_quest_phase INTEGER,
    cond_lv INTEGER, cond_limit_count INTEGER, name TEXT, name_cn TEXT, cooldown TEXT,
    td_card TEXT, td_effect_flags TEXT, td_distribution TEXT, td_np_gain TEXT, td_rank TEXT, td_type TEXT,
    PRIMARY KEY (entity_id, source, id)
);
CREATE TABLE entity_detail (
    entity_id INTEGER PRIMARY KEY, atk_base INTEGER, atk_max INTEGER, hp_base INTEGER, hp_max INTEGER,
    lv_max INTEGER, cost INTEGER, cards TEXT, attribute TEXT, gender TEXT, traits TEXT, trait_adds TEXT,
    star_gen INTEGER, star_absorb INTEGER, instant_death_chance INTEGER, hits_distribution TEXT,
    bond_growth TEXT, atk_growth TEXT
);
CREATE TABLE event_ref (
    event_id INTEGER PRIMARY KEY, name TEXT, name_jp TEXT, type TEXT, war_ids TEXT, started_jp INTEGER
);
CREATE TABLE event_alias (event_id INTEGER, alias TEXT, norm TEXT, source TEXT);
CREATE INDEX idx_event_alias_norm ON event_alias (norm);
CREATE TABLE event_bonus (
    entity_id INTEGER, skill_id INTEGER, name TEXT, event_id INTEGER, func_type TEXT, buff_type TEXT,
    value INTEGER, quest_traits TEXT, ck_op TEXT, started_at INTEGER, ended_at INTEGER,
    slot INTEGER, friendship_rank INTEGER
);
CREATE INDEX idx_event_bonus_entity ON event_bonus (entity_id);
CREATE TABLE func_fact (
    fact_id INTEGER PRIMARY KEY, entity_id INTEGER, source TEXT, owner_id INTEGER,
    position INTEGER, trigger_buff_type TEXT, trigger_skill_id INTEGER, sub_position INTEGER,
    trigger_depth INTEGER, trigger_window TEXT,
    func_id INTEGER, func_type TEXT, target_type TEXT, team TEXT,
    player_visible INTEGER, buff_id INTEGER, buff_type TEXT, buff_ck_self TEXT,
    buff_ck_op TEXT, buff_vals TEXT, functvals TEXT, trait_vals TEXT, target_groups TEXT, value_matrix TEXT,
    turn_matrix TEXT, count_matrix TEXT, svals_raw TEXT, follower_svals TEXT, quest_traits TEXT,
    UNIQUE (entity_id, source, owner_id, position, trigger_skill_id, sub_position)
);
CREATE TABLE effect_tag (fact_id INTEGER, effect_key TEXT, PRIMARY KEY (fact_id, effect_key));
-- 规范候选独立于旧查询与计算器事实；只另存跨实体变身的新增函数。
CREATE TABLE query_np_variant AS SELECT *, '[]' AS np_form_availability FROM skill_variant WHERE 0;
CREATE UNIQUE INDEX query_np_variant_owner ON query_np_variant(entity_id, id);
CREATE TABLE query_np_form_fact AS SELECT * FROM func_fact WHERE 0;
CREATE INDEX query_np_fact_owner ON query_np_form_fact(entity_id, owner_id);
CREATE TABLE query_np_effect_tag (fact_id INTEGER, effect_key TEXT, PRIMARY KEY (fact_id, effect_key));
CREATE INDEX idx_effect_tag_key ON effect_tag (effect_key);
CREATE TABLE quest (
    id INTEGER PRIMARY KEY, name TEXT, original_name TEXT, type TEXT, war_id INTEGER,
    war_name TEXT, spot_name TEXT, recommend_lv TEXT, phases TEXT, phases_with_enemies TEXT,
    opened_at INTEGER, closed_at INTEGER, consume INTEGER, consume_type TEXT, after_clear TEXT, flags TEXT
);
CREATE INDEX idx_quest_type ON quest (type);
CREATE TABLE quest_phase (
    quest_id INTEGER, phase INTEGER, field_traits TEXT, stage_count INTEGER, bond INTEGER, exp INTEGER,
    PRIMARY KEY (quest_id, phase)
);
CREATE TABLE quest_restriction (
    quest_id INTEGER, phase INTEGER, restriction_id INTEGER, type TEXT, range_type TEXT,
    target_vals TEXT, target_vals2 TEXT, name TEXT, notice TEXT
);
CREATE INDEX idx_restriction_phase ON quest_restriction (quest_id, phase);
CREATE TABLE enemy (
    quest_id INTEGER, phase INTEGER, wave INTEGER, unique_id INTEGER, deck TEXT, deck_id INTEGER,
    npc_id INTEGER, svt_id INTEGER, name TEXT, class_name TEXT, attribute TEXT, lv INTEGER,
    hp INTEGER, atk INTEGER, death_rate INTEGER, charge_turn INTEGER, role_type TEXT,
    traits TEXT, shift_npc_ids TEXT, skills TEXT, noble_phantasm TEXT, passive_ids TEXT, td_rate INTEGER
);
CREATE INDEX idx_enemy_phase ON enemy (quest_id, phase);
CREATE TABLE war (id INTEGER PRIMARY KEY, name TEXT, long_name TEXT, age TEXT, event_id INTEGER);
CREATE TABLE event (
    id INTEGER PRIMARY KEY, type TEXT, name TEXT, started_at INTEGER, ended_at INTEGER,
    finished_at INTEGER, war_ids TEXT, detail TEXT
);
CREATE INDEX idx_event_time ON event (started_at, ended_at);
CREATE TABLE event_shop (
    event_id INTEGER, shop_id INTEGER, name TEXT, purchase_type TEXT, target_ids TEXT, set_num INTEGER,
    cost_item_id INTEGER, cost_amount INTEGER, limit_num INTEGER, PRIMARY KEY (event_id, shop_id)
);
CREATE TABLE gacha (
    id INTEGER PRIMARY KEY, name TEXT, type TEXT, opened_at INTEGER, closed_at INTEGER, featured_svt_ids TEXT
);
CREATE TABLE gacha_featured (gacha_id INTEGER, svt_id INTEGER, PRIMARY KEY (gacha_id, svt_id));
CREATE INDEX idx_gacha_featured_svt ON gacha_featured (svt_id);
CREATE TABLE item (
    id INTEGER PRIMARY KEY, name TEXT, type TEXT, uses TEXT, background TEXT, event_id INTEGER, detail TEXT,
    name_cn TEXT
);
CREATE TABLE board_buff (
    board_id INTEGER, grand INTEGER, classes TEXT, skill_id INTEGER, name TEXT, buff_type TEXT, target TEXT,
    value INTEGER, ck_self TEXT, ck_op TEXT, functvals TEXT, progress TEXT
);
CREATE TABLE grand_graph (
    base_class TEXT, grand_class TEXT PRIMARY KEY, adjust_atk INTEGER, adjust_hp INTEGER, traits TEXT
);
CREATE TABLE field_buff (
    quest_id INTEGER, phase INTEGER, ai_id INTEGER, name TEXT, buff_type TEXT, target TEXT, team TEXT,
    value INTEGER, functvals TEXT, ck_self TEXT, ck_op TEXT, conditional INTEGER, relation TEXT
);
CREATE INDEX idx_field_buff_quest ON field_buff (quest_id, phase);
CREATE TABLE progress_buff (
    grp TEXT, count INTEGER, name TEXT, buff_type TEXT, value INTEGER, ck_op TEXT
);
CREATE TABLE progress_quest (
    grp TEXT, quest_id INTEGER PRIMARY KEY, label TEXT
);
CREATE TABLE mystic_code (
    id INTEGER PRIMARY KEY, name TEXT, name_cn TEXT, max_lv INTEGER, skills TEXT
);
CREATE TABLE game_constant (key TEXT PRIMARY KEY, value INTEGER);
CREATE TABLE user_level (lv INTEGER PRIMARY KEY, max_cost INTEGER, max_ap INTEGER);
CREATE TABLE class_attack_rate (class_name TEXT PRIMARY KEY, rate INTEGER);
CREATE TABLE class_relation (atk TEXT, def TEXT, rate INTEGER, PRIMARY KEY (atk, def));
CREATE TABLE attribute_relation (atk TEXT, def TEXT, rate INTEGER, PRIMARY KEY (atk, def));
CREATE TABLE material_need (
    entity_id INTEGER, kind TEXT, level INTEGER, item_id INTEGER, amount INTEGER, qp INTEGER
);
CREATE INDEX idx_material_item ON material_need (item_id);
CREATE INDEX idx_material_entity ON material_need (entity_id);
CREATE TABLE quest_drop (
    quest_id INTEGER, phase INTEGER, object_type TEXT, object_id INTEGER, num INTEGER,
    drop_count INTEGER, runs INTEGER, drop_expected REAL, source_region TEXT
);
CREATE INDEX idx_drop_object ON quest_drop (object_type, object_id);
"""


def _insert_quests(conn: sqlite3.Connection, quests: QuestIngestResult) -> None:
    conn.executemany(
        "INSERT INTO quest VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                q.id,
                q.name,
                q.original_name,
                q.type,
                q.war_id,
                q.war_name,
                q.spot_name,
                q.recommend_lv,
                json.dumps(q.phases),
                json.dumps(q.phases_with_enemies),
                q.opened_at,
                q.closed_at,
                q.consume,
                q.consume_type,
                q.after_clear,
                json.dumps(q.flags),
            )
            for q in quests.quests
        ],
    )
    conn.executemany(
        "INSERT INTO quest_phase VALUES (?,?,?,?,?,?)",
        [(p.quest_id, p.phase, json.dumps(p.field_traits), p.stage_count, p.bond, p.exp) for p in quests.phases],
    )
    conn.executemany(
        "INSERT INTO quest_restriction VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                r.quest_id,
                r.phase,
                r.restriction_id,
                r.type,
                r.range_type,
                json.dumps(r.target_vals),
                json.dumps(r.target_vals2),
                r.name,
                r.notice,
            )
            for r in quests.restrictions
        ],
    )
    conn.executemany(
        "INSERT INTO enemy VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                e.quest_id,
                e.phase,
                e.wave,
                e.unique_id,
                e.deck,
                e.deck_id,
                e.npc_id,
                e.svt_id,
                e.name,
                e.class_name,
                e.attribute,
                e.lv,
                e.hp,
                e.atk,
                e.death_rate,
                e.charge_turn,
                e.role_type,
                json.dumps(e.traits),
                json.dumps(e.shift_npc_ids),
                json.dumps(e.skills),
                json.dumps(e.noble_phantasm),
                json.dumps(e.passive_ids),
                e.td_rate,
            )
            for e in quests.enemies
        ],
    )


def _insert_content(conn: sqlite3.Connection, content: ContentIngestResult, drop_region: str) -> None:
    conn.executemany("INSERT OR REPLACE INTO war VALUES (?,?,?,?,?)", [astuple(w) for w in content.wars])
    conn.executemany(
        "INSERT OR REPLACE INTO event VALUES (?,?,?,?,?,?,?,?)",
        [
            (e.id, e.type, e.name, e.started_at, e.ended_at, e.finished_at, json.dumps(e.war_ids), e.detail)
            for e in content.events
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO event_shop VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                s.event_id,
                s.shop_id,
                s.name,
                s.purchase_type,
                json.dumps(s.target_ids),
                s.set_num,
                s.cost_item_id,
                s.cost_amount,
                s.limit_num,
            )
            for s in content.shop
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO gacha VALUES (?,?,?,?,?,?)",
        [(g.id, g.name, g.type, g.opened_at, g.closed_at, json.dumps(g.featured_svt_ids)) for g in content.gachas],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO gacha_featured VALUES (?,?)",
        [(g.id, s) for g in content.gachas for s in g.featured_svt_ids],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO item VALUES (?,?,?,?,?,?,?,?)",
        [
            (i.id, i.name, i.type, json.dumps(i.uses), i.background, i.event_id, i.detail, i.name_cn)
            for i in content.items
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO event_ref VALUES (?,?,?,?,?,?)",
        [(r.event_id, r.name, r.name_jp, r.type, json.dumps(r.war_ids), r.started_jp) for r in content.event_refs],
    )
    conn.executemany("INSERT INTO event_alias VALUES (?,?,?,?)", content.event_aliases)
    conn.executemany(
        "INSERT OR REPLACE INTO mystic_code VALUES (?,?,?,?,?)",
        [
            (m.id, m.name, m.name_cn, m.max_lv, json.dumps([asdict(sk) for sk in m.skills], ensure_ascii=False))
            for m in content.mystic_codes
        ],
    )
    j = json.dumps
    conn.executemany(
        "INSERT INTO board_buff VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (b.board_id, int(b.grand), j(b.classes), b.skill_id, b.name, b.buff_type, b.target, b.value,
             j(b.ck_self), j(b.ck_op), j(b.functvals),
             j({"squares": b.squares, "level_values": b.level_values, "cond_type": b.cond_type,
                "cond_max_count": b.cond_max_count, "cond_max_value": b.cond_max_value}))
            for b in content.board_buffs
        ],
    )  # fmt: skip
    conn.executemany(
        "INSERT OR REPLACE INTO grand_graph VALUES (?,?,?,?,?)",
        [(g.base_class, g.grand_class, g.adjust_atk, g.adjust_hp, j(g.traits)) for g in content.grand_graphs],
    )
    conn.executemany(
        "INSERT INTO field_buff VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (f.quest_id, f.phase, f.ai_id, f.name, f.buff_type, f.target, f.team, f.value, j(f.functvals),
             j(f.ck_self), j(f.ck_op), int(f.conditional), j(f.relation))
            for f in content.field_buffs
        ],
    )  # fmt: skip
    conn.executemany(
        "INSERT INTO progress_buff VALUES (?,?,?,?,?,?)",
        [(b.group, b.count, b.name, b.buff_type, b.value, j(b.ck_op)) for b in content.progress_buffs],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO progress_quest VALUES (?,?,?)",
        [(g, qid, label) for g, qid, label in content.progress_quests],
    )
    consts = content.constants
    if consts is not None:
        conn.executemany("INSERT INTO game_constant VALUES (?,?)", sorted(consts.values.items()))
        conn.executemany(
            "INSERT INTO user_level VALUES (?,?,?)", [(lv, c, a) for lv, (c, a) in consts.user_levels.items()]
        )
        conn.executemany("INSERT INTO class_attack_rate VALUES (?,?)", sorted(consts.class_attack_rate.items()))
        conn.executemany(
            "INSERT INTO class_relation VALUES (?,?,?)", [(*k, v) for k, v in consts.class_relation.items()]
        )
        conn.executemany(
            "INSERT INTO attribute_relation VALUES (?,?,?)", [(*k, v) for k, v in consts.attribute_relation.items()]
        )
    conn.executemany("INSERT INTO material_need VALUES (?,?,?,?,?,?)", [astuple(m) for m in content.materials])
    conn.executemany(
        "INSERT INTO quest_drop VALUES (?,?,?,?,?,?,?,?,?)", [(*astuple(d), drop_region) for d in content.drops]
    )


def build_store(
    path: Path,
    data: IngestResult,
    catalog: EffectCatalog,
    meta: SnapshotMeta,
    quests: QuestIngestResult | None = None,
    content: ContentIngestResult | None = None,
    drop_region: str | None = None,
    extra_stats: dict | None = None,
) -> dict:
    """构建事实库并原子替换到 path。返回构建统计（含未知目标、缺失子技能、缺失关卡阶段等诊断）。"""
    tmp = path.with_suffix(path.suffix + ".building")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    unknown_targets: Counter[str] = Counter()
    tagged = 0
    try:
        conn.executescript(_SCHEMA)
        conn.executemany(
            "INSERT INTO entity VALUES (?,?,?,?,?,?,?,?)",
            [
                (e.id, e.collection_no, e.name, e.name_cn, e.class_name, e.rarity, e.kind, e.subtype)
                for e in data.entities
            ],
        )
        conn.executemany(
            "INSERT INTO skill_variant VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [_variant_row(v) for v in data.variants],
        )
        conn.executemany(
            "INSERT INTO query_np_variant VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (*_variant_row(v), json.dumps([astuple(a) for a in v.np_form_availability]))
                for v in data.query_np_variants
            ],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO entity_detail VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [_detail_row(d) for d in data.details],
        )
        conn.executemany("INSERT OR IGNORE INTO entity_alias VALUES (?,?,?)", data.aliases)
        conn.executemany(
            "INSERT INTO event_bonus VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    b.entity_id,
                    b.skill_id,
                    b.name,
                    b.event_id,
                    b.func_type,
                    b.buff_type,
                    b.value,
                    json.dumps(b.quest_traits),
                    json.dumps(b.ck_op),
                    b.started_at,
                    b.ended_at,
                    b.slot,
                    b.friendship_rank,
                )
                for b in data.event_bonuses
            ],
        )
        tag_rows: list[tuple[int, str]] = []
        form_tag_rows: list[tuple[int, str]] = []
        for fact_id, f in enumerate(chain(data.facts, data.query_np_form_facts), start=1):
            is_form = fact_id > len(data.facts)
            if not f.target.known and not is_form:
                unknown_targets[f.target.raw] += 1
            b = f.buff
            fact_table = "query_np_form_fact" if is_form else "func_fact"
            conn.execute(
                f"INSERT INTO {fact_table} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fact_id,
                    f.entity_id,
                    f.source,
                    f.owner_id,
                    f.position,
                    f.trigger.buff_type if f.trigger else None,
                    f.trigger.skill_id if f.trigger else None,
                    f.trigger.sub_position if f.trigger else -1,
                    f.trigger.depth if f.trigger else 0,
                    json.dumps(f.trigger.window_turns) if f.trigger else None,
                    f.func_id,
                    f.func_type,
                    f.target.raw,
                    f.team,
                    int(f.player_visible),
                    b.id if b else None,
                    b.type if b else None,
                    json.dumps(b.ck_self) if b else "[]",
                    json.dumps(b.ck_op) if b else "[]",
                    json.dumps(b.vals) if b else "[]",
                    json.dumps(f.functvals),
                    json.dumps(f.trait_vals),
                    json.dumps(f.target_groups),
                    json.dumps(f.values),
                    json.dumps(f.turns),
                    json.dumps(f.counts),
                    json.dumps(f.svals_raw, ensure_ascii=False),
                    json.dumps(f.follower_svals, ensure_ascii=False),
                    json.dumps(f.quest_traits),
                ),
            )
            tags = form_tag_rows if is_form else tag_rows
            tags.extend((fact_id, key) for key in catalog.match(f))
        conn.executemany("INSERT OR IGNORE INTO effect_tag VALUES (?,?)", tag_rows)
        conn.executemany("INSERT OR IGNORE INTO query_np_effect_tag VALUES (?,?)", form_tag_rows)
        if quests is not None:
            _insert_quests(conn, quests)
        if content is not None:
            _insert_content(conn, content, drop_region or meta.region)
        tagged = len(tag_rows)
        stats = {
            "entities": len(data.entities),
            "servants": sum(1 for e in data.entities if e.kind == "servant"),
            "craft_essences": sum(1 for e in data.entities if e.kind == "ce"),
            "nested_triggered_facts": sum(1 for f in data.facts if f.trigger and f.trigger.depth > 1),
            "missing_cn_names": sum(1 for e in data.entities if not e.name_cn),
            "aliases": len({(a[0], a[1]) for a in data.aliases}),
            "variants": len(data.variants),
            "query_np_variants": len(data.query_np_variants),
            "query_np_form_facts": len(data.query_np_form_facts),
            "facts": len(data.facts),
            "effect_tags": tagged,
            "unknown_targets": dict(unknown_targets),
            "triggered_facts": sum(1 for f in data.facts if f.trigger),
            "missing_trigger_skills": sorted(data.missing_trigger_skills),
            "unmatchable_effects": catalog.diagnostics.get("unmatchable", []),
            "quests": len(quests.quests) if quests else 0,
            "quest_phases_with_detail": len(quests.phases) if quests else 0,
            "enemies": len(quests.enemies) if quests else 0,
            "missing_quest_phases": [list(p) for p in quests.missing_phases] if quests else [],
            "events": len(content.events) if content else 0,
            "gachas": len(content.gachas) if content else 0,
            "items": len(content.items) if content else 0,
            "mystic_codes": len(content.mystic_codes) if content else 0,
            "game_constants": len(content.constants.values) if content and content.constants else 0,
            "material_needs": len(content.materials) if content else 0,
            "drops": len(content.drops) if content else 0,
            "drop_source_region": (drop_region or meta.region) if content else None,
        }
        stats.update(extra_stats or {})  # 构建流程附加的统计（Mooncell 修订号、配置指纹等）一并持久化
        conn.execute(
            "INSERT INTO snapshot VALUES (?,?,?,?,?,?,?,?)",
            (
                meta.region,
                meta.provider,
                meta.info_hash,
                meta.data_ver,
                meta.fetched_at,
                json.dumps(meta.files),
                PARSER_VERSION,
                json.dumps(stats),
            ),
        )
        conn.commit()
    except Exception:
        conn.close()
        tmp.unlink(missing_ok=True)
        raise
    conn.close()
    os.replace(tmp, path)
    return stats


_ALIAS_PUNCT = re.compile(r"[\s·•・\-.()（）〔〕\[\]「」『』_]+")


def normalize_alias(text: str) -> str:
    """昵称归一：全角转半角、小写、去空格与常见标点。"""
    half = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else (" " if c == "\u3000" else c) for c in text)
    return _ALIAS_PUNCT.sub("", half.strip().lower())


class FactStore:
    """只读事实库。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._alias_index: dict[str, list[int]] | None = None
        self._detail_cache: dict[int, EntityDetail | None] = {}
        self._scalar_cache: dict[tuple, int | None] = {}
        self.entities: dict[int, Entity] = {
            r["id"]: Entity(
                r["id"],
                r["collection_no"],
                r["name"],
                r["name_cn"],
                r["class_name"],
                r["rarity"],
                r["kind"],
                r["subtype"],
            )
            for r in self._conn.execute("SELECT * FROM entity")
        }
        self.variants: dict[tuple[int, str, int], SkillVariant] = {}
        for r in self._conn.execute("SELECT * FROM skill_variant"):
            v = _row_to_variant(r)
            self.variants[(v.entity_id, v.source, v.id)] = v
        self.has_canonical_np_variants = bool(
            self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_np_variant'").fetchone()
        )
        by_entity: dict[int, list[SkillVariant]] = {}
        if self.has_canonical_np_variants:
            for row in self._conn.execute("SELECT * FROM query_np_variant ORDER BY entity_id, id"):
                v = _row_to_variant(row)
                by_entity.setdefault(v.entity_id, []).append(v)
        else:
            # 旧库无形态/切换信息，保守回退至单个默认宝具，不声称候选完整。
            defaults: dict[int, SkillVariant] = {}
            for v in self.variants.values():
                if v.source != "np":
                    continue
                prev = defaults.get(v.entity_id)
                if prev is None or (v.num == 1, v.priority, v.id) > (prev.num == 1, prev.priority, prev.id):
                    defaults[v.entity_id] = v
            by_entity = {eid: [v] for eid, v in defaults.items()}
        self._query_np_variants = {eid: tuple(variants) for eid, variants in by_entity.items()}

    def query_np_variants(self, entity_id: int) -> tuple[SkillVariant, ...]:
        """查询用宝具候选（满解锁，可达形态与切换）；旧库单宝具回退见 has_canonical_np_variants。"""
        return self._query_np_variants.get(entity_id, ())

    def query_np_facts(self, entity_id: int) -> tuple[tuple[FuncFact, frozenset[str]], ...]:
        """查询候选的效果事实（含跨实体变身）；不更改旧事实索引。"""
        ids = {v.id for v in self.query_np_variants(entity_id)}
        if not ids:
            return ()
        tables = [("func_fact", "effect_tag")]
        if self.has_canonical_np_variants:
            tables.append(("query_np_form_fact", "query_np_effect_tag"))
        marks = ",".join("?" for _ in ids)
        rows = []
        for facts, tags in tables:
            rows.extend(
                self._conn.execute(
                    f"SELECT f.*, group_concat(t.effect_key) AS tags FROM {facts} f "
                    f"LEFT JOIN {tags} t ON t.fact_id = f.fact_id "
                    f"WHERE f.entity_id = ? AND f.source = 'np' AND f.owner_id IN ({marks}) GROUP BY f.fact_id",
                    (entity_id, *sorted(ids)),
                )
            )
        rows.sort(key=lambda r: (r["owner_id"], r["position"], r["sub_position"]))
        return tuple((_row_to_fact(r), frozenset((r["tags"] or "").split(",")) - {""}) for r in rows)

    def detail(self, entity_id: int) -> EntityDetail | None:
        """实体详情（只读库，按实体缓存；计算器会反复读取同一从者）。"""
        if entity_id not in self._detail_cache:
            row = self._conn.execute("SELECT * FROM entity_detail WHERE entity_id=?", (entity_id,)).fetchone()
            self._detail_cache[entity_id] = _row_to_detail(row) if row else None
        return self._detail_cache[entity_id]

    def event_bonuses(self, entity_id: int) -> list:
        """从者的活动加成（R6.3f）；旧库无此表时为空。"""
        from server.gamedata.model import EventBonus

        try:
            rows = self._conn.execute("SELECT * FROM event_bonus WHERE entity_id=?", (entity_id,)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [
            EventBonus(
                r["entity_id"],
                r["skill_id"],
                r["name"],
                r["event_id"],
                r["func_type"],
                r["buff_type"],
                r["value"],
                tuple(json.loads(r["quest_traits"])),
                tuple(json.loads(r["ck_op"])),
                r["started_at"],
                r["ended_at"],
                r["slot"] if "slot" in r.keys() else 0,
                r["friendship_rank"] if "friendship_rank" in r.keys() else 0,
            )
            for r in rows
        ]

    def aliases(self, entity_id: int) -> list[str]:
        rows = self._conn.execute("SELECT alias FROM entity_alias WHERE entity_id=? ORDER BY alias", (entity_id,))
        return [r["alias"] for r in rows]

    def entities_by_alias(self, alias: str) -> list[Entity]:
        """昵称 → 实体；忽略大小写、全半角与空格 / 间隔号等标点（「CBA」「ｃｂａ」均命中「cba」）。"""
        if self._alias_index is None:
            index: dict[str, list[int]] = {}
            for r in self._conn.execute("SELECT alias, entity_id FROM entity_alias"):
                ids = index.setdefault(normalize_alias(r["alias"]), [])
                if r["entity_id"] not in ids:
                    ids.append(r["entity_id"])
            self._alias_index = index
        return [self.entities[i] for i in self._alias_index.get(normalize_alias(alias), []) if i in self.entities]

    def close(self) -> None:
        self._conn.close()

    def snapshot(self) -> dict:
        row = self._conn.execute("SELECT * FROM snapshot").fetchone()
        return {k: (json.loads(row[k]) if k in ("files", "built_stats") else row[k]) for k in row.keys()}

    def facts_of_entity(self, entity_id: int) -> list[tuple[FuncFact, frozenset[str]]]:
        """某实体的全部函数事实（含条件触发子技能）及其效果标签，按来源、技能、函数位置排序。"""
        rows = self._conn.execute(
            "SELECT f.*, group_concat(t.effect_key) AS tags FROM func_fact f "
            "LEFT JOIN effect_tag t ON t.fact_id = f.fact_id WHERE f.entity_id = ? "
            "GROUP BY f.fact_id ORDER BY f.source, f.owner_id, f.position, f.sub_position",
            (entity_id,),
        ).fetchall()
        return [(_row_to_fact(r), frozenset((r["tags"] or "").split(",")) - {""}) for r in rows]

    def facts_for_effects(self, keys: frozenset[str]) -> list[tuple[FuncFact, frozenset[str]]]:
        """取带有任一效果标签的函数事实，附带它命中的标签。"""
        if not keys:
            return []
        marks = ",".join("?" * len(keys))
        rows = self._conn.execute(
            f"SELECT f.*, group_concat(t.effect_key) AS tags FROM func_fact f "
            f"JOIN effect_tag t ON t.fact_id = f.fact_id WHERE t.effect_key IN ({marks}) "
            f"GROUP BY f.fact_id",
            tuple(sorted(keys)),
        ).fetchall()
        return [(_row_to_fact(r), frozenset(r["tags"].split(","))) for r in rows]

    # ── 关卡 ──

    def quests(
        self,
        *,
        name_contains: str | None = None,
        quest_type: str | None = None,
        war_id: int | None = None,
        with_detail_only: bool = False,
        limit: int = 50,
    ) -> list[Quest]:
        sql = "SELECT * FROM quest WHERE 1=1"
        args: list = []
        if name_contains:
            sql += " AND (name LIKE ? OR original_name LIKE ? OR war_name LIKE ?)"
            args += [f"%{name_contains}%"] * 3
        if quest_type:
            sql += " AND type = ?"
            args.append(quest_type)
        if war_id is not None:
            sql += " AND war_id = ?"
            args.append(war_id)
        if with_detail_only:
            sql += " AND id IN (SELECT quest_id FROM quest_phase)"
        sql += " ORDER BY war_id, id LIMIT ?"
        args.append(limit)
        return [_row_to_quest(r) for r in self._conn.execute(sql, args)]

    def mystic_code(self, mc_id: int):
        """魔术礼装（名称、技能顺序与是否换人）；不存在时返回 None。"""
        from server.gamedata.content import MysticCode, MysticCodeSkill

        try:
            r = self._conn.execute("SELECT * FROM mystic_code WHERE id=?", (mc_id,)).fetchone()
        except sqlite3.OperationalError:  # 旧库无此表
            return None
        if r is None:
            return None
        skills = tuple(
            MysticCodeSkill(
                **{
                    **sk,
                    "np_charges": tuple((t, tuple(v)) for t, v in sk.get("np_charges", [])),
                    "buffs": tuple((t, b, tuple(v), tuple(cs), tuple(co)) for t, b, v, cs, co in sk.get("buffs", [])),
                    "cooldown": tuple(sk.get("cooldown", [])),
                    "buff_turns": tuple(tuple(x) for x in sk.get("buff_turns", [])),
                    "buff_counts": tuple(tuple(x) for x in sk.get("buff_counts", [])),
                }
            )
            for sk in json.loads(r["skills"])
        )
        return MysticCode(r["id"], r["name"], skills, r["max_lv"], r["name_cn"])

    # ── 计算用常量（R6.0）──────────────────────────────────

    def _scalar(self, sql: str, args: tuple = ()) -> int | None:
        key = (sql, args)
        if key in self._scalar_cache:
            return self._scalar_cache[key]
        try:
            row = self._conn.execute(sql, args).fetchone()
        except sqlite3.OperationalError:  # 旧库无此表
            return None
        self._scalar_cache[key] = None if row is None else row[0]
        return self._scalar_cache[key]

    def constant(self, key: str) -> int | None:
        return self._scalar("SELECT value FROM game_constant WHERE key=?", (key,))

    def max_user_cost(self) -> int | None:
        """御主满级的 COST 上限。"""
        return self._scalar("SELECT max_cost FROM user_level ORDER BY lv DESC LIMIT 1")

    def class_attack_rate(self, class_name: str) -> int | None:
        return self._scalar("SELECT rate FROM class_attack_rate WHERE class_name=?", (class_name,))

    def class_relation(self, atk: str, dfn: str) -> int | None:
        return self._scalar("SELECT rate FROM class_relation WHERE atk=? AND def=?", (atk, dfn))

    def attribute_relation(self, atk: str, dfn: str) -> int | None:
        return self._scalar("SELECT rate FROM attribute_relation WHERE atk=? AND def=?", (atk, dfn))

    def board_buffs(self, class_name: str, *, grand: bool) -> list:
        """某职阶的职阶星图（grand=False）或冠位强化盘（grand=True）点满后的 Buff；旧库无此表时为空。"""
        from server.gamedata.battle_field import BoardBuff

        try:
            rows = self._conn.execute("SELECT * FROM board_buff WHERE grand=?", (int(grand),)).fetchall()
        except sqlite3.OperationalError:
            return []
        out = []
        for r in rows:
            classes = tuple(json.loads(r["classes"]))
            if class_name not in classes:
                continue
            prog = json.loads(r["progress"] or "{}")
            out.append(
                BoardBuff(
                    r["board_id"], bool(r["grand"]), classes, r["skill_id"], r["name"], r["buff_type"], r["target"],
                    r["value"], tuple(json.loads(r["ck_self"])), tuple(json.loads(r["ck_op"])),
                    tuple(json.loads(r["functvals"])),
                    squares=tuple(tuple(x) for x in prog.get("squares", [])),
                    level_values=tuple(prog.get("level_values", [])),
                    cond_type=prog.get("cond_type", 0), cond_max_count=prog.get("cond_max_count", 0),
                    cond_max_value=prog.get("cond_max_value", 0),
                )
            )  # fmt: skip
        return out

    def grand_graph(self, class_name: str):
        """冠位职阶加成（按基础职阶或冠位职阶查）；不存在时返回 None。"""
        from server.gamedata.battle_field import GrandGraph

        try:
            r = self._conn.execute(
                "SELECT * FROM grand_graph WHERE base_class=? OR grand_class=?", (class_name, class_name)
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if r is None:
            return None
        return GrandGraph(
            r["base_class"], r["grand_class"], r["adjust_atk"], r["adjust_hp"], tuple(json.loads(r["traits"]))
        )

    def field_buffs(self, quest_id: int, phase: int) -> list:
        """关卡阶段的场地效果（开场施放）；旧库无此表时为空。"""
        from server.gamedata.battle_field import FieldBuff

        try:
            rows = self._conn.execute(
                "SELECT * FROM field_buff WHERE quest_id=? AND phase=?", (quest_id, phase)
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [
            FieldBuff(
                r["quest_id"], r["phase"], r["ai_id"], r["name"], r["buff_type"], r["target"], r["team"], r["value"],
                tuple(json.loads(r["functvals"])), tuple(json.loads(r["ck_self"])), tuple(json.loads(r["ck_op"])),
                bool(r["conditional"]),
                tuple(tuple(x) for x in json.loads(r["relation"] or "[]")) if "relation" in r.keys() else (),
            )
            for r in rows
        ]  # fmt: skip

    def progress_group(self, quest_id: int) -> tuple[str, str] | None:
        """关卡所属的活动进度组（组名, 据点标签），如终章决断战；不属于时为 None。"""
        try:
            row = self._conn.execute("SELECT grp, label FROM progress_quest WHERE quest_id=?", (quest_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return (row[0], row[1]) if row else None

    def progress_quests(self, group: str) -> list[tuple[int, str]]:
        try:
            rows = self._conn.execute(
                "SELECT quest_id, label FROM progress_quest WHERE grp=? ORDER BY quest_id", (group,)
            )
        except sqlite3.OperationalError:
            return []
        return [(r[0], r[1]) for r in rows]

    def progress_buffs(self, group: str, count: int) -> list:
        """已击破 count 个据点时施加在敌方的 Buff。"""
        from server.gamedata.battle_field import ProgressBuff

        try:
            rows = self._conn.execute("SELECT * FROM progress_buff WHERE grp=? AND count=?", (group, count)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [
            ProgressBuff(r["grp"], r["count"], r["name"], r["buff_type"], r["value"], tuple(json.loads(r["ck_op"])))
            for r in rows
        ]

    def mystic_codes(self) -> list:
        """全部魔术礼装（名称解析用）。"""
        try:
            ids = [r[0] for r in self._conn.execute("SELECT id FROM mystic_code ORDER BY id")]
        except sqlite3.OperationalError:
            return []
        return [self.mystic_code(i) for i in ids]

    def quest(self, quest_id: int) -> Quest | None:
        row = self._conn.execute("SELECT * FROM quest WHERE id = ?", (quest_id,)).fetchone()
        return _row_to_quest(row) if row else None

    def quest_phase(self, quest_id: int, phase: int) -> QuestPhase | None:
        r = self._conn.execute("SELECT * FROM quest_phase WHERE quest_id=? AND phase=?", (quest_id, phase)).fetchone()
        if r is None:
            return None
        return QuestPhase(
            r["quest_id"], r["phase"], tuple(json.loads(r["field_traits"])), r["stage_count"], r["bond"], r["exp"]
        )

    def restrictions(self, quest_id: int, phase: int) -> list[QuestRestriction]:
        rows = self._conn.execute("SELECT * FROM quest_restriction WHERE quest_id=? AND phase=?", (quest_id, phase))
        return [
            QuestRestriction(
                r["quest_id"],
                r["phase"],
                r["restriction_id"],
                r["type"],
                r["range_type"],
                tuple(json.loads(r["target_vals"])),
                tuple(json.loads(r["target_vals2"])),
                r["name"],
                r["notice"],
            )
            for r in rows
        ]

    def enemy_display_name(self, name: str) -> str:
        """敌人显示名：与从者同名（日服导出为英文名）时用该从者的中文名；同名对应多个中文名或没有中文名时保留原名。"""
        cache = self.__dict__.get("_enemy_names")
        if cache is None:
            names: dict[str, set[str]] = {}
            for e in self.entities.values():
                if e.kind == "servant" and e.name and e.name_cn:
                    names.setdefault(e.name, set()).add(e.name_cn)
            cache = {k: next(iter(v)) for k, v in names.items() if len(v) == 1}
            self.__dict__["_enemy_names"] = cache
        return cache.get(name, name)

    def enemies(self, quest_id: int, phase: int) -> list[Enemy]:
        rows = self._conn.execute(
            "SELECT * FROM enemy WHERE quest_id=? AND phase=? ORDER BY wave, deck, deck_id", (quest_id, phase)
        )
        result = []
        for r in rows:
            np_raw = json.loads(r["noble_phantasm"])
            result.append(
                Enemy(
                    quest_id=r["quest_id"],
                    phase=r["phase"],
                    wave=r["wave"],
                    unique_id=r["unique_id"],
                    deck=r["deck"],
                    deck_id=r["deck_id"],
                    npc_id=r["npc_id"],
                    svt_id=r["svt_id"],
                    name=self.enemy_display_name(r["name"]),
                    class_name=r["class_name"],
                    attribute=r["attribute"],
                    lv=r["lv"],
                    hp=r["hp"],
                    atk=r["atk"],
                    death_rate=r["death_rate"],
                    charge_turn=r["charge_turn"],
                    role_type=r["role_type"],
                    traits=tuple(json.loads(r["traits"])),
                    shift_npc_ids=tuple(json.loads(r["shift_npc_ids"])),
                    skills=tuple(tuple(x) for x in json.loads(r["skills"])),
                    noble_phantasm=tuple(np_raw) if np_raw else None,
                    passive_ids=tuple(json.loads(r["passive_ids"])),
                    td_rate=r["td_rate"] or 1000,
                )
            )
        return result


def _row_to_quest(r: sqlite3.Row) -> Quest:
    return Quest(
        id=r["id"],
        name=r["name"],
        original_name=r["original_name"],
        type=r["type"],
        war_id=r["war_id"],
        war_name=r["war_name"],
        spot_name=r["spot_name"],
        recommend_lv=r["recommend_lv"],
        phases=tuple(json.loads(r["phases"])),
        phases_with_enemies=tuple(json.loads(r["phases_with_enemies"])),
        opened_at=r["opened_at"],
        closed_at=r["closed_at"],
        consume=r["consume"] or 0,
        consume_type=r["consume_type"] or "",
        after_clear=r["after_clear"] or "",
        flags=tuple(json.loads(r["flags"] or "[]")),
    )


def _variant_row(v: SkillVariant) -> tuple:
    return (
        v.entity_id,
        v.source,
        v.id,
        v.num,
        v.priority,
        v.strength_status,
        v.cond_quest_id,
        v.cond_quest_phase,
        v.cond_lv,
        v.cond_limit_count,
        v.name,
        v.name_cn,
        json.dumps(v.cooldown),
        v.td_card,
        json.dumps(v.td_effect_flags),
        json.dumps(v.td_distribution),
        json.dumps(v.td_np_gain),
        v.td_rank,
        v.td_type,
    )


def _row_to_variant(r: sqlite3.Row) -> SkillVariant:
    return SkillVariant(
        entity_id=r["entity_id"],
        source=r["source"],
        id=r["id"],
        num=r["num"],
        priority=r["priority"],
        strength_status=r["strength_status"],
        cond_quest_id=r["cond_quest_id"],
        cond_quest_phase=r["cond_quest_phase"],
        cond_lv=r["cond_lv"],
        cond_limit_count=r["cond_limit_count"],
        name=r["name"],
        name_cn=r["name_cn"],
        cooldown=tuple(json.loads(r["cooldown"] or "[]")),
        td_card=r["td_card"] or "",
        td_effect_flags=tuple(json.loads(r["td_effect_flags"] or "[]")),
        td_distribution=tuple(json.loads(r["td_distribution"] or "[]")),
        td_np_gain=tuple(tuple(x) for x in json.loads(r["td_np_gain"] or "[]")),
        td_rank=r["td_rank"] or "",
        td_type=r["td_type"] or "",
        np_form_availability=tuple(NpFormAvailability(*a) for a in json.loads(r["np_form_availability"]))
        if "np_form_availability" in r.keys()
        else (),
    )


def _detail_row(d: EntityDetail) -> tuple:
    return (
        d.entity_id,
        d.atk_base,
        d.atk_max,
        d.hp_base,
        d.hp_max,
        d.lv_max,
        d.cost,
        json.dumps(d.cards),
        d.attribute,
        d.gender,
        json.dumps(d.traits),
        json.dumps([asdict(t) for t in d.trait_adds]),
        d.star_gen,
        d.star_absorb,
        d.instant_death_chance,
        json.dumps(d.hits_distribution),
        json.dumps(d.bond_growth),
        json.dumps(d.atk_growth),
    )


def _row_to_detail(r: sqlite3.Row) -> EntityDetail:
    return EntityDetail(
        entity_id=r["entity_id"],
        atk_base=r["atk_base"],
        atk_max=r["atk_max"],
        hp_base=r["hp_base"],
        hp_max=r["hp_max"],
        lv_max=r["lv_max"],
        cost=r["cost"],
        cards=tuple(json.loads(r["cards"])),
        attribute=r["attribute"],
        gender=r["gender"],
        traits=tuple(json.loads(r["traits"])),
        trait_adds=tuple(TraitAdd(**{**t, "traits": tuple(t["traits"])}) for t in json.loads(r["trait_adds"])),
        star_gen=r["star_gen"],
        star_absorb=r["star_absorb"],
        instant_death_chance=r["instant_death_chance"],
        hits_distribution=tuple((c, tuple(h)) for c, h in json.loads(r["hits_distribution"])),
        bond_growth=tuple(json.loads(r["bond_growth"] or "[]")),
        atk_growth=tuple(json.loads((r["atk_growth"] if "atk_growth" in r.keys() else None) or "[]")),
    )


def _row_to_fact(r: sqlite3.Row) -> FuncFact:
    buff = None
    if r["buff_type"] is not None:
        buff = BuffRef(
            id=r["buff_id"],
            type=r["buff_type"],
            ck_self=tuple(json.loads(r["buff_ck_self"])),
            ck_op=tuple(json.loads(r["buff_ck_op"])),
            vals=tuple(json.loads(r["buff_vals"])),
        )
    return FuncFact(
        entity_id=r["entity_id"],
        source=r["source"],
        owner_id=r["owner_id"],
        position=r["position"],
        func_id=r["func_id"],
        func_type=r["func_type"],
        target=target_spec(r["target_type"]),
        team=r["team"],
        player_visible=bool(r["player_visible"]),
        buff=buff,
        functvals=tuple(json.loads(r["functvals"])),
        trait_vals=tuple(json.loads(r["trait_vals"])),
        target_groups=tuple(
            tuple(g) for g in json.loads((r["target_groups"] if "target_groups" in r.keys() else None) or "[]")
        ),
        values=tuple(tuple(row) for row in json.loads(r["value_matrix"])),
        turns=tuple(tuple(row) for row in json.loads(r["turn_matrix"] or "[]")),
        svals_raw=tuple(tuple(row) for row in json.loads(r["svals_raw"] or "[]")),
        follower_svals=tuple(
            tuple(row) for row in json.loads((r["follower_svals"] if "follower_svals" in r.keys() else None) or "[]")
        ),
        counts=tuple(tuple(row) for row in json.loads(r["count_matrix"] or "[]")),
        quest_traits=tuple(json.loads((r["quest_traits"] if "quest_traits" in r.keys() else None) or "[]")),
        trigger=(
            TriggerRef(
                r["trigger_buff_type"],
                r["trigger_skill_id"],
                r["sub_position"],
                r["trigger_depth"],
                tuple(tuple(x) for x in json.loads(r["trigger_window"] or "[]")),
            )
            if r["trigger_buff_type"]
            else None
        ),
    )
