import asyncio
from io import BytesIO

import httpx
import pytest
from PIL import Image, ImageChops, ImageDraw

from server import share_cover

_FACE = "https://static.atlasacademy.io/JP/Faces/f_1001000.png"
_NAVY = (10, 31, 74)
_GOLD = (201, 169, 97)
_GOLD_TEXT = (121, 95, 40)
_RED = (255, 0, 0)
_TILE = (306, 220, 474, 388)
_COPY = (503, 170, 894, 438)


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
    share_cover._render.cache_clear()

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
    share_cover._render.cache_clear()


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
    covers = []
    for kind in ("team", "text"):
        data = share_cover.render_cover(kind, _FACE, "术阶戴冠战", "3 支共享队伍")
        covers.append(data)
        assert data == share_cover.render_cover(kind, None, "术阶戴冠战", "3 支共享队伍")
        with Image.open(BytesIO(data)) as image:
            assert (image.format, image.mode, image.size) == ("PNG", "RGB", (1200, 600))
            x0, y0, x1, y1 = ImageChops.difference(image, share_cover._paper()).getbbox()
            assert 300 <= x0 < x1 <= 900 and 170 <= y0 < y1 <= 438
            assert image.getpixel((306, 220)) == _NAVY
            assert image.getpixel((473, 387)) == _GOLD
            assert _GOLD_TEXT in image.crop(_COPY).get_flattened_data()
            assert _NAVY in image.crop(_COPY).get_flattened_data()
            square = image.crop((300, 0, 900, 600))
            assert _NAVY in square.crop((210, 525, 420, 550)).get_flattened_data()  # LAPLACE
    assert covers[0] != covers[1]
    assert not requests


def test_bundled_cjk_font_and_layout():
    font = share_cover._font(60)
    missing = bytes(font.getmask("\U0010ffff"))
    assert all(bytes(font.getmask(char)) != missing for char in "术阶羁绊容赦なく完全に…")
    name = "容赦なく完全に"
    assert share_cover._wrap(name, font, ellipsize=False) == ["容赦なく完全", "に"]
    compact_font, compact_lines = share_cover._headline_layout(name)
    assert compact_font.size == 48 and compact_lines == [name]
    normal_font, normal_lines = share_cover._headline_layout("术阶戴冠战")
    assert normal_font.size == 60 and normal_lines == ["术阶戴冠战"]
    wrapped_font, wrapped_lines = share_cover._headline_layout("宽" * 9)
    assert wrapped_font.size == 60 and len(wrapped_lines) == 2
    long_font, lines = share_cover._headline_layout("宽" * 100)
    assert len(lines) == 2 and lines[-1].endswith("…")
    for line in lines:
        left, _, right, _ = long_font.getbbox(line)
        assert right - left <= _COPY[2] - _COPY[0]


def test_bounded_normalized_text_and_no_partial_detail():
    headline = "冠位戴冠战"
    assert share_cover.render_cover("text", None, "  冠位\u202e戴冠战\n") == share_cover.render_cover(
        "text", None, headline
    )
    assert share_cover.render_cover("text", None, "从者" * 10000) == share_cover.render_cover(
        "text", None, "从者" * 65 + "不影响封面"
    )
    assert share_cover.render_cover("text", None, headline, "必须满足条件" * 12) == share_cover.render_cover(
        "text", None, headline
    )


def test_missing_font_still_returns_icon_cover(atlas, monkeypatch):
    def missing(_size):
        raise OSError("font not readable")

    monkeypatch.setattr(share_cover, "_font", missing)
    assert share_cover.render_cover("text", None, "戴冠战编队", "按关卡职阶出击") == share_cover.render_cover(
        "text", None
    )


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
    text = ("容赦なく完全に", "满破羁绊 +20%")
    assert share_cover.render_cover("portrait", avatar, *text) == share_cover.render_cover("text", None, *text)
    assert not requests


def test_portrait_is_center_cropped_and_cached_independently_of_text(atlas):
    requests = atlas(_response(_png()))
    headline = "容赦なく完全に"
    data = share_cover.render_cover("portrait", _FACE, headline, "满破羁绊 +20%")
    updated = share_cover.render_cover("portrait", _FACE, headline, "羁绊 +10%")
    assert data != updated
    assert data == share_cover.render_cover("portrait", _FACE, headline, "满破羁绊 +20%")
    assert len(requests) == 1
    with Image.open(BytesIO(data)) as image, Image.open(BytesIO(updated)) as other:
        assert (image.format, image.size) == ("PNG", (1200, 600))
        assert image.getpixel((435, 223)) == _RED  # square filled, not letterboxed
        assert image.getpixel((320, 223)) == _NAVY  # transparent half over tile
        assert image.getpixel((473, 387)) == _GOLD  # accent stays above portrait
        assert image.crop(_TILE).tobytes() == other.crop(_TILE).tobytes()
        x0, _, x1, _ = ImageChops.difference(image, other).getbbox()
        assert _COPY[0] <= x0 < x1 <= _COPY[2]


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
    text = ("从者名称", "羁绊 +20%")
    fallback = share_cover.render_cover("text", None, *text)
    assert share_cover.render_cover("portrait", _FACE, *text) == fallback
    assert share_cover.render_cover("portrait", _FACE, *text) != fallback
    assert len(requests) == 2


def test_total_timeout_stops_stream_of_individually_fast_chunks(atlas, monkeypatch):
    monkeypatch.setattr(share_cover, "_FETCH_TIMEOUT", 0.05)
    image = _png()
    requests = atlas(_response(*(image[i : i + 8] for i in range(0, len(image), 8)), pause=0.02))
    assert share_cover.render_cover("portrait", _FACE) == share_cover.render_cover("text", None)
    assert len(requests) == 1
