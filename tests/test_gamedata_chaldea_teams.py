"""ADR-042 Chaldea 共享队伍：入库校验与去重、数据包检索、收集范围（最终本）、名称兜底。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.gamedata import chaldea_teams as ct
from server.gamedata.share_link import encode_share_data

ROOT = Path(__file__).resolve().parents[1]
JP_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"


def _link(quest_id: int, svts=(100100, 504500, 504500)) -> str:
    data = {
        "quest": {"id": quest_id, "phase": 1},
        "team": {
            "mysticCode": {"mysticCodeId": 20, "level": 10},
            "onFieldSvts": [{"svtId": s, "ceId": 9400340 if i == 0 else None} for i, s in enumerate(svts)],
            "backupSvts": [],
        },
        "actions": [],
    }
    return "https://chaldea.center/laplace/share?data=" + encode_share_data(data)


def test_add_validates_quest_and_dedupes(tmp_path):
    ok, msg = ct.add(_link(1), quest_id=1, phase=1, team_no=7, likes=3, raw=tmp_path)
    assert ok, msg
    ok, msg = ct.add(_link(1), quest_id=1, phase=1, team_no=7, raw=tmp_path)
    assert not ok and "已收集" in msg  # 同一队伍编号不重复入库
    ok, msg = ct.add(_link(2), quest_id=1, phase=1, team_no=8, raw=tmp_path)
    assert not ok and "不一致" in msg  # 分享数据的关卡与目标关卡不一致
    ok, msg = ct.add("Gnot-valid", quest_id=1, phase=1, team_no=9, raw=tmp_path)
    assert not ok and "无法解析" in msg
    rec = json.loads((tmp_path / "1.jsonl").read_text(encoding="utf-8"))
    assert rec["likes"] == 3 and rec["source"] == "Chaldea 共享队伍"
    assert not {"name", "userId", "uploader"} & set(rec)  # 不含上传者信息


def test_build_and_lookup_filter_by_member(tmp_path, monkeypatch):
    raw = tmp_path / "raw"
    ct.add(_link(1), quest_id=1, phase=1, team_no=1, likes=5, raw=raw)
    ct.add(_link(1, (300400, 604200, 604200)), quest_id=1, phase=1, team_no=2, likes=9, raw=raw)
    monkeypatch.setattr(ct, "RAW", raw)
    pkg = tmp_path / "shared_teams.sqlite"
    assert ct.build(pkg) == {"teams": 2, "quests": 1}
    ct._cache.clear()
    assert {t["team_no"] for t in ct.lookup(1, package=pkg)} == {1, 2}
    assert [t["team_no"] for t in ct.lookup(1, must_use={504500}, package=pkg)] == [1]
    assert ct.lookup(99, package=pkg) == []


@pytest.mark.skipif(not JP_DB.exists(), reason="未构建本地事实库")
def test_targets_use_final_quests_for_events_and_coronation():
    """Laplace 2026-11-29：最终本 = 除高难、讨伐本外等级最高；冠位戴冠战同样取每个职阶的最终本（100★★★）。"""
    from server.gamedata.store import FactStore

    st = FactStore(JP_DB)
    try:
        rows = ct.targets(st)
        cor = [r for r in rows if r["类别"] == "冠位戴冠战"]
        assert cor and all(r["推荐等级"] == "100★★★" for r in cor)
        # Laplace 2026-11-29：每个职阶只有一个关卡（Extra 职阶 2 个）；限时版与常驻版是同一关卡，不重复收集
        per_war: dict[str, int] = {}
        for r in cor:
            per_war[r["活动"]] = per_war.get(r["活动"], 0) + 1
        assert all(n <= 2 for n in per_war.values())
        assert len({(r["活动"], r["关卡（日文）"]) for r in cor}) == len(cor)
        sab = [r for r in cor if r["关卡ID"] in (94145407, 94145437)]
        assert len(sab) == 1 and sab[0]["关卡ID"] == 94145437 and sab[0]["同关卡其他ID"] == [94145407]
        assert ct.same_quest_ids([st], st.quest(94145407)) == [94145407, 94145437]
        events = [r for r in rows if r["类别"] == "活动最终本"]
        assert any(r["关卡ID"] == 94161108 for r in events)
        assert not any("最大ダメージ" in r["关卡（日文）"] for r in events)  # 伤害挑战不是周回本
    finally:
        st.close()


def test_level_order_star_above_plus():
    from server.gamedata.event_names import _lv_key

    assert _lv_key("100★★★") > _lv_key("100+++") > _lv_key("100") > _lv_key("90++")


def test_add_decodes_url_encoded_padding(tmp_path):
    """缺陷类别：Chaldea 复制的链接把 base64 填充「=」编码为 %3D，未做 URL 解码导致解析失败（批量收集时发现）。"""
    from urllib.parse import quote

    raw_link = _link(5)
    data = raw_link.split("data=", 1)[1]
    padded = data + "=" * (-len(data[1:]) % 4)  # 补齐 base64 填充
    link = f"https://chaldea.center/laplace/share?data={quote(padded, safe='')}&questId=5&phase=1&enemyHash=1_0_x"
    assert "%3D" in link or padded == data
    ok, msg = ct.add(link, quest_id=5, phase=1, team_no=1, raw=tmp_path)
    assert ok, msg
    ok, msg = ct.add(link.replace("questId=5", "questId=6"), quest_id=5, phase=1, team_no=2, raw=tmp_path)
    assert not ok and "链接中的关卡" in msg
    ok, msg = ct.add(link.replace("phase=1", "phase=3"), quest_id=5, phase=1, team_no=3, raw=tmp_path)
    assert not ok and "链接中的阶段" in msg


def test_lookup_merges_same_quest_ids(tmp_path, monkeypatch):
    """同一关卡的限时版 / 常驻版 ID 共享队伍合并，按分享内容去重。"""
    import sqlite3

    pkg = tmp_path / "teams.sqlite"
    conn = sqlite3.connect(pkg)
    conn.executescript(ct._SCHEMA)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(team)")]
    base = dict.fromkeys(cols)
    rows = [
        {**base, "quest_id": 1, "team_no": 10, "likes": 5, "members": "[1]", "ce_ids": "[]", "share_data": "A"},
        {**base, "quest_id": 2, "team_no": 11, "likes": 3, "members": "[1]", "ce_ids": "[]", "share_data": "A"},
        {**base, "quest_id": 2, "team_no": 12, "likes": 1, "members": "[2]", "ce_ids": "[]", "share_data": "B"},
    ]
    for r in rows:
        conn.execute(f"INSERT INTO team ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [r[c] for c in cols])
    conn.commit()
    conn.close()
    ct._open.cache_clear() if hasattr(ct._open, "cache_clear") else None
    assert len(ct.lookup(1, package=pkg)) == 1
    merged = ct.lookup([1, 2], package=pkg)
    assert sorted(t["share_data"] for t in merged) == ["A", "B"]


def test_fetch_quest_drops_uploader_and_dedupes(tmp_path, monkeypatch):
    """接口收集：只保留队伍本身（不落盘上传者信息），按点赞取前 N，与已收队伍按分享内容去重。"""
    good = {"quest": {"id": 1}}
    monkeypatch.setattr(ct, "decode_share_link", lambda data: good)

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "data": [
                    {"id": 11, "up": 3, "down": 0, "data": "A", "user_id": 9, "username": "someone"},
                    {"id": 12, "up": 9, "down": 1, "data": "B", "user_id": 9, "username": "someone"},
                    {"id": 13, "up": 1, "down": 0, "data": "C", "user_id": 9, "username": "someone"},
                ]
            }

    class Session:
        def get(self, url, params=None, headers=None, timeout=None):
            assert headers["User-Agent"].startswith("LaplaceBot")
            return Resp()

    ct.add("A", quest_id=1, phase=1, team_no=1, raw=tmp_path)  # 界面收集过的同一队伍
    res = ct.fetch_quest(1, 1, limit=2, session=Session(), raw=tmp_path)
    assert res["新增"] == 1 and res["已有"] == 1
    text = (tmp_path / "1.jsonl").read_text(encoding="utf-8")
    assert "someone" not in text and "user_id" not in text
    recs = ct.load_records(tmp_path)
    assert {r["share_data"] for r in recs} == {"A", "B"}
