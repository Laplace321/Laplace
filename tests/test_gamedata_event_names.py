"""活动名称与简称解析（ADR-040）：玩家用活动名 / 简称而非关卡名提问。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.gamedata.event_names import normalize
from server.gamedata.mooncell import parse_event_page

ROOT = Path(__file__).resolve().parents[1]
CN_DB = ROOT / "server" / "data" / "gamedata_CN.sqlite"


def test_normalize_handles_halfwidth_dots_and_brackets():
    """缺陷类别：日服原名用半角「･」，与 Mooncell 的「・」对不上。"""
    assert normalize("ファイナル･ハロウィン2025 ～パンプキン～") == normalize(
        "ファイナル・ハロウィン2025\n～パンプキン～"
    )
    assert normalize("ＦＡ") == "fa"


def test_parse_event_page_template():
    text = "{{活动信息\n|类型=Event\n|名称cn=终结·万圣节2026\n|名称ha=终结·万圣节2025\n|名称jp=ファイナル・ハロウィン2025\n|快捷方式=\n|开始时间jp=2025-10-22 20:00\n}}\n==关卡=="
    fields = parse_event_page(text)
    assert fields["名称cn"] == "终结·万圣节2026" and fields["名称jp"] == "ファイナル・ハロウィン2025"
    assert "快捷方式" not in fields  # 空值不记


@pytest.fixture(scope="module")
def ctx():
    if not CN_DB.exists():
        pytest.skip("未构建本地事实库")
    from server.gamedata.runtime import get_query_context

    c = get_query_context()
    if c.stores["CN"].snapshot().get("parser_version", "") < "2026.11.29-r6h":
        pytest.skip("本地事实库需按 r6h 重建")
    return c


@pytest.mark.parametrize(
    ("text", "event_id"),
    [("泳装四期", 80254), ("Summer4", 80254), ("FA", 80102), ("万圣节2025", 80580), ("GUNMA", 80639)],
)
def test_aliases_resolve(ctx, text, event_id):
    from server.gamedata.event_names import resolve_event

    ev, _ = resolve_event(ctx.stores["CN"], text, jp_store=ctx.stores["JP"])
    assert ev is not None and ev.event_id == event_id


def test_generic_name_asks_and_rerun_is_same_series(ctx):
    from server.gamedata.event_names import resolve_event

    ev, others = resolve_event(ctx.stores["CN"], "南瓜", jp_store=ctx.stores["JP"])
    assert ev is None and len(others) >= 3  # 多个不同活动：追问
    ev, others = resolve_event(ctx.stores["CN"], "唠唠叨叨邪马台国", jp_store=ctx.stores["JP"])
    assert ev is not None and not others  # 首次开放与复刻（轻量版）视为同一活动


def test_final_quest_is_highest_level_non_raid(ctx):
    from server.gamedata.event_names import farming_quests, resolve_event

    ev, _ = resolve_event(ctx.stores["CN"], "万圣节2025", jp_store=ctx.stores["JP"])
    quests = farming_quests([ctx.stores["CN"], ctx.stores["JP"]], ev)
    assert quests[0].recommend_lv == "90++"
    assert all("raid" not in q.flags for q in quests)
