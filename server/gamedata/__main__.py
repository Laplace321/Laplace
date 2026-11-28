"""构建事实库。

python -m server.gamedata build              # 用本地快照构建
python -m server.gamedata build --fetch      # 先检测 Atlas 数据变化，有变化才下载
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from server.gamedata.catalog import EffectCatalog
from server.gamedata.ingest import cn_name_map, ingest_equips, ingest_servants
from server.gamedata.quests import ingest_quests, select_detail_phases
from server.gamedata.snapshot import (
    RAW_DIR,
    TRIGGER_FILE,
    fetch_quest_phases,
    fetch_snapshot,
    fetch_trigger_skills_recursive,
    load_quest_phases,
    load_snapshot,
    load_wars,
    write_trigger_file,
)
from server.gamedata.store import build_store

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def default_db_path(region: str) -> Path:
    return DATA_DIR / f"gamedata_{region}.sqlite"


def _trigger_types() -> list[str]:
    schema = json.loads((KNOWLEDGE_DIR / "effect_schema.json").read_text(encoding="utf-8"))
    return schema.get("triggerBuffTypes", [])


def _build_quests(region: str, fetch: bool, force: bool):
    """返回 (关卡导入结果或 None, 本次新拉取的阶段数)。"""
    wars = load_wars(region, RAW_DIR)
    if not wars:
        print("快照中没有 nice_war.json，跳过关卡数据（使用 --fetch 下载）")
        return None, 0
    config = json.loads((CONFIG_DIR / "quest_sync.json").read_text(encoding="utf-8"))
    pairs = select_detail_phases(wars, config)
    fetched = 0
    if fetch:
        fetched, failed = fetch_quest_phases(
            pairs, region, RAW_DIR, force=force, workers=int(config.get("requestWorkers", 4))
        )
        print(f"关卡阶段明细：范围 {len(pairs)}，本次拉取 {fetched}，失败 {len(failed)}")
    return ingest_quests(wars, load_quest_phases(pairs, region, RAW_DIR), pairs), fetched


def build(region: str, fetch: bool, force: bool, refresh_triggers: bool = False) -> int:
    trigger_types = _trigger_types()
    if fetch:
        meta, changed = fetch_snapshot(region, RAW_DIR, force=force, trigger_types=trigger_types)
        print(f"快照 {region} hash={meta.info_hash} dataVer={meta.data_ver} {'已更新' if changed else '无变化'}")
    quests, new_phases = _build_quests(region, fetch, force)
    if fetch and not changed and not new_phases and default_db_path(region).exists() and not force:
        print("数据未变化，跳过构建")
        return 0
    snap = load_snapshot(region, RAW_DIR)
    if refresh_triggers or not (RAW_DIR / region / TRIGGER_FILE).exists():
        # 手工放置的快照缺少子技能文件时补拉（含礼装与多层触发）
        print("补拉条件触发子技能...")
        found, missing = fetch_trigger_skills_recursive([*snap.servants, *snap.equips], trigger_types, region)
        write_trigger_file(RAW_DIR / region, found, missing)
        snap = load_snapshot(region, RAW_DIR)
    mappings = json.loads((KNOWLEDGE_DIR / "mappings.json").read_text(encoding="utf-8"))
    catalog = EffectCatalog.load_default(snap.buff_actions)
    data = ingest_servants(
        snap.servants,
        cn_name_map(mappings),
        trigger_skills=snap.trigger_skills,
        trigger_types=trigger_types,
        cn_names_by_id=snap.cn_names_by_id,
    )
    ingest_equips(
        snap.equips,
        cn_names_by_id=snap.cn_names_by_id,
        trigger_skills=snap.trigger_skills,
        trigger_types=trigger_types,
        result=data,
    )
    stats = build_store(default_db_path(region), data, catalog, snap.meta, quests)
    if len(stats.get("missing_quest_phases", [])) > 20:
        stats["missing_quest_phases"] = stats["missing_quest_phases"][:20] + ["..."]
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.gamedata")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="构建事实库")
    b.add_argument("--region", default="JP", choices=["JP", "CN"])
    b.add_argument("--fetch", action="store_true", help="先检测并下载 Atlas 新快照")
    b.add_argument("--force", action="store_true", help="忽略变更检测强制下载与构建")
    b.add_argument("--refresh-triggers", action="store_true", help="重新拉取条件触发子技能（不重下快照）")
    args = parser.parse_args(argv)
    if args.cmd == "build":
        return build(args.region, args.fetch, args.force, args.refresh_triggers)
    return 1


if __name__ == "__main__":
    sys.exit(main())
