"""SQLite 事实库。

一份数据库对应一个快照：来源元数据、实体、技能版本、函数事实和效果标签。
效果标签由效果目录在构建时物化，查询按标签索引取候选，再由 query 层按等级/对象/阈值精筛。
构建写入临时文件后原子替换，构建失败不影响正在服务的旧库。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from server.gamedata.catalog import EffectCatalog
from server.gamedata.ingest import IngestResult
from server.gamedata.model import BuffRef, Entity, FuncFact, SkillVariant, TriggerRef
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.targets import target_spec

PARSER_VERSION = "2026.11.28-1"

_SCHEMA = """
CREATE TABLE snapshot (
    region TEXT, provider TEXT, info_hash TEXT, data_ver INTEGER, fetched_at TEXT,
    files TEXT, parser_version TEXT, built_stats TEXT
);
CREATE TABLE entity (
    id INTEGER PRIMARY KEY, collection_no INTEGER, name TEXT, name_cn TEXT,
    class_name TEXT, rarity INTEGER, kind TEXT
);
CREATE TABLE skill_variant (
    entity_id INTEGER, source TEXT, id INTEGER, num INTEGER, priority INTEGER,
    strength_status INTEGER, cond_quest_id INTEGER, cond_quest_phase INTEGER,
    cond_lv INTEGER, cond_limit_count INTEGER, name TEXT,
    PRIMARY KEY (entity_id, source, id)
);
CREATE TABLE func_fact (
    fact_id INTEGER PRIMARY KEY, entity_id INTEGER, source TEXT, owner_id INTEGER,
    position INTEGER, trigger_buff_type TEXT, trigger_skill_id INTEGER, sub_position INTEGER,
    func_id INTEGER, func_type TEXT, target_type TEXT, team TEXT,
    player_visible INTEGER, buff_id INTEGER, buff_type TEXT, buff_ck_self TEXT,
    buff_ck_op TEXT, buff_vals TEXT, functvals TEXT, trait_vals TEXT, value_matrix TEXT, svals_raw TEXT,
    UNIQUE (entity_id, source, owner_id, position, trigger_skill_id, sub_position)
);
CREATE TABLE effect_tag (fact_id INTEGER, effect_key TEXT, PRIMARY KEY (fact_id, effect_key));
CREATE INDEX idx_effect_tag_key ON effect_tag (effect_key);
"""


def build_store(path: Path, data: IngestResult, catalog: EffectCatalog, meta: SnapshotMeta) -> dict:
    """构建事实库并原子替换到 path。返回构建统计（含未知目标、无单位标签等诊断）。"""
    tmp = path.with_suffix(path.suffix + ".building")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    unknown_targets: Counter[str] = Counter()
    tagged = 0
    try:
        conn.executescript(_SCHEMA)
        conn.executemany(
            "INSERT INTO entity VALUES (?,?,?,?,?,?,?)",
            [(e.id, e.collection_no, e.name, e.name_cn, e.class_name, e.rarity, e.kind) for e in data.entities],
        )
        conn.executemany(
            "INSERT INTO skill_variant VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [tuple(asdict(v).values()) for v in data.variants],
        )
        tag_rows: list[tuple[int, str]] = []
        for fact_id, f in enumerate(data.facts, start=1):
            if not f.target.known:
                unknown_targets[f.target.raw] += 1
            b = f.buff
            conn.execute(
                "INSERT INTO func_fact VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fact_id,
                    f.entity_id,
                    f.source,
                    f.owner_id,
                    f.position,
                    f.trigger.buff_type if f.trigger else None,
                    f.trigger.skill_id if f.trigger else None,
                    f.trigger.sub_position if f.trigger else -1,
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
                    json.dumps(f.values),
                    json.dumps(f.svals_raw, ensure_ascii=False),
                ),
            )
            for key in catalog.match(f):
                tag_rows.append((fact_id, key))
        conn.executemany("INSERT OR IGNORE INTO effect_tag VALUES (?,?)", tag_rows)
        tagged = len(tag_rows)
        stats = {
            "entities": len(data.entities),
            "variants": len(data.variants),
            "facts": len(data.facts),
            "effect_tags": tagged,
            "unknown_targets": dict(unknown_targets),
            "triggered_facts": sum(1 for f in data.facts if f.trigger),
            "missing_trigger_skills": sorted(data.missing_trigger_skills),
            "unmatchable_effects": catalog.diagnostics.get("unmatchable", []),
        }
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


class FactStore:
    """只读事实库。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.entities: dict[int, Entity] = {
            r["id"]: Entity(
                r["id"], r["collection_no"], r["name"], r["name_cn"], r["class_name"], r["rarity"], r["kind"]
            )
            for r in self._conn.execute("SELECT * FROM entity")
        }
        self.variants: dict[tuple[int, str, int], SkillVariant] = {}
        for r in self._conn.execute("SELECT * FROM skill_variant"):
            v = SkillVariant(**{k: r[k] for k in r.keys()})
            self.variants[(v.entity_id, v.source, v.id)] = v

    def close(self) -> None:
        self._conn.close()

    def snapshot(self) -> dict:
        row = self._conn.execute("SELECT * FROM snapshot").fetchone()
        return {k: (json.loads(row[k]) if k in ("files", "built_stats") else row[k]) for k in row.keys()}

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
        values=tuple(tuple(row) for row in json.loads(r["value_matrix"])),
        trigger=(
            TriggerRef(r["trigger_buff_type"], r["trigger_skill_id"], r["sub_position"])
            if r["trigger_buff_type"]
            else None
        ),
    )
