"""One entry point for fixed regressions, live replay, and deployment smoke checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import httpx

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "tests/fixtures/quality_cases.json"


def add_arguments(parser):
    parser.add_argument("--profile", choices=("fixed", "live", "release", "smoke"), default="fixed")
    parser.add_argument("--case", action="append", default=[], help="用例编号，可重复")
    parser.add_argument("--fixtures", type=Path, default=CASES, help="用例文件")
    parser.add_argument("--baseline", type=Path, help="同数据与模型条件下的基线 JSON")
    parser.add_argument("--report", type=Path, help="保存 JSON 与同名 Markdown 报告")
    parser.add_argument("--url", help="仅 smoke 使用，目标站点 URL")
    parser.add_argument("--revision", help="仅 smoke 使用，部署流程确认的线上提交")
    parser.add_argument("--repeat", type=int, default=1, choices=range(1, 4), help="独立复跑次数，保留每次结果")


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _snapshot():
    from server.gamedata.runtime import query_data_files

    inputs = list(query_data_files())
    missing = [str(p.relative_to(ROOT)) for p in inputs if not p.is_file()]
    if missing:
        raise FileNotFoundError("请准备国服、日服事实库、日服 Buff 数据及共享队伍包，缺少 " + "、".join(missing))
    return {str(p.relative_to(ROOT)): _digest(p) for p in inputs}


def _fixed(cases, selected, temp):
    from server.gamedata.ir_eval import default_context, evaluate

    results = []
    junit = temp / "pytest.xml"
    targets = list(dict.fromkeys(target for case in cases for target in case.get("tests", [])))
    if targets:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *targets, f"--junitxml={junit}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        collected = list(ElementTree.parse(junit).iter("testcase")) if junit.exists() else []
        for case in cases:
            if not case.get("tests"):
                continue
            matched = [
                row
                for row in collected
                if any(
                    row.get("classname", "") == target.split("::")[0][:-3].replace("/", ".")
                    and row.get("name", "").split("[")[0] == target.split("::")[1]
                    for target in case["tests"]
                )
            ]
            bad = [row.get("name") for row in matched if len(row)]
            incomplete = proc.returncode not in (0, 1) or len(matched) < len(case["tests"])
            results.append(
                {
                    "id": case["id"],
                    "stage": "fixed",
                    "status": "invalid" if incomplete else "fail" if bad else "pass",
                    "issues": bad or ([proc.stdout[-1200:]] if incomplete else []),
                }
            )
    if not selected or "IR" in selected:
        try:
            results.extend(
                {
                    "id": f"IR-{i:03d}",
                    "stage": "execution",
                    "status": "pass" if row.passed else "fail",
                    "question": row.question,
                    "issues": row.problems,
                }
                for i, row in enumerate(evaluate(default_context()), 1)
            )
        except FileNotFoundError as exc:
            results.append({"id": "IR", "stage": "execution", "status": "invalid", "issues": [str(exc)]})
    return results


def check_turn(spec, card, reply):
    issues = []
    payload = json.dumps(card, ensure_ascii=False)
    if spec.get("card") and spec["card"] != card.get("类型"):
        issues.append(f"卡片类型预期 {spec['card']}，实际 {card.get('类型')}")
    for key, value in (("contains", payload), ("text", reply)):
        for token in spec.get(key, []):
            if token not in value:
                issues.append(f"{'卡片' if key == 'contains' else '正文'}缺少 {token}")
    teams = card.get("推荐编队") or []
    if name := spec.get("named"):
        if any(not any(name in m.get("从者", "") for m in t.get("编队", [])) for t in teams):
            issues.append(f"有候选缺少必带 {name}")
        if not teams and (name not in card.get("结论", "") or "无法通关" in reply or "打不过" in reply):
            issues.append(f"零样本结论需点名 {name} 并说明收录范围")
    if name := spec.get("borrow"):
        if not teams:
            issues.append("固定数据下预期有符合借用条件的队伍")
        for team in teams:
            copies = [m for m in team.get("编队", []) if name in m.get("从者", "")]
            if len(copies) != 1 or copies[0].get("来源") != "助战":
                issues.append(f"{team.get('来源')} 的 {name} 应为一名好友助战，实测 {copies}")
            if not any("自备辅助" in line for line in team.get("匹配依据", [])):
                issues.append(f"{team.get('来源')} 缺少自备辅助证据")
    if required_np := spec.get("member_np"):
        name, level, source = required_np
        if not teams:
            issues.append("预期有符合指定宝具等级的共享队伍")
        for team in teams:
            matches = [
                m
                for m in team.get("编队", [])
                if name in m.get("从者", "")
                and (source == "全队" or (m.get("来源") or "自备") == source)
                and re.search(rf"宝具等级{level}(?![0-9])", m.get("练度", ""))
            ]
            if not matches:
                issues.append(f"{team.get('来源')} 缺少同槽满足条件的 {source}{level}宝{name}")
    if cap := spec.get("self_np_cap"):
        name, maximum = cap
        if not teams:
            issues.append(f"固定样本中应有满足自备 {name} 不超过 {maximum} 宝的队伍")
        for team in teams:
            own = [m for m in team.get("编队", []) if name in m.get("从者", "") and not m.get("来源")]
            if not any(re.search(rf"宝具等级[1-{maximum}](?![0-9])", m.get("练度", "")) for m in own):
                issues.append(f"{team.get('来源')} 缺少可核实的自备 {name} 宝具等级上限 {maximum}")
    for key, prefix in (("avoid", "满足回避偏好"), ("prefer", "满足优先使用")):
        if name := spec.get(key):
            if not teams or any(
                not any(prefix in line and "自备" in line and name in line for line in t.get("匹配依据", []))
                for t in teams
            ):
                issues.append(f"队伍未显示 {name} 的{prefix}依据")
    return issues


async def _turn(client, params):
    events = {}
    deltas = []
    started = time.monotonic()
    first = None
    async with client.stream("GET", "/api/chat/stream", params=params) as response:
        response.raise_for_status()
        event = ""
        async for line in response.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                events[event] = data
                if event in ("delta", "result") and first is None:
                    first = time.monotonic() - started
                if event == "delta":
                    deltas.append(data.get("text", ""))
    return events, "".join(deltas), first, time.monotonic() - started


async def _replay(client, cases, repeat, trace):
    results = []
    for case in cases:
        for attempt in range(1, repeat + 1):
            params = {"session_id": uuid.uuid4().hex}
            selection = None
            for index, spec in enumerate(case["turns"], 1):
                row = {"id": case["id"], "stage": "live", "turn": index, "attempt": attempt}
                if selection:
                    params["confirmation_id"] = selection
                else:
                    params.pop("confirmation_id", None)
                    params["message"] = spec["message"]
                try:
                    async with asyncio.timeout(110):
                        events, reply, first, duration = await _turn(client, params)
                    done = events.get("done", {})
                    card = events.get("result") or {}
                    row.update(
                        first=None if trace else first,
                        seconds=duration,
                        model=done.get("model"),
                        trace=done.get("traceId"),
                    )
                    if trace and row["trace"]:
                        row.update(trace(row["trace"]))
                    if (
                        not row["trace"]
                        or row["model"] == "error"
                        or "error" in events
                        or row.get("service_result") in ("generation_error", "stream_error", "client_disconnected")
                    ):
                        raise ValueError("服务未正常完成")
                    issues = check_turn(spec, card, reply)
                    if label := spec.get("choose"):
                        candidates = [
                            o["id"] for o in events.get("clarification", {}).get("options", []) if label in o["label"]
                        ]
                        selection = candidates[0] if len(candidates) == 1 else None
                        if not selection:
                            issues.append(f"应有一条可点选的 {label}，实测 {len(candidates)} 条")
                    else:
                        selection = None
                        if "clarification" in events or not (card or reply.strip()):
                            issues.append("预期完成回答，实际未返回答案或仍在澄清")
                    row.update(status="fail" if issues else "pass", issues=issues)
                except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
                    row.update(status="invalid", issues=[str(exc)])
                results.append(row)
                if row["status"] != "pass":
                    break
    return results


async def _local_replay(cases, args, temp):
    from server import bi_index, logger, pipeline
    from server.llm.provider import PROVIDERS
    from server.main import app
    from server.monitor.alerter import Alerter

    def trace(trace_id):
        events = logger.find_trace_events(trace_id)
        final = next((e["data"] for e in reversed(events) if e["phase"] == logger.Phase.FINAL), {})
        plans = [e["data"] for e in events if e["phase"] == logger.Phase.QUERY_IR_PLAN]
        calls = [e["data"] for e in events if e["phase"] == logger.Phase.LLM_ATTEMPT]
        return {
            "tokens": final.get("total_tokens"),
            "service_result": final.get("result"),
            "plans": plans,
            "calls": calls,
        }

    # Unique process-local storage and no answer reuse. Exercise the normal HTTP route.
    with (
        patch.dict(os.environ, {"LAPLACE_CHECKPOINT_DB": str(temp / "sessions.sqlite")}),
        patch.object(logger, "LOG_DIR", temp),
        patch.object(bi_index, "DB_PATH", temp / "bi.sqlite"),
        patch.object(pipeline, "request_key", return_value=None),
        patch.object(Alerter, "send_alert", new_callable=AsyncMock, return_value=False),
    ):
        rows = []
        first_event = None

        async def instrumented(scope, receive, send):
            nonlocal first_event
            start = time.monotonic()
            first_event = None

            async def measure(event):
                nonlocal first_event
                if first_event is None and event.get("body", b"").startswith((b"event: delta", b"event: result")):
                    first_event = time.monotonic() - start
                await send(event)

            await app(scope, receive, measure)

        def measured_trace(trace_id):
            return {**trace(trace_id), "first": first_event}

        for index, case in enumerate(cases, 1):
            transport = httpx.ASGITransport(app=instrumented, client=(f"192.0.2.{index}", 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://evaluation.test") as client:
                rows.extend(await _replay(client, [case], args.repeat, measured_trace))
    return rows, [
        {
            "name": p.name,
            "models": p.models,
            "sdk": p.sdk_type,
            "endpoint": hashlib.sha256(p.base_url.encode()).hexdigest(),
        }
        for p in PROVIDERS
    ]


def _baseline_issues(report, baseline):
    fields = ("fixtures", "inputs", "providers", "cases", "repeat")
    discrepancies = [f"基线与候选的 {key} 不同" for key in fields if report[key] != baseline.get(key)]
    if baseline.get("dirty"):
        discrepancies.append("基线来自有未提交修改的工作区")
    if baseline.get("issues"):
        discrepancies.append("基线报告存在运行问题")
    if baseline.get("profile") not in ("live", "release") or not baseline.get("results"):
        discrepancies.append("基线不是有效的本地真实回放报告")
    if any(row["status"] == "invalid" for row in baseline.get("results", [])):
        discrepancies.append("基线存在无效执行")
    return discrepancies


def _tracked_changes():
    return subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, text=True
    ).strip()


def _measurements(rows):
    summary = {}
    for key in ("first", "seconds", "tokens"):
        values = sorted(row[key] for row in rows if row["status"] == "pass" and row.get(key) is not None)
        if values:
            summary[key] = {
                "samples": len(values),
                "p50": round(statistics.median(values), 3),
                "p90": round(values[(9 * len(values) - 1) // 10], 3),
            }
    return summary


def run_cli(args):
    from dotenv import load_dotenv

    if (args.profile == "smoke") != bool(args.url and args.revision) or (
        args.profile != "smoke" and (args.url or args.revision)
    ):
        raise ValueError("smoke 需要 --url 和 --revision，其他档位使用本机服务")
    if args.profile == "release" and (not args.baseline or not args.report or args.case):
        raise ValueError("release 需要 --baseline 和 --report，且运行完整候选题集")
    all_cases = json.loads(args.fixtures.read_text(encoding="utf-8"))
    cases = [
        c for c in all_cases if (c["id"] in args.case if args.case else args.profile != "smoke" or "smoke" in c["tags"])
    ]
    unknown = set(args.case) - {c["id"] for c in cases} - ({"IR"} if args.profile == "fixed" else set())
    if unknown:
        raise ValueError("未知评测编号 " + "、".join(sorted(unknown)))
    start_status = _tracked_changes() if args.profile in ("live", "release") else ""
    revision = args.revision or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = {
        "revision": revision,
        "dirty": bool(start_status),
        "profile": args.profile,
        "fixtures": _digest(args.fixtures),
        "inputs": {},
        "providers": [],
        "cases": [c["id"] for c in cases],
        "repeat": args.repeat,
        "results": [],
        "issues": [],
    }
    with TemporaryDirectory(prefix="laplace-quality-") as directory:
        temp = Path(directory)
        if args.profile == "fixed":
            report["results"] = _fixed(cases, args.case, temp)
        elif args.profile == "smoke":

            async def smoke():
                async with httpx.AsyncClient(base_url=args.url, timeout=100) as client:
                    return await _replay(client, cases, args.repeat, None)

            report["results"] = asyncio.run(smoke())
        else:
            load_dotenv(ROOT / ".env", override=False)
            before = _snapshot()
            report["inputs"] = before
            report["results"], report["providers"] = asyncio.run(_local_replay(cases, args, temp))
            if _snapshot() != before:
                report["issues"].append("运行期间数据或配置变更，结果无效")
    if args.profile in ("live", "release") and _tracked_changes() != start_status:
        report["issues"].append("回放期间已跟踪文件状态变化，结果无效")
    if args.profile == "release" and start_status:
        report["issues"].append("发布评测要求已提交且无跟踪文件改动")
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        report["issues"].extend(_baseline_issues(report, baseline))
        passed = {
            (r["id"], r.get("turn"), r.get("attempt")) for r in baseline.get("results", []) if r["status"] == "pass"
        }
        for row in report["results"]:
            row["regression"] = row["status"] != "pass" and (row["id"], row.get("turn"), row.get("attempt")) in passed
    if args.profile in ("live", "release") and report["providers"]:
        for row in report["results"]:
            if row.get("service_result") is None:
                row.update(status="invalid", issues=[*row["issues"], "缺少最终追踪事件"])
    if not report["results"]:
        report["issues"].append("所选编号在当前档位没有可运行用例")
    report["passed"] = (
        bool(report["results"]) and not report["issues"] and all(row["status"] == "pass" for row in report["results"])
    )
    statuses = ("pass", "fail", "invalid")
    report["summary"] = {status: sum(row["status"] == status for row in report["results"]) for status in statuses}
    report["measurements"] = _measurements(report["results"])
    lines = [
        f"# Laplace 评测 {revision[:12]} · {args.profile}",
        "",
        " / ".join(f"{status} {report['summary'][status]}" for status in statuses),
        "",
    ]
    for metric, values in report["measurements"].items():
        lines.append(f"- {metric} · P50 {values['p50']} · P90 {values['p90']} · 样本 {values['samples']}")
    for row in report["results"]:
        turn = f" 第{row['turn']}轮" if "turn" in row else ""
        trace = f" · trace {row['trace']}" if row.get("trace") else ""
        regression = " · 相对基线退化" if row.get("regression") else ""
        lines.append(f"- {row['id']}{turn} [{row['status']}]{regression}{trace} " + "；".join(row["issues"]))
    lines.extend(f"- {issue}" for issue in report["issues"])
    if not report["passed"]:
        lines += [
            "",
            f"单题复跑：`python -m server.gamedata eval --profile {'live' if args.profile == 'release' else args.profile} --case <编号>`",
        ]
    text = "\n".join(lines) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        args.report.with_suffix(".md").write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if report["passed"] else 1
