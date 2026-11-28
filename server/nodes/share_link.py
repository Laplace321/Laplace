"""Chaldea 分享链接讲解节点（ADR-036 方案 B / R5.7）。

玩家消息中含 ``…/laplace/share?data=…`` 时，本地解码队伍数据，经事实库转为全中文讲解数据，交给 generate 节点
讲给玩家听（编队、礼装、练度、逐回合操作、需要暴击与否、国服是否已实装）。不请求 Chaldea 服务器。
"""

from __future__ import annotations

from server.gamedata.runtime import get_query_context
from server.gamedata.share_link import (
    ShareLinkError,
    decode_share_link,
    explain_share,
    find_share_links,
    parse_share_team,
)
from server.graph.decorators import with_trace
from server.graph.state import PipelineState
from server.logger import Phase, log_trace_event
from server.prompts import get_share_generation_prompt
from server.skills.executor import ExecutionResult


class ShareResponse:
    """generate 节点使用分享队伍专用生成 Prompt（与 ResponseSkill.build_prompt 同签名）。"""

    name = "respond_share_team"

    def build_prompt(self, user_message: str, context_json: str) -> str:
        return get_share_generation_prompt(user_message, context_json)


@with_trace(Phase.NODE_SHARE_LINK)
async def share_link_node(state: PipelineState) -> PipelineState:
    if state.extras.get("streaming"):
        state.pending_events.append(
            {"type": "thinking", "data": {"phase": "routing", "message": "正在读取分享的队伍..."}}
        )
    ctx = get_query_context()
    links = find_share_links(state.user_message)
    if ctx is None or not links:
        state.extras["bail_out"] = "routing_failed"
        state.extras["routing_error"] = "share_link_unavailable"
        return state
    region = "CN" if "CN" in ctx.stores else next(iter(ctx.stores))
    store = ctx.stores[region]
    others = {r: s for r, s in ctx.stores.items() if r != region}
    try:
        team = parse_share_team(decode_share_link(links[0]))
        body = {"状态": "结果", **explain_share(team, store, ctx.namings[region], others)}
        body["复核"] = "可在 Chaldea 的 Laplace 中打开原链接逐步回放"
    except ShareLinkError as exc:
        body = {"状态": "无法解析", "原因": str(exc)}
    await log_trace_event(state.trace_id, Phase.SHARE_LINK_PARSED, {"status": body["状态"], "links": len(links)})
    state.metric_labels["skill_names"] = "share_link"
    state.extras["query_ir"] = {"分享链接": True}  # 让 generate 使用完整中文上下文、不附加旧链路字段
    state.skill_calls = []
    state.response_skill_name = ShareResponse.name
    state.extras["executor_result"] = ExecutionResult(
        servants=[], total_found=0, response_skill=ShareResponse(), custom_context=body
    )
    return state
