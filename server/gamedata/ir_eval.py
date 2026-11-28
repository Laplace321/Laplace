"""Query IR 离线评测（ADR-037）：标准 IR → 执行结果断言。

评测集 tests/fixtures/query_ir_eval.json 每条包含：问题、标准 IR、期望。
期望字段：状态（一个或多个可接受状态）、包含 / 不包含（在序列化结果中检索的文字）、总数至少 / 总数至多。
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
    seconds: float = 0.0  # 以下仅「问题 → IR」评测填写
    tokens: int = 0
    model: str = ""
    repairs: int = 0


def check_case(case: dict, ctx: QueryContext) -> CaseResult:
    return check_outcome(case, run(case["IR"], ctx).to_dict())


def check_outcome(case: dict, outcome: dict) -> CaseResult:
    text = json.dumps(outcome, ensure_ascii=False)
    expect = case.get("期望", {})
    problems = []
    allowed = expect.get("状态")
    allowed = [allowed] if isinstance(allowed, str) else allowed  # 可给出多个可接受状态（如先澄清再给结果）
    if allowed and outcome["状态"] not in allowed:
        problems.append(f"状态应为「{'或'.join(allowed)}」，实际「{outcome['状态']}」：{text[:200]}")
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


def llm_cases(cases: list[dict] | None = None) -> list[dict]:
    """「问题 → IR」评测用例：排除专为非法 IR 设计的「无法执行」用例与「（澄清后）」回传用例。"""
    cases = cases if cases is not None else json.loads(EVAL_FILE.read_text(encoding="utf-8"))
    return [c for c in cases if c["期望"].get("状态") != "无法执行" and not c["问题"].startswith("（澄清后）")]


async def evaluate_with_llm(
    ctx: QueryContext, cases: list[dict] | None = None, model: str | None = None
) -> list[tuple[CaseResult, dict | None]]:
    """真实大模型把问题写成 IR（与线上同一规划逻辑，含修正重试），再按同一期望断言结果。

    每条结果的 CaseResult 附带耗时、修正次数与 token 数，用于模型选型对比。
    """
    import time

    from server.graph.state import PipelineState
    from server.nodes.query_ir import _plan

    results = []
    for case in llm_cases(cases):
        state = PipelineState(user_message=case["问题"], trace_id="eval-ir")
        started = time.monotonic()
        ir, outcome, problems = await _plan(state, ctx, model=model)
        elapsed = time.monotonic() - started
        if outcome is None:
            result = CaseResult(case["问题"], False, problems, "大模型失败")
        else:
            result = check_outcome(case, outcome.to_dict())
        result.seconds, result.tokens, result.model = elapsed, state.trace_total_tokens, state.model_used
        result.repairs = max(int(state.extras.get("ir_attempts", 1)) - 1, 0)
        results.append((result, ir))
    return results


def default_context() -> QueryContext:
    """本地事实库（国服 + 日服）与默认效果目录；缺库时抛 FileNotFoundError。"""
    from server.gamedata.runtime import build_context

    return build_context()
