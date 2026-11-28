"""昵称来源与匹配（L1 Mooncell 页面昵称、L2 手工昵称、查找归一化）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.gamedata.ingest import IngestResult, add_manual_aliases
from server.gamedata.model import Entity
from server.gamedata.mooncell import parse_page_nicknames
from server.gamedata.store import FactStore, normalize_alias

ROOT = Path(__file__).resolve().parents[1]
ALIASES = json.loads((ROOT / "server" / "config" / "entity_aliases.json").read_text(encoding="utf-8"))
CN_DB = ROOT / "server" / "data" / "gamedata_CN.sqlite"


def test_parse_page_nicknames():
    text = "{{从者\n|序号=118\n|昵称=拉二（拉美西斯二世），法老王，太阳王\n|职阶=Rider\n}}"
    no, nicks = parse_page_nicknames(text)
    assert no == 118
    assert nicks == ["拉二（拉美西斯二世）", "拉二", "法老王", "太阳王"]
    assert parse_page_nicknames("|序号=1\n|昵称=\n") == (1, [])


def test_normalize_alias_ignores_case_width_and_punct():
    assert normalize_alias("ＣＢＡ") == normalize_alias("cba") == normalize_alias("C B A")
    assert normalize_alias("阿尔托莉雅·卡斯特") == normalize_alias("阿尔托莉雅卡斯特")


def test_manual_aliases_map_by_collection_no():
    result = IngestResult()
    result.entities += [
        Entity(9400480, 48, "黒の聖杯", "黑之圣杯", "", 4, kind="ce"),
        Entity(503900, 215, "スカサハ＝スカディ", "斯卡哈·斯卡蒂", "caster", 5),
    ]
    missing = add_manual_aliases(result, {"ce": {"黑杯": 48}, "servant": {"CBA": 215, "不存在": 9999}})
    assert (9400480, "黑杯", "manual") in result.aliases
    assert (503900, "CBA", "manual") in result.aliases
    assert missing == ["servant:不存在→9999"]


def test_manual_alias_config_has_no_duplicates_across_kinds():
    """缺陷类别：同一昵称在从者与礼装中各指一个（会造成无法预期的命中）。"""
    assert not set(ALIASES["servant"]) & set(ALIASES["ce"])


@pytest.mark.skipif(not CN_DB.exists(), reason="未构建本地事实库")
def test_real_aliases_resolve():
    st = FactStore(CN_DB)
    try:
        if st.snapshot().get("parser_version", "") < "2026.11.29-r6e":
            pytest.skip("本地事实库尚未按新昵称来源重建")
        assert [e.collection_no for e in st.entities_by_alias("黑杯")] == [48]
        assert [e.collection_no for e in st.entities_by_alias("ＣＢＡ")] == [215]
        assert st.entities_by_alias("狂贞")  # 来自 Mooncell 从者页面「昵称」字段
        sources = dict(st._conn.execute("SELECT source, COUNT(*) FROM entity_alias GROUP BY source").fetchall())
        assert sources.get("manual", 0) > 0 and sources.get("mooncell", 0) > 900
    finally:
        st.close()


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeMooncell:
    """分类成员 2 页 → 修订号 → 正文；记录请求以断言增量下载。"""

    def __init__(self, revids):
        self.revids = revids
        self.headers = {}
        self.content_requests = 0

    def get(self, url, params=None, timeout=None):
        if params.get("list") == "categorymembers":
            return _Resp({"query": {"categorymembers": [{"title": t} for t in self.revids]}})
        if params.get("rvprop") == "ids":
            titles = params["titles"].split("|")
            return _Resp({"query": {"pages": [{"title": t, "revisions": [{"revid": self.revids[t]}]} for t in titles]}})
        self.content_requests += 1
        pages = []
        for rid in params["revids"].split("|"):
            title = next(t for t, r in self.revids.items() if str(r) == rid)
            no = 1 if title == "甲" else 2
            text = f"|序号={no}\n|昵称=昵称{no}\n"
            pages.append({"title": title, "revisions": [{"revid": int(rid), "slots": {"main": {"content": text}}}]})
        return _Resp({"query": {"pages": pages}})


def test_page_nickname_sync_is_incremental(tmp_path):
    from server.gamedata.mooncell import fetch_servant_page_nicknames, load_mooncell_names

    fake = _FakeMooncell({"甲": 10, "乙": 20})
    assert fetch_servant_page_nicknames(tmp_path, session=fake) is True
    assert fake.content_requests == 1
    assert fetch_servant_page_nicknames(tmp_path, session=fake) is False  # 修订号未变：不下载正文
    assert fake.content_requests == 1
    fake.revids["乙"] = 21
    assert fetch_servant_page_nicknames(tmp_path, session=fake) is True
    assert fake.content_requests == 2
    assert load_mooncell_names(tmp_path).aliases["servant"] == {1: ["昵称1"], 2: ["昵称2"]}
