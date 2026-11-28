"""Query IR 离线评测（ADR-037）：标准 IR → 执行结果断言。

评测集 tests/fixtures/query_ir_eval.json 每条包含：问题、标准 IR、期望。
期望字段：状态、包含 / 不包含（在序列化结果中检索的文字）、总数至少 / 总数至多。
所有结果另做一次内部术语泄露检查（AGENTS.md §9）。

这一层只评「IR → 结果」；「问题 → IR」的大模型准确率在 L6 接入后用同一评测集统计。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from server.gamedata.ir_exec import QueryContext, run

EVAL_FILE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "query_ir_eval.json"

# 内部枚举、参数键与英文技术词：任何一个出现在结果里都是泄露
LEAK_PATTERN = re.compile(
    r"\b(pt[A-Z]\w*|party\w*|enemy\w*|self|other_ally|all_allies|servant|equip|active|passive|append"
    r"|up[A-Z]\w*|down[A-Z]\w*|gain[A-Z]\w*|add[A-Z]\w*|eventQuest|loginCampaign|attackEnemy\w*|svt\w*)\b"
)


@dataclass
class CaseResult:
    question: str
    passed: bool
    problems: list[str] = field(default_factory=list)
    status: str = ""


def check_case(case: dict, ctx: QueryContext) -> CaseResult:
    outcome = run(case["IR"], ctx).to_dict()
    text = json.dumps(outcome, ensure_ascii=False)
    expect = case.get("期望", {})
    problems = []
    if "状态" in expect and outcome["状态"] != expect["状态"]:
        problems.append(f"状态应为「{expect['状态']}」，实际「{outcome['状态']}」：{text[:200]}")
    for word in expect.get("包含", []):
        if word not in text:
            problems.append(f"缺少「{word}」")
    for word in expect.get("不包含", []):
        if word in text:
            problems.append(f"不应出现「{word}」")
    total = outcome.get("总数")
    if "总数至少" in expect and (total is None or total < expect["总数至少"]):
        problems.append(f"总数应至少 {expect['总数至少']}，实际 {total}")
    if "总数至多" in expect and (total is None or total > expect["总数至多"]):
        problems.append(f"总数应至多 {expect['总数至多']}，实际 {total}")
    leaks = sorted(set(LEAK_PATTERN.findall(text)))
    if leaks:
        problems.append("内部术语泄露：" + "、".join(leaks))
    return CaseResult(case["问题"], not problems, problems, outcome["状态"])


def evaluate(ctx: QueryContext, cases: list[dict] | None = None) -> list[CaseResult]:
    cases = cases if cases is not None else json.loads(EVAL_FILE.read_text(encoding="utf-8"))
    return [check_case(c, ctx) for c in cases]


def default_context() -> QueryContext:
    """本地事实库（国服 + 日服）与默认效果目录；缺库时抛 FileNotFoundError。"""
    from server.gamedata.builder import default_db_path
    from server.gamedata.catalog import EffectCatalog
    from server.gamedata.snapshot import BUFF_ACTION_FILE, RAW_DIR
    from server.gamedata.store import FactStore

    stores = {}
    for region in ("CN", "JP"):
        path = default_db_path(region)
        if path.exists():
            stores[region] = FactStore(path)
    actions_path = RAW_DIR / "JP" / BUFF_ACTION_FILE
    if not stores or not actions_path.exists():
        raise FileNotFoundError("未构建本地事实库")
    catalog = EffectCatalog.load_default(json.loads(actions_path.read_text(encoding="utf-8")))
    return QueryContext(stores, catalog)
