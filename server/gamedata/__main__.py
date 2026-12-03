"""事实库命令行。

python -m server.gamedata build [--region JP|CN] [--fetch] [--force]   # 构建一个区服
python -m server.gamedata sync [--region JP --region CN] [--force]     # 定时同步（锁 + 诊断 + 告警 + 状态）
python -m server.gamedata eval-ir [--json]                              # 查询中间语言评测集（标准 IR → 结果）
python -m server.gamedata ir-schema                                     # 输出查询中间语言的 JSON Schema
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
    e = sub.add_parser("eval-ir", help="查询中间语言评测集：标准 IR → 执行结果断言")
    e.add_argument("--json", action="store_true", help="输出 JSON")
    e.add_argument("--llm", action="store_true", help="用真实大模型把问题写成 IR 后再断言（需配置大模型密钥）")
    e.add_argument("--model", help="与 --llm 一起使用：指定模型（模型选型对比）")
    sub.add_parser("ir-schema", help="输出查询中间语言的 JSON Schema（效果名、职阶为枚举）")
    from server.gamedata.quality_eval import add_arguments, run_cli

    add_arguments(sub.add_parser("eval", help="统一质量评测与上线冒烟"))
    args = parser.parse_args(argv)
    if args.cmd == "eval":
        try:
            return run_cli(args)
        except (ValueError, OSError) as exc:
            print(f"评测无法执行：{exc}", file=sys.stderr)
            return 2
    if args.cmd in ("eval-ir", "ir-schema"):
        return _ir_command(args)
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


def _ir_command(args) -> int:
    from server.gamedata.ir_eval import default_context, evaluate

    ctx = default_context()
    if args.cmd == "ir-schema":
        from server.gamedata.ir import query_json_schema

        store = next(iter(ctx.stores.values()))
        naming = next(iter(ctx.namings.values()))
        classes = {e.class_name for e in store.entities.values() if e.kind == "servant"}
        print(json.dumps(query_json_schema(ctx.catalog, naming, classes), ensure_ascii=False, indent=2))
        return 0
    if args.llm:
        import asyncio
        from pathlib import Path

        from dotenv import load_dotenv

        # 与服务入口一致：从仓库根目录 .env 读取大模型配置（必须在导入大模型模块之前）
        load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
        from server.gamedata.ir_eval import evaluate_with_llm

        pairs = asyncio.run(evaluate_with_llm(ctx, model=args.model))
        results = [r for r, _ in pairs]
        irs = {r.question: ir for r, ir in pairs}
    else:
        results, irs = evaluate(ctx), {}
    passed = sum(r.passed for r in results)
    if args.json:
        rows = [
            {
                "问题": r.question,
                "通过": r.passed,
                "状态": r.status,
                "问题列表": r.problems,
                "查询": irs.get(r.question),
                "耗时秒": round(r.seconds, 2),
                "修正次数": r.repairs,
                "tokens": r.tokens,
                "模型": r.model,
            }
            for r in results
        ]
        print(json.dumps({"通过": passed, "总数": len(results), "明细": rows}, ensure_ascii=False, indent=2))
    else:
        for r in results:
            print(("✓ " if r.passed else "✗ ") + r.question + ("" if r.passed else "  " + "；".join(r.problems)))
        print(f"通过 {passed} / {len(results)}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
