"""冠位戴冠战的玩家说法（L3）与敌人显示名（L2）。E2E 2026-11-29 发现的缺陷。"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not (ROOT / "server" / "data" / "gamedata_JP.sqlite").exists(), reason="未构建本地事实库"
)


@pytest.fixture(scope="module")
def ctx():
    from server.gamedata.runtime import get_query_context

    return get_query_context()


def test_class_phrase_resolves_to_final_quest(ctx):
    """缺陷：「冠位戴冠战狂阶最终本」找不到关卡，且相近建议全是剑阶关卡。"""
    from server.gamedata.coronation import resolve_coronation

    for region in ("CN", "JP"):
        st, nm = ctx.stores[region], ctx.namings[region]
        assert resolve_coronation(st, nm, "冠位戴冠战狂阶最终本").id == 94146537
        assert resolve_coronation(st, nm, "戴冠战剑阶").id == 94145437
        assert resolve_coronation(st, nm, "冠位戴冠战 Berserker").id == 94146537
        assert resolve_coronation(st, nm, "戴冠战额外职阶火").id == 94148937
        assert resolve_coronation(st, nm, "千子村正") is None  # 不是戴冠战说法


def test_extra_class_without_element_asks(ctx):
    from server.gamedata.coronation import resolve_coronation
    from server.gamedata.query import AmbiguousQuery

    with pytest.raises(AmbiguousQuery):
        resolve_coronation(ctx.stores["CN"], ctx.namings["CN"], "戴冠战额外职阶")


def test_cn_unreleased_class_falls_back_to_jp(ctx):
    from server.gamedata.ir_exec import run

    o = run({"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", "关卡": "冠位戴冠战术阶"}}, ctx)
    assert o.status == "结果" and o.body["推荐编队"]


def test_borrowed_enemy_names_are_chinese(ctx):
    """缺陷：借用日服敌人明细时显示英文名（Lord Logres）。"""
    from server.gamedata.ir_exec import run

    o = run({"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", "关卡": "冠位戴冠战术阶"}}, ctx)
    names = " ".join(o.body["敌人"][0]["敌人"])
    assert "领主洛格雷斯" in names and "Lord Logres" not in names


def test_recommend_excludes_servants(ctx):
    """「有没有不用梅林的」：共享队伍中含不想用的从者的不推荐。"""
    import json

    from server.gamedata.ir_exec import run

    base = run({"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", "关卡": "冠位戴冠战术阶"}}, ctx)
    o = run(
        {"对象": "从者", "意图": "推荐", "推荐": {"目标": "通关", "关卡": "冠位戴冠战术阶", "不使用": ["梅林"]}}, ctx
    )
    assert "排除" in o.body["结论"] and "梅林" not in json.dumps(o.body["推荐编队"], ensure_ascii=False)
    assert base.body["结论"] != o.body["结论"]


def test_jp_only_list_has_objective_facts(ctx):
    """线上反馈（2026-11-29）：「国服未实装的角色有哪些抽卡推荐」走了攻略检索。1.0 只给客观信息：定位、宝具类型、
    在社区共享队伍中的出场支数（不做主观排序）。"""
    from server.gamedata.ir_exec import run

    o = run({"对象": "从者", "意图": "列表", "参数": {"国服未实装": True}, "数量": 20}, ctx)
    rows = o.body["结果"]
    assert all("宝具" in r and "定位" in r for r in rows)
    assert any("共享队伍出场" in r for r in rows) and "共享队伍出场说明" in o.body


def test_subjective_questions_route_to_data_chain():
    from server.prompts import build_classifier_prompt

    text = build_classifier_prompt()
    assert "抽卡推荐、值不值得抽、强度评价" in text and "国服尚未实装的角色你有哪些抽卡推荐" in text
