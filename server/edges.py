"""Pipeline 图的条件边路由函数（ADR-028；v1.0 起只有查询中间语言一条数据链路）。

每个 ``after_*`` 函数签名为 ``(state: PipelineState) -> str``，返回下一节点名或 ``END``。
路由只基于 state 字段做纯函数计算（不做 IO / LLM / DB），便于单元测试。

降级分发：澄清 → clarify；其他（事实库不可用、模型服务全部失败等）→ template_fallback「数据暂不可用」。
"""

from __future__ import annotations

from server.gamedata.share_link import find_share_links
from server.graph.engine import END
from server.graph.state import PipelineState

_CLARIFY_REASONS = frozenset({"clarification", "execution_clarification"})


def _dispatch_bail_out(state: PipelineState, reason: str) -> str:
    """按降级原因分发：澄清 → clarify；其余 → 模板回复（数据暂不可用）。"""
    if reason in _CLARIFY_REASONS:
        return "clarify"
    state.extras["routing_result"] = {"fallback": {"code": "unavailable", "message": ""}, "skill_calls": []}
    return "template_fallback"


def after_classify(state: PipelineState) -> str:
    """分类后：分享链接 → share_link；问候 / 超范围 → template_fallback；攻略 → guide；其余数据问题 → query_ir。"""
    if find_share_links(state.user_message):
        # ADR-036 方案 B：玩家贴了 Chaldea 分享链接 → 本地解析讲解（与分类结果无关）
        return "share_link"
    pipeline = state.classified_pipeline
    if pipeline == "FALLBACK":
        code = state.extras.get("fallback_code") or "greeting"
        state.extras["routing_result"] = {"fallback": {"code": code, "message": ""}, "skill_calls": []}
        return "template_fallback"
    if pipeline == "C":
        return "guide"
    # 链路 A / B（数据查询、计算、活动 / 卡池 / 道具）统一走查询中间语言（ADR-037）；
    # 置信度低时也交给规划器——它听不懂会请玩家换个说法，而不是猜
    return "query_ir"


def after_query_ir(state: PipelineState) -> str:
    """查询中间语言节点后：澄清 / 降级 → 对应节点；否则 → generate。"""
    reason = state.extras.get("bail_out")
    if reason:
        return _dispatch_bail_out(state, reason)
    return "generate"


def after_share_link(state: PipelineState) -> str:
    """分享链接节点后：降级 → 对应节点；否则 → generate。"""
    reason = state.extras.get("bail_out")
    if reason:
        return _dispatch_bail_out(state, reason)
    return "generate"


def after_guide(state: PipelineState) -> str:
    """攻略检索后：攻略库没有相关内容 → 交给查询中间语言；否则结束。"""
    if state.extras.get("guide_miss"):
        return "query_ir"
    return END
