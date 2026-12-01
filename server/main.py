"""
Laplace — FastAPI Server

对话式 FGO 数据查询 API。
支持传统 JSON 端点和 SSE 流式端点。
"""

import os
import uuid
from pathlib import Path

from dotenv import load_dotenv

# ── 加载 .env（本地开发用，Docker 由 entrypoint 处理）──
# 必须在 server.* import 之前调用，因为子模块加载时可能读取环境变量
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ── Admin 模块 ──
from server.admin.auth import require_admin
from server.admin.auth import router as auth_router
from server.admin.routes import router as admin_routes_router

# ── 业务模块 ──
from server.logger import bind_trace_id, find_trace, read_trace_summaries, read_traces
from server.pipeline import ChatResponse, handle_skill_mode, resume_skill_mode, stream_chat_events
from server.rate_limiter import RateLimitMiddleware
from server.shares import ShareRateLimitMiddleware
from server.shares import router as shares_router

app = FastAPI(
    title="Laplace API",
    description="AI Native FGO 数据助手",
    version="1.0.0",
)

# ── Admin 路由挂载 ──
app.include_router(auth_router, prefix="/api/admin")
app.include_router(admin_routes_router, prefix="/api/admin")
app.include_router(shares_router)

# CORS — 从环境变量读取白名单（默认仅本地开发）
_default_origins = "http://localhost:8000,http://127.0.0.1:8000"
cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", _default_origins).split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate Limit — 保护 LLM quota（双层：Per-IP + Global）
_rate_limit = int(os.getenv("RATE_LIMIT_PER_MINUTE", "10"))
_rate_limit_global = int(os.getenv("RATE_LIMIT_GLOBAL_PER_MINUTE", "100"))
app.add_middleware(
    RateLimitMiddleware,
    max_requests=_rate_limit,
    global_max_requests=_rate_limit_global,
    paths=["/api/chat", "/api/chat/stream"],
)
# Anonymous shares have a separate budget from LLM queries.
app.add_middleware(
    ShareRateLimitMiddleware,
    max_requests=int(os.getenv("SHARE_RATE_LIMIT_PER_MINUTE", "30")),
    global_max_requests=int(os.getenv("SHARE_RATE_LIMIT_GLOBAL_PER_MINUTE", "300")),
    paths=["/api/shares"],
)


class ChatRequest(BaseModel):
    """对话请求。mode / preset_name / params / response_skill 为旧链路字段，保留以兼容旧客户端，已不再使用。"""

    message: str
    mode: str = "skill"
    preset_name: str | None = None
    params: dict | list | None = None
    response_skill: str | None = None
    confirmation_context: str | None = None
    confirmation_id: str | None = None
    # Task 4 Batch B：多轮对话会话 ID（前端 UUID）。空字符串=单轮模式。
    session_id: str = ""


class ResumeRequest(BaseModel):
    """从 pending checkpoint 恢复执行的请求（Task 4 Batch B）。

    系统在 clarify_node 主动中断时会把 PipelineState 保存到 SessionStore，
    前端拿到带 ``query.pending=True`` 的响应后让用户补充答复，再调 ``/api/chat/resume``。
    """

    session_id: str
    message: str
    confirmation_id: str | None = None


@app.get("/api/traces")
async def list_traces(request: Request, limit: int = 20, _=Depends(require_admin)):
    """返回最近 N 条 trace（需要 Admin 登录）。"""
    traces = read_traces(limit=limit)
    return traces


@app.get("/api/traces/{trace_id}")
async def get_trace(request: Request, trace_id: str, _=Depends(require_admin)):
    """按 trace_id 查询单条 trace 详情（需要 Admin 登录）。"""
    trace = find_trace(trace_id)
    if trace is None:
        return JSONResponse(status_code=404, content={"error": f"trace {trace_id} 未找到"})
    return trace


# ── Admin: 日志查看 API ──


@app.get("/api/admin/logs")
async def admin_list_logs(
    limit: int = 50,
    offset: int = 0,
    keyword: str | None = None,
    rating: str | None = None,
    _=Depends(require_admin),
):
    """日志列表（分页 + 关键词搜索 + 评分筛选，需要 Admin 登录）。"""
    return read_trace_summaries(limit=limit, offset=offset, keyword=keyword, rating=rating)


@app.get("/api/admin/logs/stats")
async def admin_logs_stats(days: int = 7, _=Depends(require_admin)):
    """日志统计汇总（PV/UV/路径分布/日期趋势/评分分布 + v0.5.1 BI 维度）。

    在原 ``compute_log_stats`` 输出基础上叠加 ``dimensions`` 字段，
    展示 pipeline / turn_type / skill_name / error_reason 切分。
    """
    from server.bi_index import query_dimension_stats
    from server.logger import compute_log_stats

    base = compute_log_stats(days=days)
    try:
        base["dimensions"] = query_dimension_stats(days=days)
    except Exception:
        # 任何异常不阻塞老 schema 字段返回
        base["dimensions"] = {
            "by_pipeline": [],
            "by_turn_type": [],
            "by_skill": [],
            "by_error_reason": [],
        }
    return base


@app.get("/api/admin/logs/{trace_id}")
async def admin_get_log(trace_id: str, _=Depends(require_admin)):
    """单条 trace 的完整多阶段详情（需要 Admin 登录）。"""
    trace = find_trace(trace_id)
    if trace is None:
        return JSONResponse(status_code=404, content={"error": f"trace {trace_id} 未找到"})
    return trace


# ── 评分 API（无需鉴权，用户侧操作）──


class RateRequest(BaseModel):
    """用户评分请求。"""

    trace_id: str
    rating: str  # "bad" | "ok" | "good"


@app.post("/api/rate")
async def rate_response(body: RateRequest):
    """记录用户对 AI 回复的评分（糟糕/一般/优秀）。"""
    if body.rating not in ("bad", "ok", "good"):
        return JSONResponse(status_code=400, content={"error": "rating 必须为 bad/ok/good"})
    import asyncio

    from server.bi_index import upsert_turn
    from server.logger import log_trace_event

    await log_trace_event(body.trace_id, "rating", {"rating": body.rating})
    # ADR-032：评分写入 JSONL 后同步刷新 BI 索引（rating 列），确保统计面板可见。
    # upsert_turn 是同步 SQLite 写，使用 to_thread 避免阻塞事件循环。
    try:
        await asyncio.to_thread(upsert_turn, body.trace_id)
    except Exception:  # noqa: BLE001
        # upsert_turn 内部已 try/except，此处仅 belt-and-suspenders
        pass
    return {"ok": True}


class TrackEvent(BaseModel):
    """前端埋点事件。"""

    event: str
    properties: dict = {}
    timestamp: str | None = None
    session_id: str | None = None


@app.post("/api/track")
async def track_event(body: TrackEvent):
    """接收前端埋点事件，写入日志系统。"""
    from server.logger import log_trace_event

    trace_id = body.properties.get("trace_id", "unknown")
    await log_trace_event(
        trace_id,
        f"frontend_{body.event}",
        {
            "event": body.event,
            "properties": body.properties,
            "session_id": body.session_id,
        },
    )
    return {"ok": True}


@app.on_event("startup")
async def startup():
    """启动时检查事实库、启动监控探活。"""
    from server.gamedata.runtime import get_query_context

    if get_query_context() is None:
        print(
            "⚠️  事实库不存在（server/data/gamedata_*.sqlite），数据问题将回复「暂不可用」；请运行 python -m server.gamedata sync"
        )

    # 启动后台模型探活任务
    from server.monitor.health_checker import start_probe_loop

    start_probe_loop()


@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest, raw_request: Request):
    """处理用户对话请求（Skill-Based Architecture）。"""
    user_message = request.message
    trace_id = uuid.uuid4().hex[:8]
    bind_trace_id(trace_id)
    client_ip = raw_request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (
        raw_request.client.host if raw_request.client else "unknown"
    )

    return await handle_skill_mode(
        user_message=user_message,
        trace_id=trace_id,
        client_ip=client_ip,
        confirmation_context=request.confirmation_context,
        session_id=request.session_id or "",
        confirmation_id=request.confirmation_id,
    )


@app.post("/api/chat/resume", response_model=ChatResponse)
async def chat_resume(request: ResumeRequest, raw_request: Request):
    """从 pending checkpoint 恢复执行（Task 4 Batch B）。

    场景：``/api/chat`` 返回 ``query.pending=True`` 的 clarification 响应后，
    用户在前端补充答复（如选择某个选项），调本端口续做。
    与 ``confirmation_context`` 机制等价但保留多轮 ``session_id`` 链路。
    """
    if not request.session_id:
        return ChatResponse(
            reply="缺少 session_id，无法恢复对话。",
            servants=[],
            count=0,
            query={"error": "missing_session_id"},
            model="error",
            traceId=None,
        )
    trace_id = uuid.uuid4().hex[:8]
    bind_trace_id(trace_id)
    client_ip = raw_request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (
        raw_request.client.host if raw_request.client else "unknown"
    )
    return await resume_skill_mode(
        session_id=request.session_id,
        supplement_message=request.message or "",
        trace_id=trace_id,
        client_ip=client_ip,
        confirmation_id=request.confirmation_id,
    )


@app.get("/api/chat/stream")
async def chat_stream(
    request: Request,
    message: str,
    preset_name: str | None = None,
    confirmation_context: str | None = None,
    confirmation_id: str | None = None,
    session_id: str = "",
):
    """SSE 流式对话端点 — 分阶段推送思考过程和结果（分类 → 查询中间语言 / 攻略检索 → 生成）。

    confirmation_context：玩家点选澄清选项后携带的原问题上下文。
    confirmation_id：当前澄清选项；preset_name 为兼容参数。
    session_id：前端会话 ID，用于多轮追问。
    """
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip() or request.client.host
        if request.client
        else "unknown"
    )

    async def event_generator():
        async for event in stream_chat_events(
            message,
            client_ip=client_ip,
            confirmation_context=confirmation_context,
            confirmation_id=confirmation_id,
            session_id=session_id,
        ):
            yield event

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── 玩家数据导入（ADR-038 修订：低优先级支线，默认关闭 LAPLACE_USERDATA_IMPORT；会话级）──────────────────

MAX_USERDATA_BYTES = 30_000_000


@app.get("/api/userdata/chaldea/status")
async def chaldea_import_status(session_id: str = ""):
    """前端据此决定是否显示「导入 Chaldea 数据」按钮，以及本会话是否已导入。"""
    from server.gamedata.runtime import userdata_import_enabled
    from server.userdata import session_box

    enabled = userdata_import_enabled()
    return {"enabled": enabled, "imported": enabled and session_box.get(session_id) is not None}


@app.post("/api/userdata/chaldea")
async def import_chaldea_backup(request: Request, session_id: str = ""):
    """导入 Chaldea 用户数据备份：只提取持有的从者 / 礼装与羁绊等级，仅本会话内存中有效，不落盘、不写日志。"""
    import asyncio

    from server.gamedata.runtime import get_query_context, userdata_import_enabled
    from server.userdata import session_box
    from server.userdata.chaldea_backup import BackupError, parse_chaldea_backup

    if not userdata_import_enabled():
        return JSONResponse({"ok": False, "message": "此功能尚未开放"}, status_code=404)
    if not session_id:
        return JSONResponse({"ok": False, "message": "缺少会话信息，请刷新页面后重试"}, status_code=400)
    length = int(request.headers.get("content-length") or 0)
    if length > MAX_USERDATA_BYTES:
        return JSONResponse({"ok": False, "message": "文件过大"}, status_code=413)
    body = await request.body()
    if len(body) > MAX_USERDATA_BYTES:
        return JSONResponse({"ok": False, "message": "文件过大"}, status_code=413)
    ctx = get_query_context()
    if ctx is None:
        return JSONResponse({"ok": False, "message": "资料库暂不可用，请稍后再试"}, status_code=503)
    store = ctx.stores.get("JP") or next(iter(ctx.stores.values()))  # 日服图鉴最全，图鉴编号各区服一致
    try:
        box, summary = await asyncio.to_thread(parse_chaldea_backup, body, store)
    except BackupError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    session_box.put(session_id, box)
    message = f"已导入：持有从者 {summary.servants} 名、礼装 {summary.ces} 种（仅本次对话有效，不会保存）"
    if summary.unmatched:
        message += f"；另有 {summary.unmatched} 项本地资料中暂未收录"
    return {"ok": True, "message": message}


@app.delete("/api/userdata/chaldea")
async def clear_chaldea_backup(session_id: str = ""):
    from server.userdata import session_box

    return {"ok": session_box.clear(session_id)}


@app.get("/api/health")
async def health():
    """健康检查（含模型可用性状态）。"""
    from server.monitor.metrics import get_collector

    model_status = get_collector().get_model_status()
    all_ok = all(model_status.values()) if model_status else True
    return {
        "status": "ok" if all_ok else "degraded",
        "service": "laplace",
        "models": model_status,
    }


@app.get("/metrics")
async def prometheus_metrics():
    """Prometheus text exposition format 端点。"""
    from fastapi.responses import Response

    from server.monitor.metrics import get_collector

    body = get_collector().to_prometheus_text()
    return Response(content=body, media_type="text/plain; charset=utf-8")


@app.get("/api/admin/monitor")
async def admin_monitor(minutes: int = 5, _=Depends(require_admin)):
    """运维监控仪表盘 API — 返回指定时间窗口的汇总指标 + 告警历史。"""
    from server.monitor.metrics import get_collector

    collector = get_collector()
    summary = collector.get_summary(minutes=minutes)
    summary["alert_history"] = collector.get_alert_history()
    return summary


# 挂载 Admin 后台静态文件（必须在 "/" 之前注册，否则会被 catch-all 拦截）
_admin_dir = Path(__file__).parent.parent / "admin"
if _admin_dir.exists():
    app.mount("/admin", StaticFiles(directory=str(_admin_dir), html=True), name="admin-static")

# 挂载前端静态文件目录
app.mount("/", StaticFiles(directory="demo", html=True), name="static")
