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
        assert cor and all(r["推荐等级"] == "100★★★" or "解放戦" in r["关卡（日文）"] for r in cor)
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
