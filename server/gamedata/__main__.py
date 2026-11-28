"""事实库命令行。

python -m server.gamedata build [--region JP|CN] [--fetch] [--force]   # 构建一个区服
python -m server.gamedata sync [--region JP --region CN] [--force]     # 定时同步（锁 + 诊断 + 告警 + 状态）
"""

from __future__ import annotations

import argparse
import json
import sys

from server.gamedata.builder import build_region
from server.gamedata.sync import run_sync


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.gamedata")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="构建一个区服的事实库")
    b.add_argument("--region", default="JP", choices=["JP", "CN"])
    b.add_argument("--fetch", action="store_true", help="先检测并下载 Atlas 新快照")
    b.add_argument("--force", action="store_true", help="忽略变更检测强制下载与构建")
    b.add_argument("--refresh-triggers", action="store_true", help="重新拉取条件触发子技能（不重下快照）")
    a = sub.add_parser("audit", help="全量审计事实库（缺陷类别、根因层、数量与示例）")
    a.add_argument("--region", default="JP", choices=["JP", "CN"])
    a.add_argument("--json", action="store_true", help="输出 JSON")
    s = sub.add_parser("sync", help="定时同步：逐区服检测变化并构建，诊断异常并告警")
    s.add_argument("--region", action="append", choices=["JP", "CN"], help="可重复；默认 JP 与 CN")
    s.add_argument("--force", action="store_true", help="忽略变更检测强制下载与构建")
    s.add_argument("--no-alert", action="store_true", help="只写状态文件，不发送告警")
    args = parser.parse_args(argv)
    if args.cmd == "build":
        stats = build_region(args.region, args.fetch, args.force, args.refresh_triggers)
        if stats is not None:
            shown = dict(stats)
            if len(shown.get("missing_quest_phases", [])) > 20:
                shown["missing_quest_phases"] = shown["missing_quest_phases"][:20] + ["..."]
            print(json.dumps(shown, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "audit":
        from server.gamedata.audit import findings_to_dict, load_trait_names, run_audit
        from server.gamedata.builder import default_db_path
        from server.gamedata.catalog import EffectCatalog
        from server.gamedata.snapshot import BUFF_ACTION_FILE, RAW_DIR
        from server.gamedata.store import FactStore

        store = FactStore(default_db_path(args.region))
        actions = json.loads((RAW_DIR / args.region / BUFF_ACTION_FILE).read_text(encoding="utf-8"))
        findings = run_audit(store, EffectCatalog.load_default(actions), trait_names=load_trait_names())
        if args.json:
            print(json.dumps(findings_to_dict(findings), ensure_ascii=False, indent=2))
        else:
            for f in findings:
                print(f"[{f.check}] {f.layer} {f.kind:6} {f.count:>6}  {f.title}")
        return 1 if any(f.kind == "hard" and f.count for f in findings) else 0
    if args.cmd == "sync":
        # 先构建国服：日服库按 ID 关联国服官方中文名
        status = run_sync(args.region or ["CN", "JP"], force=args.force, alert=not args.no_alert)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if all(r["result"] != "failed" for r in status["regions"].values()) else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
