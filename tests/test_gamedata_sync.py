"""server/gamedata R4：定时同步（诊断、告警、状态、锁）与 Mooncell 中文名同步。"""

from __future__ import annotations

import fcntl
import json

import pytest

from server.gamedata.ingest import ingest_equips, ingest_servants
from server.gamedata.mooncell import (
    MooncellNames,
    fetch_mooncell_names,
    load_mooncell_names,
    parse_data_page,
    records_to_names,
)
from server.gamedata.sync import evaluate, run_sync

# ── 诊断 ────────────────────────────────────────────────────

BASE = {
    "servants": 475,
    "craft_essences": 2721,
    "quests": 16080,
    "quest_phases_with_detail": 1206,
    "missing_trigger_skills": [4],
    "unknown_targets": {},
    "unmatchable_effects": [],
    "missing_quest_phases": [],
}


def test_evaluate_clean_build_has_no_issues():
    assert evaluate("JP", BASE, dict(BASE)) == []
    assert evaluate("JP", None, dict(BASE)) == []  # 首次构建没有基线


def test_evaluate_flags_drops_and_new_anomalies():
    new = {
        **BASE,
        "servants": 300,
        "missing_trigger_skills": [4, 99],
        "unknown_targets": {"ptNew": 2},
        "unmatchable_effects": ["x"],
        "missing_quest_phases": [[1, 1]],
        "mooncell_error": "HTTPError: 503",
    }
    messages = [i.message for i in evaluate("JP", BASE, new)]
    assert any("servants 从 475 降到 300" in m for m in messages)
    assert any("[99]" in m for m in messages)
    assert any("ptNew" in m for m in messages)
    assert any("无法匹配" in m for m in messages)
    assert any("1 个关卡阶段" in m for m in messages)
    assert any("Mooncell" in m for m in messages)
    assert evaluate("JP", BASE, {**BASE, "servants": 470}) == []  # 2% 以内的波动不告警


# ── 同步流程 ────────────────────────────────────────────────


class _Recorder:
    def __init__(self):
        self.sent = []

    def __call__(self, level, title, message, key):
        self.sent.append((level, title, message))


def _run(tmp_path, build, notify, **kw):
    return run_sync(
        ["JP"],
        build=build,
        notify=notify,
        baseline=lambda region: BASE,
        status_path=tmp_path / "status.json",
        lock_path=tmp_path / "sync.lock",
        **kw,
    )


def test_updated_unchanged_failed_and_recovery(tmp_path):
    notify = _Recorder()
    status = _run(tmp_path, lambda r, fetch, force: {**BASE, "facts": 1}, notify)
    assert status["regions"]["JP"]["result"] == "updated" and notify.sent == []
    updated_at = status["regions"]["JP"]["last_updated_at"]

    status = _run(tmp_path, lambda r, fetch, force: None, notify)
    assert status["regions"]["JP"]["result"] == "unchanged"
    assert status["regions"]["JP"]["last_updated_at"] == updated_at  # 无变化时保留上次更新时间

    def boom(region, fetch, force):
        raise ConnectionError("atlas down")

    status = _run(tmp_path, boom, notify)
    assert status["regions"]["JP"]["result"] == "failed"
    assert notify.sent[-1][0] == "CRITICAL" and "atlas down" in notify.sent[-1][2]
    assert json.loads((tmp_path / "status.json").read_text())["regions"]["JP"]["result"] == "failed"

    _run(tmp_path, lambda r, fetch, force: None, notify)
    assert notify.sent[-1][0] == "RECOVERY"


def test_warning_alert_lists_issues(tmp_path):
    notify = _Recorder()
    _run(tmp_path, lambda r, fetch, force: {**BASE, "unknown_targets": {"ptNew": 1}}, notify)
    [(level, title, message)] = notify.sent
    assert level == "WARNING" and "ptNew" in message and "JP" in title


def test_no_alert_flag_only_writes_status(tmp_path):
    notify = _Recorder()
    _run(tmp_path, lambda r, fetch, force: {**BASE, "unknown_targets": {"x": 1}}, notify, alert=False)
    assert notify.sent == [] and (tmp_path / "status.json").exists()


def test_concurrent_run_is_skipped(tmp_path):
    lock = tmp_path / "sync.lock"
    with open(lock, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = _run(tmp_path, lambda r, fetch, force: pytest.fail("不应构建"), _Recorder())
    assert status["locked"] is True and status["regions"] == {}


# ── Mooncell ────────────────────────────────────────────────

SERVANT_PAGE = """id=487
name_cn=炸药利休
name_jp=ダイナマイト利休
name_other=水千利休&水利休＆水驹姬

id=2
name_cn=阿尔托莉雅·潘德拉贡
name_other=呆毛&蓝呆
"""
CE_PAGE = """id=2721
name=坂の上の魔女
name_other=

id=34
name=万华镜
name_other=
"""


def test_parse_data_page_and_names():
    records = parse_data_page(SERVANT_PAGE)
    assert [r["id"] for r in records] == ["487", "2"]
    names, aliases = records_to_names("servant", records)
    assert names == {487: "炸药利休", 2: "阿尔托莉雅·潘德拉贡"}
    assert aliases[487] == ["水千利休", "水利休", "水驹姬"]
    ce_names, _ = records_to_names("ce", parse_data_page(CE_PAGE))
    assert ce_names == {34: "万华镜"}  # 未翻译（含假名）的名称不作为中文名


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _MooncellSession:
    def __init__(self):
        self.headers = {}
        self.content_requests = 0
        self.revids = {"英灵图鉴/数据": 100, "礼装图鉴/数据": 200}

    def get(self, url, params=None, timeout=None):
        if "revids" in params:
            self.content_requests += 1
            body = SERVANT_PAGE if params["revids"] == self.revids["英灵图鉴/数据"] else CE_PAGE
            return _Resp({"query": {"pages": [{"revisions": [{"slots": {"main": {"content": body}}}]}]}})
        pages = [
            {"title": t, "pageid": i, "revisions": [{"revid": r, "timestamp": "2026-11-28T00:00:00Z"}]}
            for i, (t, r) in enumerate(self.revids.items())
        ]
        rights = {
            "text": "知识共享署名-非商业性使用-相同方式共享",
            "url": "https://creativecommons.org/licenses/by-nc-sa/4.0/",
        }
        return _Resp({"query": {"pages": pages, "rightsinfo": rights}})


def test_fetch_mooncell_uses_revision_cache(tmp_path):
    session = _MooncellSession()
    assert fetch_mooncell_names(tmp_path, session=session) == {"servant": True, "ce": True}
    assert session.content_requests == 2
    assert fetch_mooncell_names(tmp_path, session=session) == {"servant": False, "ce": False}
    assert session.content_requests == 2  # 修订号未变不下载正文
    session.revids["礼装图鉴/数据"] = 201
    assert fetch_mooncell_names(tmp_path, session=session) == {"servant": False, "ce": True}
    cached = json.loads((tmp_path / "mooncell" / "ce.json").read_text())
    assert cached["revid"] == 201 and "by-nc-sa" in cached["license_url"]
    loaded = load_mooncell_names(tmp_path)
    assert loaded.names["servant"][2] == "阿尔托莉雅·潘德拉贡" and loaded.revisions == {"servant": 100, "ce": 201}


def test_name_priority_and_aliases():
    mooncell = MooncellNames(
        names={"servant": {1: "月之名", 2: "月之名2"}, "ce": {34: "万华镜"}},
        aliases={"servant": {2: ["呆毛"]}},
    )
    servants = [
        {"id": 10, "collectionNo": 1, "type": "normal", "name": "A", "originalName": "甲", "className": "saber"},
        {"id": 20, "collectionNo": 2, "type": "normal", "name": "B", "originalName": "乙", "className": "saber"},
        {"id": 30, "collectionNo": 3, "type": "normal", "name": "C", "originalName": "丙", "className": "saber"},
    ]
    data = ingest_servants(servants, {"丙": "映射名"}, cn_names_by_id={10: "国服名"}, mooncell=mooncell)
    ingest_equips(
        [{"id": 9, "collectionNo": 34, "type": "servantEquip", "name": "K", "skills": []}],
        mooncell=mooncell,
        result=data,
    )
    assert [e.name_cn for e in data.entities] == ["国服名", "月之名2", "映射名", "万华镜"]
    assert data.aliases == [(20, "呆毛", "mooncell")]


def test_shared_mooncell_update_is_applied_by_each_region(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from server.gamedata import builder
    from server.gamedata.mooncell import mooncell_cache_paths

    class RebuildStarted(Exception):
        pass

    monkeypatch.setattr(builder, "RAW_DIR", tmp_path)
    monkeypatch.setattr(builder, "CATALOG_INPUTS", ())
    _, _, nickname_cache, _ = mooncell_cache_paths(tmp_path)
    nickname_cache.parent.mkdir()
    nickname_cache.write_text('{"pages":{}}', encoding="utf-8")
    old_fingerprint = builder.catalog_fingerprint()
    applied = {"CN": old_fingerprint, "JP": old_fingerprint}
    rebuilds = []

    def fetch_nicknames(*args, **kwargs):
        if "新昵称" in nickname_cache.read_text(encoding="utf-8"):
            return False
        nickname_cache.write_text('{"pages":{"新从者":{"no":999,"nicknames":["新昵称"]}}}', encoding="utf-8")
        return True

    def load_for_rebuild(region, root):
        rebuilds.append(region)
        applied[region] = builder.catalog_fingerprint()
        raise RebuildStarted

    monkeypatch.setattr(builder, "_trigger_types", lambda: [])
    meta = SimpleNamespace(info_hash="same", data_ver=1)
    monkeypatch.setattr(builder, "fetch_snapshot", lambda *args, **kwargs: (meta, False))
    monkeypatch.setattr(builder, "fetch_mooncell_names", lambda *args, **kwargs: {})
    monkeypatch.setattr(builder, "fetch_servant_page_nicknames", fetch_nicknames)
    monkeypatch.setattr(builder, "fetch_event_pages", lambda *args, **kwargs: False)
    monkeypatch.setattr(builder, "_build_quests", lambda *args: ([], 0, []))
    monkeypatch.setattr(builder, "built_parser_version", lambda region: builder.PARSER_VERSION)
    monkeypatch.setattr(builder, "built_fingerprint", applied.get)
    monkeypatch.setattr(builder, "load_snapshot", load_for_rebuild)

    for region in ("CN", "JP"):
        with pytest.raises(RebuildStarted):
            builder.build_region(region, fetch=True, force=False)

    assert rebuilds == ["CN", "JP"]
    for region in ("CN", "JP"):
        assert builder.build_region(region, fetch=True, force=False) is None
