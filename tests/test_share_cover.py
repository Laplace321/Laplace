import asyncio
from io import BytesIO

import httpx
import pytest
from PIL import Image, ImageChops, ImageDraw

from server import share_cover

_FACE = "https://static.atlasacademy.io/JP/Faces/f_1001000.png"
_NAVY = (10, 31, 74)
_GOLD = (201, 169, 97)
_RED = (255, 0, 0)


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes, pause: float = 0):
        self.chunks = chunks
        self.pause = pause

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(self.pause)
            yield chunk


@pytest.fixture
def atlas(monkeypatch):
    original_client = httpx.AsyncClient
    seen = []
    share_cover._portrait.cache_clear()

    def stub(*responses):
        def handler(request):
            seen.append(request)
            assert str(request.url) == _FACE
            assert request.headers["Accept-Encoding"] == "identity"
            response = next(pending)
            if isinstance(response, Exception):
                raise response
            return response

        def client(**kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False
            return original_client(transport=httpx.MockTransport(handler), **kwargs)

        pending = iter(responses)
        monkeypatch.setattr(share_cover.httpx, "AsyncClient", client)
        return seen

    yield stub
    share_cover._portrait.cache_clear()


def _png(size=(80, 40)):
    image = Image.new("RGBA", size)
    ImageDraw.Draw(image).rectangle((size[0] // 2, 0, size[0] - 1, size[1] - 1), fill="red")
    result = BytesIO()
    image.save(result, format="PNG")
    return result.getvalue()


def _response(*chunks, status=200, pause=0, **headers):
    return httpx.Response(
        status, headers={"content-type": "image/png", **headers}, stream=_Chunks(*chunks, pause=pause)
    )


def test_local_covers_are_distinct_and_fit_square_crop(atlas):
    requests = atlas()
    covers = [share_cover.render_cover(kind, _FACE) for kind in ("team", "text")]
    assert covers[0] != covers[1]
    for kind, data in zip(("team", "text"), covers, strict=True):
        assert data == share_cover.render_cover(kind, None)
        with Image.open(BytesIO(data)) as image:
            assert (image.format, image.mode, image.size) == ("PNG", "RGB", (1200, 630))
            assert image.getpixel((600, 175)) == _NAVY
            assert image.getpixel((600, 376)) == _GOLD
            square = image.crop((285, 0, 915, 630))
            assert square.getpixel((215, 175)) == square.getpixel((415, 175)) == _NAVY
            wordmark_pixels = square.crop((200, 392, 430, 455)).get_flattened_data()
            assert (6, 21, 53) in wordmark_pixels  # LAPLACE
    assert not requests


@pytest.mark.parametrize(
    "avatar",
    [
        None,
        "/JP/Faces/f_1001000.png",
        _FACE.replace("https:", "http:"),
        _FACE.replace(".io/", ".io:443/"),
        _FACE.replace(".io/", ".io.example.com/"),
        _FACE.replace(".io/", ".io@localhost/"),
        _FACE.replace("/JP/", "/NA/"),
        _FACE.replace("/Faces/", "/Faces/../Faces/"),
        _FACE.replace("f_100", "f_%3100"),
        _FACE.replace("f_100", "f_１00"),
        _FACE + "?a=1",
        _FACE + "#face",
        _FACE + "\n",
    ],
)
def test_noncanonical_faces_never_request(atlas, avatar):
    requests = atlas()
    assert share_cover.render_cover("portrait", avatar) == share_cover.render_cover("text", None)
    assert not requests


def test_portrait_is_contained_in_tile_and_cached(atlas):
    requests = atlas(_response(_png()))
    data = share_cover.render_cover("portrait", _FACE)
    assert data == share_cover.render_cover("portrait", _FACE)
    assert len(requests) == 1
    with Image.open(BytesIO(data)) as image, Image.open(BytesIO(share_cover._template("portrait"))) as blank:
        assert (image.format, image.size) == ("PNG", (1200, 630))
        assert image.getpixel((650, 275)) == _RED
        assert image.getpixel((550, 275)) == (255, 255, 255)  # transparency
        assert image.getpixel((650, 199)) == (255, 255, 255)  # letterboxing
        x0, y0, x1, y1 = ImageChops.difference(image, blank).getbbox()
        assert 502 <= x0 < x1 <= 698 and 178 <= y0 < y1 <= 374


@pytest.mark.parametrize(
    "failure",
    [
        "redirect",
        "missing",
        "network",
        "type",
        "encoding",
        "declared-length",
        "stream-length",
        "invalid-png",
        "oversized-image",
    ],
)
def test_portrait_failure_returns_text_without_caching_failure(atlas, failure):
    failures = {
        "redirect": _response(status=302, location="https://example.com/face.png"),
        "missing": _response(status=404),
        "network": httpx.ConnectError("offline"),
        "type": _response(b"html", **{"content-type": "text/html"}),
        "encoding": _response(b"gzip", **{"content-encoding": "gzip"}),
        "declared-length": _response(**{"content-length": str(share_cover._MAX_FACE_BYTES + 1)}),
        "stream-length": _response(b"x" * share_cover._MAX_FACE_BYTES, b"x"),
        "invalid-png": _response(b"not a PNG"),
        "oversized-image": _response(_png((share_cover._MAX_FACE_SIDE + 1, 16))),
    }
    requests = atlas(failures[failure], _response(_png()))
    fallback = share_cover.render_cover("text", None)
    assert share_cover.render_cover("portrait", _FACE) == fallback
    assert share_cover.render_cover("portrait", _FACE) != fallback
    assert len(requests) == 2


def test_total_timeout_stops_stream_of_individually_fast_chunks(atlas, monkeypatch):
    monkeypatch.setattr(share_cover, "_FETCH_TIMEOUT", 0.05)
    image = _png()
    requests = atlas(_response(*(image[i : i + 8] for i in range(0, len(image), 8)), pause=0.02))
    assert share_cover.render_cover("portrait", _FACE) == share_cover.render_cover("text", None)
    assert len(requests) == 1
