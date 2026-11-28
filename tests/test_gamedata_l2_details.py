"""R5 L2 详情字段：基础数值、配卡、常驻 / 条件特性、冷却、宝具信息、回合 / 次数、触发窗口、国服中文名关联。

缺陷导向：断言「条件特性不混入常驻特性」「触发效果带生效窗口」「日服名称按 ID 关联国服名、未实装保持空」。
"""

from __future__ import annotations

import sqlite3

import pytest

from server.gamedata import builder
from server.gamedata.audit import _has_cjk
from server.gamedata.catalog import EffectCatalog, ValueUnits
from server.gamedata.content import ContentIngestResult, Item
from server.gamedata.ingest import ingest_servants
from server.gamedata.query import find_entities
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store

TRIGGERS = ["commandattackAfterFunction"]
SCHEMA = {
    "triggerBuffTypes": TRIGGERS,
    "effects": [
        {"name": "gainNp", "funcTypes": ["gainNp"], "buffTypes": []},
        {"name": "upCriticaldamage", "funcTypes": [], "buffTypes": ["upCriticaldamage"]},
    ],
}
UNITS = {
    "funcTypePercentBase": {"gainNp": 100},
    "buffTypePercentBase": {"upCriticaldamage": 10},
    "buffActionPercentBase": {},
}


def _sv(values, **extra):
    return [{"Rate": 1000, "Value": v, **extra} for v in values]


MURAMASA = {
    "id": 104900,
    "collectionNo": 302,
    "type": "normal",
    "name": "Senji Muramasa",
    "originalName": "千子村正",
    "className": "saber",
    "rarity": 5,
    "atkBase": 1757,
    "atkMax": 11373,
    "hpBase": 2153,
    "hpMax": 14680,
    "lvMax": 90,
    "cost": 16,
    "cards": ["3", "1", "1", "2", "2"],
    "attribute": "human",
    "gender": "male",
    "traits": [{"id": 1}, {"id": 100}],
    "starGen": 98,
    "starAbsorb": 100,
    "instantDeathChance": 350,
    "hitsDistribution": {"1": [16, 33, 51], "3": [33, 67]},
    "traitAdd": [
        {
            "trait": [{"id": 2844}],
            "limitCount": -1,
            "condType": "questClear",
            "condId": 3001009,
            "eventId": 80502,
            "startedAt": 1730451600,
            "endedAt": 1732978799,
        }
    ],
    "skills": [
        {
            "id": 834550,
            "num": 2,
            "priority": 1,
            "name": "Karmic Eye A",
            "coolDown": [8] * 5 + [7] * 4 + [6],
            "functions": [
                {
                    "funcType": "addStateShort",
                    "funcTargetType": "self",
                    "funcTargetTeam": "playerAndEnemy",
                    "buffs": [{"id": 1, "type": "upCriticaldamage"}],
                    "svals": _sv([500 + 50 * i for i in range(10)], Turn=3, Count=-1),
                }
            ],
        },
        {
            "id": 835650,
            "num": 3,
            "priority": 1,
            "name": "Flame EX",
            "coolDown": [8] * 5 + [7] * 4 + [6],
            "functions": [
                {
                    "funcType": "gainNp",
                    "funcTargetType": "self",
                    "funcTargetTeam": "player",
                    "buffs": [],
                    "svals": _sv([3000 + 200 * i for i in range(10)]),
                },
                {
                    "funcType": "addStateShort",
                    "funcTargetType": "self",
                    "funcTargetTeam": "player",
                    "buffs": [{"id": 2, "type": "commandattackAfterFunction"}],
                    "svals": [
                        {"Rate": 1000, "Value": 965517, "Value2": lv, "Turn": 3, "Count": -1} for lv in range(1, 11)
                    ],
                },
            ],
        },
    ],
    "noblePhantasms": [
        {
            "id": 104902,
            "num": 1,
            "priority": 102,
            "name": "Tsumukari Muramasa",
            "card": "1",
            "rank": "EX",
            "type": "対人宝具",
            "effectFlags": ["attackEnemyAll"],
            "npDistribution": [16, 33, 51],
            "npGain": {"arts": [59] * 5, "defence": [300] * 5},
            "functions": [],
        }
    ],
    "classPassive": [],
    "appendPassive": [],
}
CHILD = {
    965517: {
        "id": 965517,
        "functions": [
            {
                "funcType": "gainNp",
                "funcTargetType": "self",
                "funcTargetTeam": "player",
                "buffs": [],
                "svals": _sv([500 + 50 * i for i in range(10)]),
            }
        ],
    }
}


def _catalog():
    return EffectCatalog.build(SCHEMA, SCHEMA["effects"], ValueUnits.load(UNITS, {}))


@pytest.fixture
def store(tmp_path):
    data = ingest_servants([MURAMASA], trigger_skills=CHILD, trigger_types=TRIGGERS)
    path = tmp_path / "jp.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("JP", "t", "h", 1, "now", {}))
    s = FactStore(path)
    yield s
    s.close()


def test_detail_fields(store):
    d = store.detail(104900)
    assert (d.atk_max, d.hp_max, d.cards, d.attribute, d.star_gen) == (
        11373,
        14680,
        ("3", "1", "1", "2", "2"),
        "human",
        98,
    )
    assert d.traits == (1, 100)
    assert dict(d.hits_distribution) == {"1": (16, 33, 51), "3": (33, 67)}


def test_conditional_traits_kept_apart_from_permanent(store):
    d = store.detail(104900)
    assert 2844 not in d.traits  # 活动期间附加的特性不能当作常驻特性
    [add] = d.trait_adds
    assert (add.traits, add.cond_type, add.event_id) == ((2844,), "questClear", 80502)


def test_cooldown_and_noble_phantasm_info(store):
    variants = {v.id: v for v in store.variants.values()}
    assert variants[834550].cooldown[0] == 8 and variants[834550].cooldown[-1] == 6
    np_ = variants[104902]
    assert (np_.td_card, np_.td_effect_flags, np_.td_distribution, dict(np_.td_np_gain)["arts"]) == (
        "1",
        ("attackEnemyAll",),
        (16, 33, 51),
        59,
    )


def test_turns_counts_and_trigger_window(store):
    cat = _catalog()
    [m] = find_entities(store, cat, "upCriticaldamage")
    [e] = m.evidence
    assert (e.value, e.turns, e.count) == (95.0, 3, -1)
    [m] = find_entities(store, cat, "gainNp", level=1)
    direct, triggered = sorted(m.evidence, key=lambda e: e.trigger_type or "")
    assert (direct.value, direct.trigger_window_turns) == (30.0, None)
    assert (triggered.value, triggered.trigger_type, triggered.trigger_window_turns) == (
        5.0,
        "commandattackAfterFunction",
        3,
    )


def test_cn_names_joined_by_id(tmp_path, monkeypatch):
    cn = tmp_path / "gamedata_CN.sqlite"
    conn = sqlite3.connect(cn)
    conn.execute("CREATE TABLE skill_variant (source TEXT, id INTEGER, name TEXT)")
    conn.execute("CREATE TABLE item (id INTEGER, name TEXT)")
    conn.executemany(
        "INSERT INTO skill_variant VALUES (?,?,?)", [("active", 834550, "业之瞳 A"), ("np", 104902, "无元剑制")]
    )
    conn.execute("INSERT INTO item VALUES (6502, '鬼魂提灯')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(builder, "default_db_path", lambda region: tmp_path / f"gamedata_{region}.sqlite")
    data = ingest_servants([MURAMASA], trigger_skills=CHILD, trigger_types=TRIGGERS)
    content = ContentIngestResult(
        items=[
            Item(6502, "ゴーストランタン", "skillLvUp", (), "silver", 0, ""),
            Item(9999, "未実装", "eventItem", (), "", 0, ""),
        ]
    )
    builder._apply_cn_names("JP", data, content)
    names = {v.id: v.name_cn for v in data.variants}
    assert names == {834550: "业之瞳 A", 835650: None, 104902: "无元剑制"}  # 国服未实装保持空，不用日文顶替
    assert [i.name_cn for i in content.items] == ["鬼魂提灯", None]
    builder._apply_cn_names("CN", data, content)
    assert all(v.name_cn == v.name for v in data.variants)


def test_chinese_name_detection():
    assert _has_cjk("无元剑制") and not _has_cjk("ゴーストランタン") and not _has_cjk("Charisma B")
    assert not _has_cjk("坂の上の魔女")  # 汉字混假名视为日文
