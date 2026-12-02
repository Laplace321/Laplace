"""Public shares do not depend on the originating browser, session or query."""

import hashlib
import secrets
import sqlite3
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import shares
from server.main import app

CREATE = "/api/shares"
TEXT_ONLY = {"messages": [{"role": "user", "text": "请问术阶戴冠战怎么打？"}]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(shares, "SHARES_DB", tmp_path / "shares.sqlite")
    return TestClient(app, client=(tmp_path.name, 50000))


def assert_private(response):
    assert response.headers["Cache-Control"] == "no-store"
    assert "noindex" in response.headers["X-Robots-Tag"]
    assert response.headers["Referrer-Policy"] == "no-referrer"


def create(client, snapshot=TEXT_ONLY):
    response = client.post(CREATE, json=snapshot)
    assert response.status_code == 201, response.text
    assert_private(response)
    assert set(response.json()) == {"id", "revoke_key"}
    return response.json()


def auth(key):
    return {"Authorization": f"Bearer {key}"}


def test_share_round_trip_and_independent_revocation(client):
    snapshot = {
        "messages": [
            {"role": "assistant", "text": "未选择原问题也可分享。"},
            {"role": "user", "text": " 保留原文及顺序。\n"},
            {"role": "assistant", "text": "卡片如下：", "display": {"类型": "从者", "项目": [{"名称": "雨之魔女梣"}]}},
        ]
    }
    first, second = create(client, snapshot), create(client, snapshot)
    assert first["id"] != second["id"]
    assert first["revoke_key"] != second["revoke_key"]
    path = f"{CREATE}/{first['id']}"

    with closing(sqlite3.connect(shares.SHARES_DB)) as conn:
        stored = conn.execute("SELECT revoke_hash, snapshot FROM shares WHERE id = ?", (first["id"],)).fetchone()
    assert stored[0] == hashlib.sha256(first["revoke_key"].encode()).digest()
    assert first["revoke_key"].encode() not in shares.SHARES_DB.read_bytes()
    assert first["revoke_key"] not in stored[1]

    reader = TestClient(app)
    response = reader.get(path)
    assert response.status_code == 200
    assert response.json() == snapshot
    assert_private(response)

    unauthorized = reader.delete(path)
    assert unauthorized.status_code == 401
    assert unauthorized.headers["WWW-Authenticate"] == "Bearer"
    assert_private(unauthorized)
    for wrong_key in (second["revoke_key"], secrets.token_urlsafe(32)):
        response = reader.delete(path, headers=auth(wrong_key))
        assert response.status_code == 403
        assert_private(response)
    assert reader.get(path).status_code == 200

    revoked = client.delete(path, headers=auth(first["revoke_key"]))
    assert revoked.status_code == 204
    assert not revoked.content
    assert_private(revoked)
    missing = reader.get(path)
    assert missing.status_code == 404
    assert_private(missing)
    assert client.delete(path, headers=auth(first["revoke_key"])).status_code == 404
    assert reader.get(f"{CREATE}/{second['id']}").json() == snapshot
    assert reader.get(CREATE).status_code == 404  # There is no share list.


@pytest.mark.parametrize("kind", ["从者", "从者列表", "从者对比", "礼装", "礼装列表", "礼装对比"])
def test_share_retains_only_atlas_card_faces(client, kind):
    official = "https://static.atlasacademy.io/JP/Faces/f_1000.png"
    urls = [official, "https://example.org/image.png", official + "?extra=1"]
    snapshot = {
        "messages": [
            {
                "role": "assistant",
                "text": "",
                "display": {
                    "类型": kind,
                    "项目": [{"名称": "卡片", "头像": url} for url in urls],
                },
            }
        ]
    }
    created = create(client, snapshot)
    cards = client.get(f"{CREATE}/{created['id']}").json()["messages"][0]["display"]["项目"]
    assert [card.get("头像") for card in cards] == [official, None, None]


def test_display_only_keeps_public_renderer_fields(client):
    team = {
        "类型": "共享队伍",
        "关卡": {"名称": "戴冠战", "questId": 12},
        "推荐编队": [
            {"编队": [{"从者": "雨之魔女梣", "位置": "前排一", "internal": "private"}], "trace_id": "private"}
        ],
        "html": "ignored",
    }
    created = create(client, {"messages": [{"role": "assistant", "text": "", "display": team}]})
    response = client.get(f"{CREATE}/{created['id']}")
    assert response.json() == {
        "messages": [
            {
                "role": "assistant",
                "text": "",
                "display": {
                    "类型": "共享队伍",
                    "关卡": {"名称": "戴冠战"},
                    "推荐编队": [{"编队": [{"从者": "雨之魔女梣", "位置": "前排一"}]}],
                },
            }
        ]
    }


@pytest.mark.parametrize(
    "body",
    [
        {"messages": []},
        {"messages": TEXT_ONLY["messages"] * (shares.MAX_MESSAGES + 1)},
        {"messages": [{"role": "system", "text": "not public"}]},
        {"messages": [{"role": "assistant", "text": 42}]},
        {"messages": [{"role": "user", "text": "  "}]},
        {"messages": [{"role": "user", "text": "a" * (shares.MAX_TEXT_LENGTH + 1)}]},
        {"messages": [{"role": "assistant", "text": "x", "trace_id": "private"}]},
        {"messages": [{"role": "assistant", "text": "x", "display": {"类型": "未支持"}}]},
        {"messages": [{"role": "assistant", "text": "x", "display": {"类型": "从者", "项目": "not an array"}}]},
        {"messages": [{"role": "user", "text": "x", "display": {"类型": "从者"}}]},
        {"messages": TEXT_ONLY["messages"], "session_id": "private"},
    ],
)
def test_invalid_snapshot_not_saved_or_echoed(client, body):
    response = client.post(CREATE, json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "分享内容格式不正确或超出限制"}
    assert_private(response)
    assert not shares.SHARES_DB.exists()


def test_body_size_is_bounded_while_streaming(client, monkeypatch):
    monkeypatch.setattr(shares, "MAX_REQUEST_BYTES", 100)
    response = client.post(
        CREATE,
        content=iter([b'{"messages":[{"role":"user","text":"', b"a" * 100, b'"}]}']),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert_private(response)
    assert not shares.SHARES_DB.exists()
    assert client.post(CREATE, content="not JSON").status_code == 415
    assert client.post(CREATE, content="{", headers={"Content-Type": "application/json"}).status_code == 422


def test_storage_limit_preserves_existing_snapshots(client, monkeypatch):
    saved = create(client)
    monkeypatch.setattr(shares, "MAX_DATABASE_BYTES", 8192)
    response = client.post(CREATE, json={"messages": [{"role": "assistant", "text": "字" * shares.MAX_TEXT_LENGTH}]})
    assert response.status_code == 507
    assert_private(response)
    assert client.get(f"{CREATE}/{saved['id']}").json() == TEXT_ONLY
    assert client.delete(f"{CREATE}/{saved['id']}", headers=auth(saved["revoke_key"])).status_code == 204


def test_share_rate_limiter_does_not_use_untrusted_forwarded_for(tmp_path, monkeypatch):
    monkeypatch.setattr(shares, "SHARES_DB", tmp_path / "shares.sqlite")
    test_app = FastAPI()
    test_app.include_router(shares.router)
    test_app.add_middleware(shares.ShareRateLimitMiddleware, max_requests=1, paths=[CREATE])
    client = TestClient(test_app)
    saved = create(client)
    response = client.get(f"{CREATE}/{saved['id']}", headers={"X-Forwarded-For": "192.0.2.1"})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert_private(response)


def test_share_preview_missing_snapshot_returns_no_metadata(client):
    unknown_id = secrets.token_urlsafe(16)
    for path in (
        f"/share/{unknown_id}",
        f"/share/{unknown_id}/cover.png",
        f"{CREATE}/{unknown_id}",
        "/share/not-an-id",
    ):
        response = client.get(path)
        assert response.status_code == 404
        assert "og:title" not in response.text
        assert_private(response)
    assert not shares.SHARES_DB.exists()


def test_social_preview_initial_html_cover_and_revocation(client):
    snapshot = {
        "messages": [
            {"role": "user", "text": '这句带 "引号" & 符号吗？'},
            {"role": "assistant", "text": "第一句。第二段不出现在预览里。"},
        ]
    }
    saved = create(client, snapshot)
    path = f"/share/{saved['id']}"
    page = client.get(path)
    assert page.status_code == 200
    assert page.headers["Content-Type"].startswith("text/html")
    assert_private(page)
    assert '<meta property="og:title"' in page.text
    assert "&quot;引号&quot; &amp; 符号" in page.text
    assert '<meta name="twitter:card" content="summary_large_image">' in page.text
    assert 'content="第一句。"' in page.text
    assert "第二段不出现在预览里" not in page.text
    assert saved["revoke_key"] not in page.text
    assert f"https://laplace-fgo.wuji321.com{path}/cover.png?v=2" in page.text
    assert '<meta property="og:image:height" content="600">' in page.text
    cover = client.get(f"{path}/cover.png")
    assert cover.status_code == 200
    assert_private(cover)
    assert cover.headers["Content-Type"] == "image/png"
    assert cover.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(cover.content[16:20], "big") == 1200
    assert int.from_bytes(cover.content[20:24], "big") == 600
    assert client.delete(f"{CREATE}/{saved['id']}", headers=auth(saved["revoke_key"])).status_code == 204
    assert client.get(path).status_code == 404
    assert client.get(f"{path}/cover.png").status_code == 404
