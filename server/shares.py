"""Anonymous, immutable display snapshots; never reads chat or trace data."""

import hashlib
import json
import math
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from html import escape
from pathlib import Path
from typing import Literal, Self

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from server.rate_limiter import RateLimitMiddleware
from server.share_cover import render_cover
from server.share_preview import preview_metadata

SHARES_DB = Path(__file__).parent / "data" / "shares.sqlite"
SHARE_PAGE = Path(__file__).resolve().parent.parent / "demo" / "share.html"
# Canonical address is controlled by the deployment, never by a request Host header.
SHARE_PUBLIC_ORIGIN = "https://laplace-fgo.wuji321.com"
MAX_REQUEST_BYTES = 256 * 1024
MAX_DATABASE_BYTES = 64 * 1024 * 1024
MAX_MESSAGES = 100
MAX_TEXT_LENGTH = 32_000
MAX_SAFE_INTEGER = 2**53 - 1
SHARE_ID = re.compile(r"[A-Za-z0-9_-]{22}")  # 128 random bits
REVOKE_KEY = re.compile(r"[A-Za-z0-9_-]{43}")  # 256 random bits
PRIVATE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "X-Content-Type-Options": "nosniff",
}

router = APIRouter()

# Display is data only. Copy the fields actually used by demo/share-render.js;
# never persist arbitrary metadata, HTML, image URLs or action destinations.
_ATLAS_FACE = re.compile(r"https://static\.atlasacademy\.io/(CN|JP)/Faces/f_[0-9]{1,20}\.png")
_FACE = "atlas_face"
_TEXT = "text"
_TEXTS = [_TEXT]
_EFFECT = dict.fromkeys(("效果", "数值", "对象", "条件", "成长", "持续", "次数", "限定", "触发"), _TEXT)
_SKILL = {**dict.fromkeys(("名称", "槽位", "卡色", "范围", "冷却"), _TEXT), "效果": [_EFFECT]}
_SERVANT = {
    **dict.fromkeys(("名称", "职阶", "稀有度", "数值", "数据说明"), _TEXT),
    "基础": {"职阶": _TEXT, "稀有度": _TEXT},
    "头像": _FACE,
    "命中的宝具": _TEXTS,
    "依据": _TEXTS,
    **dict.fromkeys(("技能", "职阶技能", "附加技能"), [_SKILL]),
    "宝具": (_TEXT, [_SKILL]),
}
_TEAM = {
    **dict.fromkeys(("来源", "队伍来源区服", "魔术礼装"), _TEXT),
    **dict.fromkeys(("匹配依据", "国服尚未实装", "说明"), _TEXTS),
    "编队": [
        {
            **dict.fromkeys(("位置", "从者", "来源", "练度", "礼装", "附加技能"), _TEXT),
            "冠位礼装": _TEXTS,
        }
    ],
    "回合": [{"回合": _TEXT, "操作": _TEXTS}],
    "首回合出卡前NP": [dict.fromkeys(("从者", "NP", "本回合宝具"), _TEXT)],
    "单场羁绊": {"合计": int, "成员": [{"从者": _TEXT, "单场羁绊": _TEXT}], "说明": _TEXT},
}
_SERVANT_DISPLAY = {"类型": _TEXT, "条件": _TEXT, "总数": int, "项目": [_SERVANT]}
_DISPLAY = {
    **dict.fromkeys(("从者", "从者列表", "从者对比"), _SERVANT_DISPLAY),
    **dict.fromkeys(
        ("礼装", "礼装列表", "礼装对比"),
        {
            "类型": _TEXT,
            "条件": _TEXT,
            "总数": int,
            "项目": [
                {
                    **dict.fromkeys(("名称", "稀有度", "数值"), _TEXT),
                    "基础": dict.fromkeys(("稀有度", "满级ATK", "满级HP"), _TEXT),
                    "依据": _TEXTS,
                    "头像": _FACE,
                    "礼装效果": [{"名称": _TEXT, "版本": _TEXT, "效果": [_EFFECT]}],
                }
            ],
        },
    ),
    "共享队伍": {
        "类型": _TEXT,
        "关卡": {"名称": _TEXT, "敌人数据": _TEXT},
        "数据说明": _TEXT,
        "结论": _TEXT,
        "推荐编队": [_TEAM],
        "说明": _TEXTS,
    },
}


def _public_display(value, shape):
    if isinstance(shape, dict) and isinstance(value, dict):
        return {
            key: _public_display(value[key], spec)
            for key, spec in shape.items()
            if key in value and (spec != _FACE or (isinstance(value[key], str) and _ATLAS_FACE.fullmatch(value[key])))
        }
    if shape == _FACE:
        return value
    if isinstance(shape, list) and isinstance(value, list):
        return [_public_display(item, shape[0]) for item in value]
    if isinstance(shape, tuple):
        return _public_display(value, shape[1] if isinstance(value, list) else shape[0])
    if type(value) is int and abs(value) <= MAX_SAFE_INTEGER and (shape == _TEXT or shape is int):
        return value
    if shape == _TEXT and (isinstance(value, str) or type(value) is float and math.isfinite(value)):
        return value
    raise ValueError("invalid display field")


class ShareMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    role: Literal["user", "assistant"]
    text: str = Field(max_length=MAX_TEXT_LENGTH)
    display: dict | None = None

    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if self.display is not None:
            kind = self.display.get("类型")
            if self.role != "assistant" or not isinstance(kind, str) or kind not in _DISPLAY:
                raise ValueError("invalid display type")
            self.display = _public_display(self.display, _DISPLAY[kind])
        if not self.text.strip() and self.display is None:
            raise ValueError("empty message")
        return self


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    messages: list[ShareMessage] = Field(min_length=1, max_length=MAX_MESSAGES)


class ShareRateLimitMiddleware(RateLimitMiddleware):
    def _should_limit(self, path: str) -> bool:
        return super()._should_limit(path) or path.startswith("/share/")

    def _get_client_ip(self, request: Request) -> str:
        # Trust ASGI's client address, not raw forwarded headers. Configure
        # trusted proxies in the ASGI server if deployed behind a reverse proxy.
        return request.client.host if request.client else "unknown"

    def _make_429(self, reason, client_ip, path, count, limit):
        return super()._make_429(reason, client_ip, "/api/shares", count, limit)

    async def dispatch(self, request: Request, call_next):
        response = await super().dispatch(request, call_next)
        if self._should_limit(request.url.path) or request.url.path.startswith("/share/"):
            response.headers.update(PRIVATE_HEADERS)
        return response


@contextmanager
def _database(*, write: bool = False):
    # Rollback journal works with bind mounts, and avoids a persistent WAL.
    with closing(sqlite3.connect(SHARES_DB, timeout=2)) as conn, conn:
        if write:
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count = {MAX_DATABASE_BYTES // page_size}")
            conn.execute("PRAGMA secure_delete = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shares (
                id TEXT PRIMARY KEY,
                revoke_hash BLOB NOT NULL,
                snapshot TEXT NOT NULL
            ) WITHOUT ROWID
        """)
        yield conn


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("ascii")).digest()


def _save(snapshot: str) -> dict[str, str]:
    key = secrets.token_urlsafe(32)
    with _database(write=True) as conn:
        while True:
            share_id = secrets.token_urlsafe(16)
            if conn.execute(
                "INSERT INTO shares VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING", (share_id, _digest(key), snapshot)
            ).rowcount:
                return {"id": share_id, "revoke_key": key}


def _load(share_id: str) -> str | None:
    if not SHARES_DB.exists():
        return None
    with _database() as conn:
        row = conn.execute("SELECT snapshot FROM shares WHERE id = ?", (share_id,)).fetchone()
        return row[0] if row else None


def _revoke(share_id: str, key: str) -> None:
    if not SHARES_DB.exists():
        raise _not_found()
    with _database(write=True) as conn:
        row = conn.execute("SELECT revoke_hash FROM shares WHERE id = ?", (share_id,)).fetchone()
        if row is None:
            raise _not_found()
        if not secrets.compare_digest(row[0], _digest(key)):
            raise HTTPException(403, "撤销密钥不正确")
        if conn.execute("DELETE FROM shares WHERE id = ? AND revoke_hash = ?", (share_id, row[0])).rowcount != 1:
            raise _not_found()


def _database_error(exc: sqlite3.Error) -> HTTPException:
    if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
        return HTTPException(507, "分享空间已满，暂时无法创建链接")
    return HTTPException(503, "分享暂不可用，请稍后再试")


def _not_found() -> HTTPException:
    return HTTPException(404, "分享链接已失效或不存在")


async def _read_snapshot(request: Request) -> Snapshot:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(415, "请提交 JSON 格式的分享内容")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "分享内容过长")
            body.extend(chunk)
        return Snapshot.model_validate_json(body)
    except ValidationError as exc:
        # Do not echo attacker-controlled strings or submitted content in errors.
        raise HTTPException(422, "分享内容格式不正确或超出限制") from exc
    except ClientDisconnect as exc:
        raise HTTPException(400, "分享内容未传完") from exc


@router.post("/api/shares", status_code=201)
async def create_share(request: Request) -> dict[str, str]:
    snapshot = await _read_snapshot(request)
    try:
        return await run_in_threadpool(_save, snapshot.model_dump_json(exclude_none=True))
    except sqlite3.Error as exc:
        raise _database_error(exc) from exc


@router.get("/api/shares/{share_id}", response_model=Snapshot)
def get_share(share_id: str) -> Response:
    if not SHARE_ID.fullmatch(share_id):
        raise _not_found()
    try:
        snapshot = _load(share_id)
    except sqlite3.Error as exc:
        raise _database_error(exc) from exc
    if snapshot is None:
        raise _not_found()
    return Response(snapshot, media_type="application/json")


@router.delete("/api/shares/{share_id}", status_code=204)
def revoke_share(share_id: str, request: Request) -> Response:
    if not SHARE_ID.fullmatch(share_id):
        raise _not_found()
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not REVOKE_KEY.fullmatch(key):
        raise HTTPException(401, "需要撤销密钥", headers={"WWW-Authenticate": "Bearer"})
    try:
        _revoke(share_id, key)
    except sqlite3.Error as exc:
        raise _database_error(exc) from exc
    return Response(status_code=204)


def _share_metadata(share_id: str, *, include_cover: bool = False) -> dict:
    if not SHARE_ID.fullmatch(share_id):
        raise _not_found()
    try:
        snapshot = _load(share_id)
    except sqlite3.Error as exc:
        raise _database_error(exc) from exc
    if snapshot is None:
        raise _not_found()
    return preview_metadata(json.loads(snapshot)["messages"], include_cover=include_cover)


@router.get("/share/{share_id}/cover.png", include_in_schema=False)
def share_cover(share_id: str) -> Response:
    preview = _share_metadata(share_id, include_cover=True)
    return Response(
        render_cover(preview["kind"], preview["avatar"], preview["headline"], preview["detail"]),
        media_type="image/png",
    )


@router.get("/share/{share_id}", include_in_schema=False)
def share_page(share_id: str) -> HTMLResponse:
    if not SHARE_ID.fullmatch(share_id) or not SHARE_PAGE.is_file():
        raise _not_found()
    template = SHARE_PAGE.read_text(encoding="utf-8")
    headers = {"X-Frame-Options": "DENY"}
    try:
        preview = _share_metadata(share_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # Keep the recipient's friendly expired-link screen without publishing any metadata.
        return HTMLResponse(template, status_code=404, headers=headers)
    url = f"{SHARE_PUBLIC_ORIGIN}/share/{share_id}"
    cover = f"{url}/cover.png?v=2"
    properties = {
        "og:type": "website",
        "og:site_name": "Laplace",
        "og:url": url,
        "og:title": preview["title"],
        "og:description": preview["description"],
        "og:image": cover,
        "og:image:type": "image/png",
        "og:image:width": "1200",
        "og:image:height": "600",
        "og:image:alt": "Laplace 对话分享封面",
    }
    names = {
        "description": preview["description"],
        "twitter:card": "summary_large_image",
        "twitter:title": preview["title"],
        "twitter:description": preview["description"],
        "twitter:image": cover,
        "twitter:image:alt": properties["og:image:alt"],
    }
    tags = [f'<meta property="{key}" content="{escape(value, quote=True)}">' for key, value in properties.items()]
    tags += [f'<meta name="{key}" content="{escape(value, quote=True)}">' for key, value in names.items()]
    tags.append(f'<link rel="canonical" href="{url}">')
    html = template.replace("<!-- share-preview-metadata -->", "\n  ".join(tags), 1)
    return HTMLResponse(html, headers=headers)
