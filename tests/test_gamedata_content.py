"""R5.1 内容域（原链路 B 迁入）：活动、兑换、卡池 UP、道具、素材需求、掉落地点。

按「场景 × 缺陷类别」设计：除了正例，还断言不出现时间错位、一次性关卡被推荐、占位名称、掉落来源未标注等缺陷。
"""

from __future__ import annotations

import pytest

from server.gamedata.catalog import EffectCatalog, ValueUnits
from server.gamedata.content import ingest_content
from server.gamedata.content_query import (
    drop_locations,
    find_events,
    find_gachas,
    find_items,
    format_time,
    get_event_shop,
    item_usage,
    materials_for,
)
from server.gamedata.ingest import ingest_servants
from server.gamedata.query import QueryError
from server.gamedata.quests import ingest_quests, war_display_name
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store

# 2026-11-24 14:00 ~ 2026-12-15 13:59（北京时间）
NOV_START, NOV_END = 1795500000, 1797314340
DEC_2025 = 1764547200  # 2025-12-01 08:00 北京时间

WARS = [
    {
        "id": 103,
        "name": "第三特异点",
        "longName": "封锁终局四海 俄刻阿诺斯",
        "eventId": 0,
        "spots": [
            {
                "quests": [
                    {
                        "id": 93000301,
                        "name": "彷徨的幽灵船",
                        "type": "free",
                        "warId": 103,
                        "phases": [1, 2, 3],
                        "phasesWithEnemies": [1, 2, 3],
                        "consume": 15,
                        "consumeType": "ap",
                        "afterClear": "repeatLast",
                    },
                ]
            }
        ],
    },
    {
        "id": 401,
        "name": "-",
        "longName": "Ordeal Call",
        "eventId": 0,
        "spots": [
            {
                "quests": [
                    {
                        "id": 94086401,
                        "name": "奥尔加玛丽关卡_１",
                        "type": "free",
                        "warId": 401,
                        "phases": [1],
                        "phasesWithEnemies": [1],
                        "consume": 5,
                        "consumeType": "ap",
                        "afterClear": "close",
                    },
                ]
            }
        ],
    },
    {"id": 999, "name": "-", "longName": "", "spots": []},
]
EVENTS = [
    {
        "id": 1,
        "type": "eventQuest",
        "name": "十一月兑换商店",
        "startedAt": NOV_START,
        "endedAt": NOV_END,
        "finishedAt": NOV_END,
        "warIds": [],
        "detail": "",
        "shop": [
            {
                "id": 11,
                "name": "鬼魂提灯",
                "purchaseType": "item",
                "targetIds": [6502],
                "setNum": 3,
                "cost": {"item": {"id": 94000301}, "amount": 20},
                "limitNum": 5,
            },
            {
                "id": 12,
                "name": "千子村正",
                "purchaseType": "servant",
                "targetIds": [104900],
                "setNum": 1,
                "cost": {"item": {"id": 94000301}, "amount": 100},
                "limitNum": 1,
            },
        ],
    },
    {
        "id": 2,
        "type": "eventQuest",
        "name": "圣诞活动",
        "startedAt": DEC_2025,
        "endedAt": DEC_2025 + 86400 * 14,
        "finishedAt": DEC_2025 + 86400 * 21,
        "warIds": [9100],
        "detail": "圣诞",
        "shop": [],
    },
]
GACHAS = [
    {
        "id": 50,
        "name": "千子村正推荐召唤",
        "type": "stone",
        "openedAt": NOV_START,
        "closedAt": NOV_END,
        "featuredSvtIds": [104900],
    },
    {"id": 51, "name": "常驻召唤", "type": "stone", "openedAt": 0, "closedAt": 2145888000, "featuredSvtIds": []},
]
ITEMS = [
    {"id": 6502, "name": "鬼魂提灯", "type": "skillLvUp", "uses": ["skill", "ascension"], "background": "silver"},
    {"id": 94000301, "name": "活动奖章", "type": "eventItem", "uses": [], "eventId": 1},
    {"id": 1, "name": "QP", "type": "qp", "uses": []},
]
SERVANT = {
    "id": 104900,
    "collectionNo": 302,
    "type": "normal",
    "name": "Senji Muramasa",
    "originalName": "千子村正",
    "className": "saber",
    "rarity": 5,
    "skills": [],
    "noblePhantasms": [],
    "classPassive": [],
    "appendPassive": [],
    "ascensionMaterials": {"0": {"items": [{"item": {"id": 6502}, "amount": 5}], "qp": 100000}},
    "skillMaterials": {
        "1": {"items": [{"item": {"id": 6502}, "amount": 2}], "qp": 200000},
        "6": {"items": [{"item": {"id": 6502}, "amount": 4}], "qp": 5000000},
        "9": {"items": [{"item": {"id": 6502}, "amount": 6}], "qp": 20000000},
    },
}
PHASES = {
    (93000301, 3): {
        "drops": [
            {"type": "item", "objectId": 6502, "num": 1, "dropCount": 336, "runs": 1000, "dropExpected": 0.336},
            {"type": "item", "objectId": 1, "num": 10000, "dropCount": 50, "runs": 30, "dropExpected": 1.6},
        ]
    },
    (94086401, 1): {
        "drops": [
            {"type": "item", "objectId": 6502, "num": 1, "dropCount": 1373, "runs": 1373, "dropExpected": 1.0},
        ]
    },
}


def _build(tmp_path, region="CN", drop_region="JP"):
    content = ingest_content(servants=[SERVANT])
    ingest_content(wars=WARS, events=EVENTS, gachas=GACHAS, items=ITEMS, phase_details=PHASES, result=content)
    catalog = EffectCatalog.build({"effects": []}, [], ValueUnits({}, {}, {}, {}))
    data = ingest_servants([SERVANT], cn_names_by_id={104900: "千子村正"})
    quests = ingest_quests(WARS, {})
    path = tmp_path / "content.sqlite"
    meta = SnapshotMeta(region, "test", "h", 1, "now", {})
    stats = build_store(path, data, catalog, meta, quests, content, drop_region)
    store = FactStore(path)
    store.stats = stats
    return store


@pytest.fixture
def store(tmp_path):
    s = _build(tmp_path)
    yield s
    s.close()


def test_events_by_active_time_and_month(store):
    assert [e.name for e in find_events(store, active_at=NOV_START + 3600)] == ["十一月兑换商店"]
    assert [e.name for e in find_events(store, year_month="2025-12")] == ["圣诞活动"]
    assert find_events(store, year_month="2099-01") == []  # 旧链路此处返回了 2017 年的活动
    with pytest.raises(QueryError):
        find_events(store, year_month="2026/12")


def test_region_local_time_and_open_ended(store):
    assert format_time(store, NOV_START) == "2026-11-24 14:00"  # 国服按 UTC+8 显示
    assert format_time(store, 2145888000) == "长期"


def test_event_shop_resolves_names_not_ids(store):
    shop = get_event_shop(store, 1)
    assert [(s.targets, s.set_num, s.cost_item, s.cost_amount, s.limit_num) for s in shop] == [
        (("鬼魂提灯",), 3, "活动奖章", 20, 5),
        (("千子村正",), 1, "活动奖章", 100, 1),
    ]
    with pytest.raises(QueryError):
        get_event_shop(store, 404)


def test_gacha_featured_is_real_pickup(store):
    assert [g.name for g in find_gachas(store, featured_entity_id=104900)] == ["千子村正推荐召唤"]
    assert [g.name for g in find_gachas(store, active_at=NOV_START + 1)] == ["千子村正推荐召唤", "常驻召唤"]


def test_item_usage_counts_three_skills(store):
    [item] = find_items(store, "鬼魂提灯")
    [(entity, kinds)] = item_usage(store, item.id)
    assert entity.name_cn == "千子村正"
    assert kinds == {"ascension": 5, "skill": (2 + 4 + 6) * 3}


def test_materials_range_and_qp(store):
    totals, qp = materials_for(store, 104900)
    assert [(t.item_name, t.amount) for t in totals] == [("鬼魂提灯", 5 + (2 + 4 + 6) * 3)]
    assert qp == 100000 + (200000 + 5000000 + 20000000) * 3
    totals, qp = materials_for(store, 104900, ascension=False, skill_from=6, skill_to=10, skill_count=1)
    assert [(t.item_name, t.amount) for t in totals] == [("鬼魂提灯", 4 + 6)] and qp == 25000000
    with pytest.raises(QueryError):
        materials_for(store, 104900, skill_from=8, skill_to=6)


def test_drop_locations_exclude_one_off_and_label_source(store):
    [item] = find_items(store, "鬼魂提灯")
    drops = drop_locations(store, item.id)
    assert [(d.quest_name, d.war_name, d.ap, d.ap_per_item, d.source_region) for d in drops] == [
        ("彷徨的幽灵船", "第三特异点", 15, 44.64, "JP")
    ]
    # 一次性关卡只在显式要求时出现
    assert {d.quest_name for d in drop_locations(store, item.id, repeatable_only=False)} == {
        "彷徨的幽灵船",
        "奥尔加玛丽关卡_１",
    }
    # 样本量不足的统计不参与（QP 只有 30 次样本）
    assert drop_locations(store, 1) == []


def test_war_placeholder_names_never_shown():
    assert war_display_name({"name": "-", "longName": "Ordeal Call"}) == "Ordeal Call"
    assert war_display_name({"name": "-", "longName": ""}) == ""
    assert war_display_name({"name": "第三特异点", "longName": "封锁终局四海"}) == "第三特异点"


def test_content_stats_reported(store):
    assert (store.stats["events"], store.stats["gachas"], store.stats["items"]) == (2, 2, 3)
    assert store.stats["drop_source_region"] == "JP" and store.stats["material_needs"] == 4
