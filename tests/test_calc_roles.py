"""R6.5 指定打手 / 辅助（ADR-040）：数据驱动的角色判定、辅助评分与候选。"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CN_DB = ROOT / "server" / "data" / "gamedata_CN.sqlite"
JP_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"

pytestmark = pytest.mark.skipif(not (CN_DB.exists() and JP_DB.exists()), reason="未构建本地事实库")


@pytest.fixture(scope="module")
def ctx():
    from server.gamedata.runtime import get_query_context

    return get_query_context()


def test_support_scores_follow_card_colors(ctx):
    """缺陷类别：卡色限定的增益被当作全卡色（各卡色评分相同）。"""
    from server.calc.roles import profiles

    p = profiles(ctx.stores["CN"])
    castoria, koyan, skadi = p[504500], p[604200], p[503900]
    assert castoria.support_score("1") > castoria.support_score("2")  # 术呆偏蓝卡
    assert koyan.support_score("2") > koyan.support_score("1")  # 光之高扬斯卡娅偏红卡
    assert skadi.support_score("3") > skadi.support_score("2")  # 斯卡蒂偏绿卡


def test_dual_role_servant_is_profiled_as_both(ctx):
    from server.calc.roles import SUPPORT_MIN_SCORE, profiles

    lucy = profiles(ctx.stores["CN"])[705000]  # 娄希：全体宝具打手，技能 3 也给队友充能
    assert lucy.is_attacker and lucy.aoe and lucy.np_card == "3"
    assert max(lucy.support.values()) >= SUPPORT_MIN_SCORE


def test_designated_support_finds_attackers(ctx):
    from server.calc.farm_view import farm_recommend_view

    v = farm_recommend_view(
        ctx.stores["CN"],
        ctx.namings["CN"],
        quest="月球购物",
        must_use=["术呆"],
        enemy_store=ctx.stores["JP"],
        sources=["现场模拟"],
    )
    assert v["推荐编队"], v["结论"]
    for plan in v["推荐编队"]:
        assert any("阿尔托莉雅·卡斯特" in x for x in plan["编队"])  # 必须包含指定的辅助
        assert plan["结论"].startswith("可以稳定 3T")


def test_designated_attacker_explains_shortfall(ctx, monkeypatch):
    """缺陷类别：无解时只说「没找到」，不说明差距（把预筛余量调到极低，模拟「伤害上界不足」）。"""
    from server.calc import farm_recommend
    from server.calc.farm_view import farm_recommend_view

    monkeypatch.setattr(farm_recommend, "HEADROOM", 0.01)
    v = farm_recommend_view(
        ctx.stores["CN"],
        ctx.namings["CN"],
        quest="采集星辰",
        must_use=["千子村正"],
        enemy_store=ctx.stores["JP"],
        sources=["现场模拟"],
    )
    assert not v["推荐编队"] and "最难一波" in v["结论"]


def test_default_attacker_ce_is_bond_ce_at_max_level(ctx):
    """Laplace 2026-11-29：主力默认带羁绊礼装（满级），不带开场充能；攻击力按礼装满级。"""
    from server.calc.attack import attacker_atk
    from server.calc.farm_recommend import _fighter, _has_start_np, default_bond_ce

    st = ctx.stores["CN"]
    ce = default_bond_ce(st)
    assert ce is not None and not _has_start_np(st, ce)
    assert st._conn.execute(
        "SELECT COUNT(*) FROM func_fact WHERE entity_id=? AND func_type='servantFriendshipUp'", (ce,)
    ).fetchone()[0]
    f = _fighter(st, 0, 104900)
    d = st.detail(ce)
    assert f.ce_id == ce and f"礼装 {d.lv_max} 级 +{d.atk_growth[d.lv_max - 1]}" in attacker_atk(st, f)[1]
    assert _fighter(st, 1, 504500).ce_id is None  # 辅助不影响模拟，不配礼装


def test_v1_recommend_only_shared_teams(ctx):
    """Laplace 2026-11-29：1.0 配队推荐只用共享队伍；未收录的关卡说明范围并引导验证，不现场模拟。"""
    from server.calc.farm_view import farm_recommend_view

    v = farm_recommend_view(ctx.stores["CN"], ctx.namings["CN"], quest="月球购物", enemy_store=ctx.stores["JP"])
    assert not v["推荐编队"] and "共享队伍" in v["结论"] and "验证" in v["说明"][0]
