"""R6.7 配队预算（ADR-040）：结果包检索、过期判断、难关判定、白名单规则与发布命令。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.calc import farm_plans
from server.gamedata.model import Quest

ROOT = Path(__file__).resolve().parents[1]
CN_DB = ROOT / "server" / "data" / "gamedata_CN.sqlite"


def _pack(tmp_path: Path) -> Path:
    path = farm_plans.plans_path("CN", tmp_path)
    conn = farm_plans._connect(path)
    conn.execute("INSERT INTO quest VALUES (1,3,'甲','有解',5,1.4,'2026-11-29T00:00:00+00:00','fp')")
    conn.execute("INSERT INTO quest VALUES (2,1,'乙','无解',5,0.55,'2026-11-29T00:00:00+00:00','fp')")
    for rank, members in ((1, [100, 504500, 504500]), (2, [200, 604200, 604200]), (3, [300, 504500, 500800])):
        conn.execute(
            "INSERT INTO plan VALUES (1,?,?,?,20,'[]',?)",
            (rank, members[0], json.dumps(members), json.dumps({"配法": f"方案{rank}"}, ensure_ascii=False)),
        )
    conn.commit()
    conn.close()
    farm_plans._cache.clear()
    return path


def test_lookup_filters_by_designated_servant(tmp_path):
    _pack(tmp_path)
    res = farm_plans.lookup("CN", 1, root=tmp_path)
    assert [p["配法"] for p in res["编队"]] == ["方案1", "方案2", "方案3"]
    only = farm_plans.lookup("CN", 1, must_use={504500}, limit=5, root=tmp_path)
    assert [p["配法"] for p in only["编队"]] == ["方案1", "方案3"]  # 指定辅助 = 在已算方案中过滤
    none = farm_plans.lookup("CN", 2, root=tmp_path)
    assert none["状态"] == "无解" and none["最高比值"] == pytest.approx(0.55)
    assert farm_plans.lookup("CN", 999, root=tmp_path) is None  # 未预算


def test_hard_quest_detection():
    def q(name, lv, qtype="free", war=""):
        return Quest(1, name, name, qtype, 1, war, "", lv, (1,), (1,), 0, 0, 40, "ap", "repeatLast")

    assert farm_plans.is_hard_quest(q("常夏の休暇", "90++"))
    assert farm_plans.is_hard_quest(q("某关", "100", "event", "冠位戴冠战 弓兵"))
    assert not farm_plans.is_hard_quest(q("屋敷跡", "90"))


@pytest.mark.skipif(not CN_DB.exists(), reason="未构建本地事实库")
def test_whitelist_skips_disabled_rules():
    """缺陷类别：编队限制尚未模拟的冠位戴冠战被纳入预算，产出不可信的结果。"""
    from server.gamedata.store import FactStore

    st = FactStore(CN_DB)
    try:
        ids = farm_plans.whitelist_quests(st)
        assert ids
        assert not any("冠位戴冠" in (st.quest(i).war_name or "") for i in ids)
    finally:
        st.close()


def test_publish_uploads_then_renames_atomically(tmp_path, monkeypatch):
    path = _pack(tmp_path)
    monkeypatch.setattr(farm_plans, "plans_path", lambda region, root=None: path)
    calls = []
    monkeypatch.setattr(farm_plans.subprocess, "run", lambda cmd, check: calls.append(cmd))
    farm_plans.publish("CN", "prod", "/opt/laplace/server/data")
    assert (
        calls[0][:2] == ["scp", "-q"]
        and calls[0][-1] == "prod:/opt/laplace/server/data/.farm_plans_CN.sqlite.uploading"
    )
    assert calls[1] == [
        "ssh",
        "prod",
        "mv -f /opt/laplace/server/data/.farm_plans_CN.sqlite.uploading /opt/laplace/server/data/farm_plans_CN.sqlite",
    ]
