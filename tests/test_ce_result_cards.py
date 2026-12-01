"""QA-17：概念礼装的结构化卡片数据（L4 展示契约）。

场景 × 缺陷：
- 正例：详情 / 筛选列表 / 对比各自产出卡片数据，带头像、稀有度、满级数值与效果
- 反例：日服无中文名时不显示「暂无中文名」；礼装名称不夹带「（概念礼装）」；纯计数不产出卡片；从者仍走原卡片类型
"""

from __future__ import annotations

import pytest

from server.gamedata.ingest import ingest_equips, ingest_servants
from server.gamedata.ir_exec import QueryContext, run
from server.gamedata.naming import Naming
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store
from tests.test_gamedata_query_ir import ATK, CN, ENUMS, MEDB, MURAMASA, TRAITS, _catalog, _f, _sv


def _ce(cid, no, name, rarity, value):
    func = _f("addStateShort", "ptAll", _sv([value] * 5, Turn=3), ATK)
    return {
        "id": cid,
        "collectionNo": no,
        "type": "servantEquip",
        "name": name,
        "rarity": rarity,
        "atkMax": 500 * rarity,
        "hpMax": 600 * rarity,
        "skills": [
            {"id": cid * 10, "num": 1, "priority": 1, "name": f"{name}效果", "condLimitCount": 4, "functions": [func]}
        ],
    }


CES = [_ce(9000010, 1, "迦勒底午餐时光", 5, 200), _ce(9000020, 2, "坂の上の魔女", 4, 100)]


@pytest.fixture
def ce_ctx(tmp_path):
    data = ingest_servants([MEDB, MURAMASA], cn_names_by_id=CN)
    ingest_equips(CES, cn_names_by_id={9000010: "迦勒底午餐时光"}, result=data)  # 第二张只有日文原名
    path = tmp_path / "ce.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}))
    store = FactStore(path)
    naming = Naming(TRAITS, ENUMS, {"class_name": {"saber": "剑阶", "rider": "骑阶"}})
    try:
        yield QueryContext({"CN": store}, _catalog(), namings={"CN": naming})
    finally:
        store.close()


def test_ce_detail_returns_card_with_face_and_effects(ce_ctx):
    out = run({"对象": "礼装", "意图": "详情", "名称": ["迦勒底午餐时光"]}, ce_ctx)
    assert out.status == "结果" and out.display["类型"] == "礼装"
    card = out.display["项目"][0]
    assert card["名称"] == "迦勒底午餐时光" and card["头像"].endswith("f_90000100.png")
    assert card["基础"]["稀有度"] == "5星" and card["基础"]["满级ATK"] == 2500
    assert card["礼装效果"] and card["礼装效果"][0]["效果"]


def test_ce_without_chinese_name_falls_back_to_original(ce_ctx):
    """反例：只有日文原名时回退原名，不出现「暂无中文名」。"""
    out = run({"对象": "礼装", "意图": "详情", "名称": ["坂の上の魔女"]}, ce_ctx)
    assert out.status == "结果"
    assert out.display["项目"][0]["名称"] == "坂の上の魔女"
    assert "暂无中文名" not in str(out.body) + str(out.display)


def test_ce_list_returns_cards_without_type_suffix(ce_ctx):
    out = run({"对象": "礼装", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升"}}}, ce_ctx)
    assert out.display["类型"] == "礼装列表" and out.display["总数"] == 2
    names = [c["名称"] for c in out.display["项目"]]
    assert set(names) == {"迦勒底午餐时光", "坂の上の魔女"}
    assert all("（概念礼装）" not in n for n in names)
    assert all(c["头像"].endswith("0.png") for c in out.display["项目"])
    assert "暂无中文名" not in str(out.body)


def test_ce_compare_returns_compare_cards(ce_ctx):
    out = run({"对象": "礼装", "意图": "对比", "名称": ["迦勒底午餐时光", "坂の上の魔女"]}, ce_ctx)
    assert out.display["类型"] == "礼装对比"
    cards = out.display["项目"]
    assert [c["名称"] for c in cards] == ["迦勒底午餐时光", "坂の上の魔女"]
    assert all(c["礼装效果"] for c in cards)


def test_ce_count_has_no_cards_and_servant_cards_unchanged(ce_ctx):
    """反例：计数不产出卡片；从者详情仍是从者卡片。"""
    count = run({"对象": "礼装", "意图": "计数", "条件": {"效果": {"名称": "攻击力提升"}}}, ce_ctx)
    assert count.display is None
    servant = run({"对象": "从者", "意图": "详情", "名称": ["千子村正"]}, ce_ctx)
    assert servant.display["类型"] == "从者"


# ── 「最新的从者介绍」：不凑条件，卡片带可展开的技能与宝具 ─────────────


def test_latest_servant_intro_needs_no_dummy_condition_and_carries_details(ce_ctx):
    out = run(
        {
            "对象": "从者",
            "意图": "列表",
            "排序": {"按": "图鉴编号", "方向": "降序"},
            "数量": 1,
            "输出范围": ["技能", "宝具"],
        },
        ce_ctx,
    )
    assert out.status == "结果" and out.body["查询"] == "全部"
    card = out.display["项目"][0]
    assert card["名称"] == "千子村正" and card["技能"] and card["宝具"]
    assert out.body["结果"][0]["技能"]  # 回答同样拿到技能内容


def test_plain_list_without_sections_or_with_many_results_stays_light(ce_ctx):
    """反例：没有输出范围或数量超过上限时，卡片不展开详情；无条件也无排序仍被拒绝。"""
    sort = {"按": "图鉴编号", "方向": "降序"}
    plain = run({"对象": "从者", "意图": "列表", "排序": sort, "数量": 1}, ce_ctx)
    assert "技能" not in plain.display["项目"][0]
    many = run({"对象": "从者", "意图": "列表", "排序": sort, "数量": 5, "输出范围": ["技能"]}, ce_ctx)
    assert all("技能" not in c for c in many.display["项目"])
    assert run({"对象": "从者", "意图": "列表"}, ce_ctx).status == "无法执行"
