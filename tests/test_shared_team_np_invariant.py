"""全量不变量：Chaldea 共享队伍都是真实通关记录，首回合开宝具不应「NP 不足」（AGENTS.md §16 / §17）。

逐支重放已收录的共享队伍，统计第一次出卡时最先开的宝具 NP 不足 99% 的数量，不得超过棘轮基线。
本地未构建事实库或共享队伍数据包时跳过。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from server.gamedata.share_link import _Names, _share_first_turn_np, decode_share_link, parse_share_team

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"
PACKAGE = ROOT / "server" / "data" / "shared_teams.sqlite"
BASELINE = json.loads((ROOT / "tests" / "fixtures" / "shared_team_np_baseline.json").read_text(encoding="utf-8"))


@pytest.mark.skipif(not (REAL_DB.exists() and PACKAGE.exists()), reason="未构建本地事实库或共享队伍数据包")
def test_shared_teams_first_np_not_short():
    from server.gamedata.runtime import get_query_context

    ctx = get_query_context()
    if ctx is None or "JP" not in ctx.stores:
        pytest.skip("查询上下文不可用")
    store = ctx.stores["JP"]
    names = _Names(store, ctx.namings["JP"], [])
    conn = sqlite3.connect(f"file:{PACKAGE}?mode=ro", uri=True)
    short = []
    try:
        for team_no, data in conn.execute("SELECT team_no, share_data FROM team"):
            rows = _share_first_turn_np(parse_share_team(decode_share_link(data)), store, names) or []
            short += [(team_no, r["从者"], r["NP"]) for r in rows if r.get("本回合宝具", "").startswith("不足 99%")]
    finally:
        conn.close()
    assert len(short) <= BASELINE["first_turn_short"], short
