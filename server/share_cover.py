"""Render 1200×600 link covers with a square-crop-safe subject and wordmark."""

import asyncio
import re
import unicodedata
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

_ASSETS = Path(__file__).with_name("assets") / "share_cover"
_ATLAS_ORIGIN = "https://static.atlasacademy.io"
_ATLAS_FACE = re.compile(rf"{re.escape(_ATLAS_ORIGIN)}(/(?:CN|JP)/Faces/f_[0-9]{{1,20}}\.png)")
_FETCH_TIMEOUT = 2.0
_MAX_FACE_BYTES = 512 * 1024
_MAX_FACE_SIDE = 512
_SIZE = (1200, 600)
_INK = "#0a1f4a"
_GRID = "#e6edf7"
_GOLD = "#c9a961"
_GOLD_TEXT = "#795f28"
_MARK_SIZE = 168
_MARK_RULE = 5
# The review's 49% lockup and 2.4%-wide gap leave a 391px text column.
_LOCKUP_WIDTH = 588
_MARK_GAP = 29
_TEXT_WIDTH = _LOCKUP_WIDTH - _MARK_SIZE - _MARK_GAP
_MAX_TEXT_CHARS = 128
_ELLIPSIS = "…"


async def _fetch_face(path: str) -> bytes:
    # Bound the entire request, not just idle time between chunks.
    async with asyncio.timeout(_FETCH_TIMEOUT):
        async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            async with client.stream(
                "GET", _ATLAS_ORIGIN + path, headers={"Accept": "image/png", "Accept-Encoding": "identity"}
            ) as response:
                if (
                    response.status_code != 200
                    or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "image/png"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or int(response.headers.get("Content-Length", "0")) > _MAX_FACE_BYTES
                ):
                    raise ValueError("Invalid Atlas portrait response")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > _MAX_FACE_BYTES:
                        raise ValueError("Atlas portrait exceeds the byte limit")
                    data.extend(chunk)
                return bytes(data)


@lru_cache(maxsize=32)
def _portrait(path: str) -> Image.Image:
    # Cache validated portraits independently of the text on a cover.
    data = asyncio.run(_fetch_face(path))
    with Image.open(BytesIO(data), formats=["PNG"]) as source:
        if not (0 < min(source.size) <= max(source.size) <= _MAX_FACE_SIDE) or source.is_animated:
            raise ValueError("Invalid Atlas portrait dimensions or frame count")
        return ImageOps.fit(source.convert("RGBA"), (_MARK_SIZE, _MARK_SIZE), Image.Resampling.LANCZOS)


@lru_cache(maxsize=2)
def _mask(name: str) -> Image.Image:
    with Image.open(_ASSETS / name) as source:
        return source.convert("L")


@lru_cache(maxsize=1)
def _paper() -> Image.Image:
    image = Image.new("RGB", _SIZE, "white")
    draw = ImageDraw.Draw(image)
    width, height = _SIZE
    for x in range(0, width, 48):
        draw.line((x, 0, x, height - 1), fill=_GRID)
    for y in range(8, height, 48):
        draw.line((0, y, width - 1, y), fill=_GRID)
    draw.rectangle((0, 0, width - 1, 7), fill=_INK)
    draw.line([(1031, 545), (1139, 545), (1139, 462)], fill=_GOLD, width=2)
    wordmark = _mask("wordmark.png")
    left = (width - wordmark.width - 30) // 2
    draw.polygon([(left, 538), (left + 9, 529), (left + 18, 538), (left + 9, 547)], fill=_GOLD_TEXT)
    image.paste(_INK, (left + 30, 525), wordmark)
    return image


@lru_cache(maxsize=8)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_ASSETS / "NotoSansSC-Bold.otf", size, layout_engine=ImageFont.Layout.BASIC)


def _cover_text(text: str) -> str:
    # Bound both shaping work and cache keys. Strip invisible formatting and line breaks.
    prefix = unicodedata.normalize("NFC", text[:_MAX_TEXT_CHARS])
    prefix = " ".join("".join(c if c.isprintable() else " " if c.isspace() else "" for c in prefix).split())
    return prefix


def _wrap(text: str, font: ImageFont.FreeTypeFont, *, ellipsize: bool) -> list[str]:
    def fits(line: str) -> bool:
        left, _, right, _ = font.getbbox(line)
        return right - left <= _TEXT_WIDTH

    lines = []
    for _ in range(2):
        if not text:
            break
        end = 1
        while end <= len(text) and fits(text[:end]):
            end += 1
        end -= 1
        line = text[:end]
        # Keep a word together when there is a nearby space; CJK can wrap without spaces.
        if end < len(text) and text[end] != " " and (space := line.rfind(" ")) >= end * 0.65:
            end = space
        lines.append(text[:end].rstrip())
        text = text[end:].lstrip()
    if not text:
        return lines
    if not ellipsize:
        return []
    last = lines[-1]
    while last and not fits(last + _ELLIPSIS):
        last = last[:-1].rstrip()
    lines[-1] = last + _ELLIPSIS
    return lines


def _headline_layout(text: str) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    normal = _font(60)
    lines = _wrap(text, normal, ellipsize=False)
    if len(lines) == 1 or not text:
        return normal, lines
    compact = _font(48)
    compact_lines = _wrap(text, compact, ellipsize=True)
    if len(compact_lines) == 1 or not lines:
        return compact, compact_lines
    return normal, lines


def _text_column(headline: str, detail: str) -> Image.Image | None:
    try:
        headline_font, headline_lines = _headline_layout(headline)
        detail_font = _font(43)
        detail_lines = _wrap(detail, detail_font, ellipsize=False)
        if detail and not detail_lines:
            detail_font = _font(34)
            # Omit a detail that cannot fit whole: truncating it can drop a qualifier.
            detail_lines = _wrap(detail, detail_font, ellipsize=False)
    except OSError:
        # A missing/unreadable font must not prevent a crawler getting a cover.
        return None

    rows = [(line, headline_font, _INK) for line in headline_lines]
    rows += [(line, detail_font, _GOLD_TEXT) for line in detail_lines]
    if not rows:
        return None
    gap = 5 if headline_lines and detail_lines else 0
    height = sum(round(font.size * 1.22) for _, font, _ in rows) + gap
    layer = Image.new("RGBA", (_TEXT_WIDTH, height))
    draw = ImageDraw.Draw(layer)
    y = 0
    for index, (line, font, color) in enumerate(rows):
        if index == len(headline_lines):
            y += gap
        left, top, _, bottom = font.getbbox(line)
        leading = round(font.size * 1.22)
        draw.text((-left, y + (leading - (bottom - top)) // 2 - top), line, font=font, fill=color)
        y += leading
    return layer


@lru_cache(maxsize=32)
def _render(kind: str, headline: str, detail: str, path: str | None = None) -> bytes:
    face = _portrait(path) if path else None  # Failure raises before any layout can be cached.
    image = _paper().copy()
    draw = ImageDraw.Draw(image)
    column = _text_column(headline, detail) if headline or detail else None
    x = (_SIZE[0] - (_LOCKUP_WIDTH if column else _MARK_SIZE)) // 2
    cy = _SIZE[1] // 2 + 4  # Account for the top rule, like the prototype's border box.
    y = cy - _MARK_SIZE // 2
    draw.rectangle((x, y, x + _MARK_SIZE - 1, y + _MARK_SIZE - 1), fill=_INK)
    if face is not None:
        image.paste(face, (x, y), face)
    elif kind == "team":
        for x0, top, right, bottom in ((36, 52, 58, 116), (73, 43, 95, 125), (110, 52, 132, 116)):
            draw.rectangle((x + x0, y + top, x + right, y + bottom), outline=_GOLD, width=5)
    else:
        mark = _mask("qa-mark.png")
        image.paste("white", (x + (_MARK_SIZE - mark.width) // 2, cy - mark.height // 2), mark)
    draw.rectangle((x, y + _MARK_SIZE - _MARK_RULE, x + _MARK_SIZE - 1, y + _MARK_SIZE - 1), fill=_GOLD)
    if column is not None:
        image.paste(column, (x + _MARK_SIZE + _MARK_GAP, cy - column.height // 2), column)

    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def render_cover(kind: str, avatar: str | None, headline: str = "", detail: str = "") -> bytes:
    """Return a PNG; call from a synchronous route or a worker thread."""
    headline = _cover_text(headline) + (_ELLIPSIS if len(headline) > _MAX_TEXT_CHARS else "")
    detail = _cover_text(detail) if len(detail) <= _MAX_TEXT_CHARS else ""
    if kind == "team":
        return _render("team", headline, detail)
    if kind == "portrait" and avatar:
        match = _ATLAS_FACE.fullmatch(avatar)
        if match:
            try:
                return _render("portrait", headline, detail, match[1])
            except (httpx.HTTPError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                pass
    return _render("text", headline, detail)
