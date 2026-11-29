"""B 站反馈采集器的纯函数回归测试（全程不发网络请求）。

这些用例锁住的是踩过的坑：占位评论、楼中楼重复计数、图文动态没有标题、
限流后还硬撞接口。改采集逻辑时先看这里。
"""

from __future__ import annotations

import time

import pytest

from scripts.bilibili_feedback.collect import (
    BiliError,
    Client,
    _as_ts,
    _first_line,
    _norm_discovery_entry,
    _norm_feed_item,
    _real_reply,
    _record,
)


def _main(rpid: int, text: str, subs: tuple[tuple[int, str], ...] = ()) -> dict:
    return {
        "kind": "video",
        "id": str(rpid),
        "author": f"玩家{rpid}",
        "is_up": False,
        "text": text,
        "likes": 0,
        "sent_ts": 1795900000,
        "sent_at": "2026-11-29",
        "reply_to": "",
        "mentions": [],
        "pictures": 0,
        "laplace_mention": False,
        "sub": False,
        "replies": [
            {"kind": "sub", "id": str(sid), "author": f"玩家{sid}", "text": sub_text, "sent_ts": 1795900001}
            for sid, sub_text in subs
        ],
    }


def test_record_filters_already_seen_threads_and_subs():
    """同一批评论跑第二遍不该重复进日报；只把新出现的楼中楼带出来。"""
    seen: dict[str, int] = {}
    now = 1795900000
    first = _record({}, [_main(1, "能不能按我的卡池配队", ((11, "同求"), (12, "+1")))], seen, now)
    assert len(first) == 1
    assert len(first[0]["replies"]) == 2
    assert first[0]["is_new_thread"] is True

    assert _record({}, [_main(1, "能不能按我的卡池配队", ((11, "同求"), (12, "+1")))], seen, now) == []

    later = _record({}, [_main(1, "能不能按我的卡池配队", ((11, "同求"), (12, "+1"), (13, "蹲一个")))], seen, now)
    assert len(later) == 1
    assert later[0]["is_new_thread"] is False
    assert [s["id"] for s in later[0]["replies"]] == ["13"]


def test_record_dedups_danmaku_by_id():
    seen: dict[str, int] = {}
    now = 1795900000
    dm = {"kind": "danmaku", "id": "dm123", "text": "1、网页版", "sent_ts": now, "sent_at": "2026-11-29", "offset": 1}
    assert len(_record({}, [dm], seen, now)) == 1
    assert _record({}, [dict(dm)], seen, now) == []


def test_real_reply_drops_placeholder_entries():
    """置顶位会返回没有 rpid / 正文为空的占位条目，不能当成一条评论。"""
    assert _real_reply({"rpid": 1, "content": {"message": "好用"}}) is True
    assert _real_reply({"rpid": None, "content": {"message": "置顶卡片"}}) is False
    assert _real_reply({"rpid": 2, "content": {"message": "   "}}) is False
    assert _real_reply(None) is False


def test_norm_discovery_entry_reads_ids_out_of_urls():
    dyn = _norm_discovery_entry({"url": "https://t.bilibili.com/1213812604594552855", "pub_ts": "1781451170"})
    assert dyn["type"] == "dynamic"
    assert dyn["dynamic_id"] == "1213812604594552855"
    assert dyn["pub_ts"] == 1781451170

    video = _norm_discovery_entry({"url": "https://www.bilibili.com/video/BV1k7RrBWEPv", "title": "demo"})
    assert video["type"] == "video"
    assert video["bvid"] == "BV1k7RrBWEPv"

    assert _norm_discovery_entry({"url": "https://www.bilibili.com"}) is None


def test_norm_feed_item_falls_back_to_opus_and_article_text():
    """图文动态正文藏在 major.opus.summary 里，只读 desc 会得到一条空标题目标。"""
    item = _norm_feed_item(
        {
            "id_str": "1299999999999999999",
            "modules": {
                "module_author": {"pub_ts": "1795900000"},
                "module_dynamic": {
                    "desc": {"rich_text_nodes": []},
                    "major": {
                        "opus": {"summary": {"rich_text_nodes": [{"text": "求个 API"}, {"text": "想接自己的后端"}]}}
                    },
                },
            },
        }
    )
    assert item["type"] == "dynamic"
    assert "求个 API" in item["desc"]
    assert item["pub_ts"] == 1795900000


def test_first_line_and_as_ts():
    assert _first_line("\n  第一行\n第二行") == "第一行"
    assert _first_line(None) == ""
    assert _as_ts("1795900000") == 1795900000
    assert _as_ts(None) == 0


def test_client_skips_requests_while_cooling_down():
    """撞过 412 之后本轮不再硬撞，避免把冷却时间越拖越长。"""
    client = Client()
    client.cooldown_until = time.time() + 60
    with pytest.raises(BiliError, match="冷却"):
        client._raw("https://api.bilibili.com/x/v2/reply/main?type=1&oid=1")
