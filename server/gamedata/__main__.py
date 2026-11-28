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
from server.gamedata.ingest import cn_name_map, ingest_servants
from server.gamedata.snapshot import (
    RAW_DIR,
    TRIGGER_FILE,
    collect_trigger_skill_ids,
    fetch_snapshot,
    fetch_trigger_skills,
    load_snapshot,
    write_trigger_file,
)
from server.gamedata.store import build_store

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"


def default_db_path(region: str) -> Path:
    return DATA_DIR / f"gamedata_{region}.sqlite"


def _trigger_types() -> list[str]:
    schema = json.loads((KNOWLEDGE_DIR / "effect_schema.json").read_text(encoding="utf-8"))
    return schema.get("triggerBuffTypes", [])


def build(region: str, fetch: bool, force: bool) -> int:
    trigger_types = _trigger_types()
    if fetch:
        meta, changed = fetch_snapshot(region, RAW_DIR, force=force, trigger_types=trigger_types)
        print(f"快照 {region} hash={meta.info_hash} dataVer={meta.data_ver} {'已更新' if changed else '无变化'}")
        if not changed and default_db_path(region).exists() and not force:
            print("数据未变化，跳过构建")
            return 0
    snap = load_snapshot(region, RAW_DIR)
    if not (RAW_DIR / region / TRIGGER_FILE).exists():
        # 手工放置的快照缺少子技能文件时补拉一次
        ids = collect_trigger_skill_ids(snap.servants, trigger_types)
        print(f"补拉条件触发子技能 {len(ids)} 个...")
        found, missing = fetch_trigger_skills(ids, region)
        write_trigger_file(RAW_DIR / region, found, missing)
        snap = load_snapshot(region, RAW_DIR)
    mappings = json.loads((KNOWLEDGE_DIR / "mappings.json").read_text(encoding="utf-8"))
    catalog = EffectCatalog.load_default(snap.buff_actions)
    data = ingest_servants(
        snap.servants,
        cn_name_map(mappings),
        trigger_skills=snap.trigger_skills,
        trigger_types=trigger_types,
    )
    stats = build_store(default_db_path(region), data, catalog, snap.meta)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.gamedata")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="构建事实库")
    b.add_argument("--region", default="JP", choices=["JP", "CN"])
    b.add_argument("--fetch", action="store_true", help="先检测并下载 Atlas 新快照")
    b.add_argument("--force", action="store_true", help="忽略变更检测强制下载与构建")
    args = parser.parse_args(argv)
    if args.cmd == "build":
        return build(args.region, args.fetch, args.force)
    return 1


if __name__ == "__main__":
    sys.exit(main())
