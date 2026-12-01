"""B 站反馈采集器的纯函数回归测试（全程不发网络请求）。

这些用例锁住的是踩过的坑：占位评论、楼中楼重复计数、图文动态没有标题、
限流后还硬撞接口。改采集逻辑时先看这里。
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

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
    collect,
    ingest_browser_results,
    list_pending_targets,
    load_state,
    resolve_dynamic_comment_target,
    save_state,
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


def test_resolve_dynamic_comment_target_distinguishes_types_and_rejects_unknown():
    """图文/专栏/视频/转发动态分别解析到实际 comment_type 和对象 ID；未知类型不猜 type=17。"""
    assert resolve_dynamic_comment_target(
        {"dynamic_id": "1221221586383667204", "dynamic_type": "DYNAMIC_TYPE_DRAW", "comment_id_str": "400374020"}
    ) == (11, "400374020", "")
    assert resolve_dynamic_comment_target(
        {"dynamic_id": "1213733693166714905", "dynamic_type": "DYNAMIC_TYPE_ARTICLE", "comment_id_str": "50544163"}
    ) == (12, "50544163", "")
    assert resolve_dynamic_comment_target(
        {"dynamic_id": "1276143828580958226", "dynamic_type": "DYNAMIC_TYPE_AV", "comment_id_str": "117700256864477"}
    ) == (1, "117700256864477", "")
    assert resolve_dynamic_comment_target(
        {"dynamic_id": "1256074610389024772", "dynamic_type": "DYNAMIC_TYPE_FORWARD"}
    ) == (17, "1256074610389024772", "")

    # 未知类型 / 缺失对象 ID 不允许退回 type=17&oid=dynamic_id
    ct, oid, err = resolve_dynamic_comment_target({"dynamic_id": "1221221586383667204"})
    assert ct is None and oid is None and "未知评论类型" in err

    ct2, oid2, err2 = resolve_dynamic_comment_target(
        {"dynamic_id": "1221221586383667204", "dynamic_type": "DYNAMIC_TYPE_DRAW"}
    )
    assert ct2 is None and oid2 is None and "缺少合法评论对象 ID" in err2

    ct3, oid3, err3 = resolve_dynamic_comment_target(
        {"dynamic_id": "999", "dynamic_type": "DYNAMIC_TYPE_PGC", "comment_type": 99, "comment_id_str": "999"}
    )
    assert ct3 is None and oid3 is None and "未知评论类型" in err3


def test_norm_feed_item_extracts_comment_type_and_oid():
    """feed/space 原始项应保留 basic.comment_type 与 comment_id_str。"""
    draw = _norm_feed_item(
        {
            "id_str": "1221221586383667204",
            "type": "DYNAMIC_TYPE_DRAW",
            "basic": {"comment_type": 11, "comment_id_str": "400374020"},
            "modules": {
                "module_author": {"pub_ts": 1783176208},
                "module_dynamic": {"desc": {"rich_text_nodes": [{"text": "枪阶戴冠战攻略已更新"}]}},
            },
        }
    )
    assert draw["dynamic_type"] == "DYNAMIC_TYPE_DRAW"
    assert draw["comment_type"] == 11
    assert draw["comment_id_str"] == "400374020"


def _make_args(tmp_path: Path, **overrides) -> argparse.Namespace:
    base = {
        "mode": "daily",
        "mid": "3125055",
        "discovery": [],
        "bvid": [],
        "feed_pages": 1,
        "recheck_days": 30,
        "backfill_days": 220,
        "keep_seen_days": 400,
        "state_dir": str(tmp_path),
        "out_dir": str(tmp_path),
        "no_http_discovery": True,
        "ingest_browser": "",
        "list_pending": False,
        "json_out": "",
        "markdown_out": "",
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_collect_uses_actual_dynamic_type_dedups_av_and_keeps_unknown_pending(tmp_path: Path, monkeypatch):
    """验证图文(11)/专栏(12)/视频动态(1)按实际 type+oid 查询，视频动态与视频页去重，未知类型留待核查。"""
    discovery = tmp_path / "discovery.json"
    discovery.write_text(
        json.dumps(
            [
                {
                    "url": "https://t.bilibili.com/1221221586383667204",
                    "title": "枪阶戴冠战攻略已更新",
                    "pub_ts": int(time.time()),
                    "dynamic_type": "DYNAMIC_TYPE_DRAW",
                    "comment_type": 11,
                    "comment_id_str": "400374020",
                },
                {
                    "url": "https://t.bilibili.com/1213733693166714905",
                    "title": "v0.5.1 更新日志",
                    "pub_ts": int(time.time()),
                    "dynamic_type": "DYNAMIC_TYPE_ARTICLE",
                    "comment_type": 12,
                    "comment_id_str": "50544163",
                },
                {
                    "url": "https://t.bilibili.com/1276143828580958226",
                    "title": "Laplace 1.0",
                    "pub_ts": int(time.time()),
                    "dynamic_type": "DYNAMIC_TYPE_AV",
                    "comment_type": 1,
                    "comment_id_str": "117700256864477",
                    "bvid": "BV1hV1yz3E29",
                },
                {
                    "url": "https://t.bilibili.com/999000111222",
                    "title": "缺少类型的动态",
                    "pub_ts": int(time.time()),
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    calls: list[tuple[int, str]] = []

    def fake_video_info(self, bvid):
        return {
            "aid": 117700256864477,
            "cid": 44029250545,
            "title": "Laplace 1.0",
            "pubdate": int(time.time()),
            "duration": 214,
            "stat": {"reply": 1, "danmaku": 0},
        }

    def fake_threaded(self, rtype, oid, up_mid):
        calls.append((int(rtype), str(oid)))
        kind = "video" if int(rtype) == 1 else "dynamic"
        if str(oid) == "400374020":
            return [_main(307932593409, "查群体无敌跟群体回避查不了") | {"kind": kind}]
        if str(oid) == "50544163":
            return [_main(5054416301, "专栏评论反馈") | {"kind": kind}]
        if str(oid) == "117700256864477":
            return [_main(325563529216, "只靠共享队伍太少") | {"kind": kind}]
        return []

    monkeypatch.setattr(Client, "video_info", fake_video_info)
    monkeypatch.setattr(Client, "_threaded_comments", fake_threaded)
    monkeypatch.setattr(Client, "danmaku", lambda self, cid, dur: [])
    monkeypatch.setattr(time, "sleep", lambda _: None)

    report = collect(_make_args(tmp_path, discovery=[str(discovery)]))
    assert (11, "400374020") in calls
    assert (12, "50544163") in calls
    assert (1, "117700256864477") in calls
    assert all(oid != "999000111222" for _, oid in calls)

    # 视频动态与视频页共享 rpid=325563529216，只能出现一次（在 video 组，不在 dynamic 组重复）
    all_rpids = [item["id"] for g in report["groups"] for item in g["items"]]
    assert all_rpids.count("325563529216") == 1
    assert "307932593409" in all_rpids
    assert "5054416301" in all_rpids

    # 未知类型动态被保留为 pending，不标记完成
    pending = list_pending_targets(tmp_path / "state.json")
    assert [p["id"] for p in pending] == ["999000111222"]
    assert "未知评论类型" in pending[0]["reason"]


def test_browser_ingest_handles_normal_blocked_partial_and_repeat_runs(tmp_path: Path):
    """验证浏览器补查：正常入 seen、受限停止保待查、部分可见记证据不静默漏掉、重复运行零重复。"""
    # 预先写入视频页已读 1 条评论，验证视频动态跨入口去重
    state_path = tmp_path / "state.json"
    save_state(
        state_path,
        {
            "version": 1,
            "videos": {
                "BV1hV1yz3E29": {"bvid": "BV1hV1yz3E29", "title": "Laplace 1.0", "reply": 4, "fetch_failed": True}
            },
            "dynamics": {
                "1221221586383667204": {"dynamic_id": "1221221586383667204", "fetch_failed": True},
                "1276143828580958226": {"dynamic_id": "1276143828580958226", "fetch_failed": True},
                "1211864656556064769": {"dynamic_id": "1211864656556064769", "fetch_failed": True},
            },
            "seen": {"video:325537827376": int(time.time())},
            "updated_ts": 0,
        },
    )

    browser_json = tmp_path / "browser_out.json"
    browser_json.write_text(
        json.dumps(
            {
                "targets": [
                    {
                        # 1) 部分可见：页面报 10 条，实际可见 2 条（1 主楼 + 1 楼中楼）
                        "target": "video",
                        "id": "BV1hV1yz3E29",
                        "title": "Laplace 1.0",
                        "status": "ok",
                        "reported_reply": 10,
                        "reported_danmaku": 0,
                        "threads": [
                            {
                                "rpid": "325563529216",
                                "user": "各种新人",
                                "ctime": 1796001098,
                                "like": 2,
                                "msg": "希望按 box 配队",
                                "subs": [
                                    {"rpid": "325566072400", "user": "各种新人", "ctime": 1796003775, "msg": "先做术冠"}
                                ],
                            }
                        ],
                    },
                    {
                        # 2) 正常完整：图文动态 type=11，1/1 条可见
                        "target": "dynamic",
                        "id": "1221221586383667204",
                        "title": "枪阶戴冠战攻略已更新",
                        "dynamic_type": "DYNAMIC_TYPE_DRAW",
                        "comment_type": 11,
                        "comment_id_str": "400374020",
                        "status": "ok",
                        "reported_reply": 1,
                        "threads": [
                            {"rpid": "307932593409", "user": "怪杰好球男", "ctime": 1785231612, "msg": "群体无敌查不了"}
                        ],
                    },
                    {
                        # 3) 视频动态：复用了视频已读 rpid=325537827376，不得重复产出
                        "target": "dynamic",
                        "id": "1276143828580958226",
                        "title": "投稿视频：Laplace 1.0",
                        "dynamic_type": "DYNAMIC_TYPE_AV",
                        "comment_type": 1,
                        "comment_id_str": "117700256864477",
                        "status": "ok",
                        "reported_reply": 1,
                        "threads": [
                            {"rpid": "325537827376", "user": "白台山", "ctime": 1795964636, "msg": "自动同步很实用"}
                        ],
                    },
                    {
                        # 4) 遇验证码/平台限流：停止且不写 seen，保留 fetch_failed
                        "target": "dynamic",
                        "id": "1211864656556064769",
                        "title": "v0.4.1 更新日志",
                        "dynamic_type": "DYNAMIC_TYPE_ARTICLE",
                        "comment_type": 12,
                        "comment_id_str": "50281631",
                        "status": "blocked",
                        "reason": "触发人机验证码，已停止该目标",
                        "threads": [{"rpid": "888888", "user": "不应写入", "ctime": 1796000000, "msg": "不应写入"}],
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    first = ingest_browser_results(_make_args(tmp_path, ingest_browser=str(browser_json)))
    st = load_state(state_path)

    # 1) 部分可见：实际读到的写入 seen，但仍保留 fetch_failed=True + pending_reason 防止静默漏掉
    assert "video:325563529216" in st["seen"]
    assert "video:325563529216:325566072400" in st["seen"]
    assert st["videos"]["BV1hV1yz3E29"]["fetch_failed"] is True
    assert "实际可见 2 条" in st["videos"]["BV1hV1yz3E29"]["pending_reason"]

    # 2) 正常完整：写入 seen 且清除 fetch_failed
    assert "dynamic:307932593409" in st["seen"]
    assert "fetch_failed" not in st["dynamics"]["1221221586383667204"]

    # 3) 视频动态复用 video seen，不重复产出
    assert all(g.get("dynamic_id") != "1276143828580958226" for g in first["groups"])
    assert "fetch_failed" not in st["dynamics"]["1276143828580958226"]

    # 4) 受限目标不写入 seen，保留在 pending
    assert "dynamic:888888" not in st["seen"]
    assert st["dynamics"]["1211864656556064769"]["fetch_failed"] is True
    pending_ids = {p["id"] for p in list_pending_targets(state_path)}
    assert pending_ids == {"BV1hV1yz3E29", "1211864656556064769"}

    # 5) 重复运行同一份补查结果：零新增，不重复归档
    second = ingest_browser_results(_make_args(tmp_path, ingest_browser=str(browser_json)))
    assert second["groups"] == []
