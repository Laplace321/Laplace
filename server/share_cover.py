"""Render 1200×630 link covers from local artwork and optional Atlas portraits."""

import asyncio
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageOps

_ASSETS = Path(__file__).with_name("assets") / "share_cover"
_ATLAS_ORIGIN = "https://static.atlasacademy.io"
_ATLAS_FACE = re.compile(rf"{re.escape(_ATLAS_ORIGIN)}(/(?:CN|JP)/Faces/f_[0-9]{{1,20}}\.png)")
_FETCH_TIMEOUT = 2.0
_MAX_FACE_BYTES = 512 * 1024
_MAX_FACE_SIDE = 512
# Interior of the blank portrait tile; the border and wordmark stay in the template.
_PORTRAIT_BOX = (502, 178, 698, 374)


@lru_cache(maxsize=3)
def _template(kind: str) -> bytes:
    return (_ASSETS / f"{kind}.png").read_bytes()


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
def _portrait(path: str) -> bytes:
    # Cache only completed covers; Atlas outages must not pin a fallback.
    data = asyncio.run(_fetch_face(path))
    with Image.open(BytesIO(data), formats=["PNG"]) as source:
        if not (0 < min(source.size) <= max(source.size) <= _MAX_FACE_SIDE) or source.is_animated:
            raise ValueError("Invalid Atlas portrait dimensions or frame count")
        x0, y0, x1, y1 = _PORTRAIT_BOX
        face = ImageOps.contain(source.convert("RGBA"), (x1 - x0, y1 - y0), Image.Resampling.LANCZOS)

    with Image.open(BytesIO(_template("portrait"))) as cover:
        position = ((x0 + x1 - face.width) // 2, (y0 + y1 - face.height) // 2)
        cover.paste(face, position, face)
        output = BytesIO()
        cover.save(output, format="PNG")
        return output.getvalue()


def render_cover(kind: str, avatar: str | None) -> bytes:
    """Return a PNG; call from a synchronous route or a worker thread."""
    if kind == "team":
        return _template("team")
    if kind == "portrait" and avatar:
        match = _ATLAS_FACE.fullmatch(avatar)
        if match:
            try:
                return _portrait(match[1])
            except (httpx.HTTPError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                pass
    return _template("text")
