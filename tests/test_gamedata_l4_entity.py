"""R5 L4 工具：get_entity / filter_entities / resolve_entity / region_presence。

场景 × 缺陷（审计报告第四节 S1、S7）：
- 正例：千子村正的冷却、宝具倍率曲线、职阶技能、条件、来源
- 反例：「无视防御」带倍率、说成「强化解除」、触发时机单列为效果、出现任何内部 ID 或英文技能名、同名从者无法区分
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from server.gamedata import audit as audit_mod
from server.gamedata.catalog import EffectCatalog, ValueUnits
from server.gamedata.entity_view import entity_label, filter_entities, get_entity, region_presence, resolve_entity
from server.gamedata.ingest import ingest_equips, ingest_servants
from server.gamedata.naming import Naming
from server.gamedata.query import AmbiguousQuery, QueryError
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store
from server.gamedata.targets import TargetSpec

SCHEMA = {
    "triggerBuffTypes": ["commandattackAfterFunction"],
    "effects": [
        {"name": "npDamage", "funcTypes": ["damageNpPierce"], "buffTypes": [], "aliases_zh": ["宝具倍率"]},
        {"name": "pierceDefence", "funcTypes": ["damageNpPierce"], "buffTypes": [], "aliases_zh": ["无视防御"]},
        {"name": "subState", "funcTypes": ["subState"], "buffTypes": [], "aliases_zh": ["解除状态"]},
        {"name": "gainNp", "funcTypes": ["gainNp"], "buffTypes": [], "aliases_zh": ["NP增加"]},
        {
            "name": "upCriticaldamage",
            "funcTypes": [],
            "buffTypes": ["upCriticaldamage"],
            "aliases_zh": ["暴击威力提升"],
        },
        {"name": "upDamage", "funcTypes": [], "buffTypes": ["upDamage"], "aliases_zh": ["特攻"]},
        {"name": "commandattackAfterFunction", "funcTypes": [], "buffTypes": [], "aliases_zh": ["指令卡攻击后"]},
    ],
}
SEMANTICS = {
    "semantics": {
        "pierceDefence": {
            "role": "attribute",
            "parent": "npDamage",
            "value_kind": "none",
            "display_prefix": "无视防御的",
        },
        "npDamage": {"display_name": "宝具伤害"},
        "subState": {"value_kind": "none", "name_template": "解除{trait_vals}状态"},
        "upDamage": {"name_template": "对{ck_op}特攻"},
    }
}
UNITS = {
    "funcTypePercentBase": {"gainNp": 100, "damageNpPierce": 10},
    "buffTypePercentBase": {"upCriticaldamage": 10, "upDamage": 10},
    "buffActionPercentBase": {},
}
ENUMS = {
    "func_target_type": {"self": "自身", "enemyAll": "敌方全体", "ptFull": "己方全体(包括替补)"},
    "buff_type": {"commandattackAfterFunction": "通常攻击后发动"},
    "td_effect_flag": {"attackEnemyAll": "全体"},
    "attribute": {"human": "人", "sky": "天"},
    "gender": {"male": "男性", "female": "女性"},
}
TRAITS = {"3006": {"CN": "buff攻击强化"}, "1": {"CN": "性别:男性"}, "2009": {"CN": "王"}, "2002": {"CN": "龙"}}


def _sv(values, **extra):
    return [{"Rate": 1000, "Value": v, **extra} for v in values]


def _f(ft, target, svals, buff=None, team="playerAndEnemy", **extra):
    return {
        "funcId": 1,
        "funcType": ft,
        "funcTargetType": target,
        "funcTargetTeam": team,
        "buffs": [buff] if buff else [],
        "svals": svals,
        **extra,
    }


MURAMASA = {
    "id": 104900,
    "collectionNo": 302,
    "type": "normal",
    "name": "Senji Muramasa",
    "originalName": "千子村正",
    "className": "saber",
    "rarity": 5,
    "atkMax": 11373,
    "hpMax": 14680,
    "cards": ["3", "1", "1", "2", "2"],
    "attribute": "human",
    "gender": "male",
    "traits": [{"id": 1}],
    "starGen": 98,
    "instantDeathChance": 350,
    "skills": [
        {
            "id": 834550,
            "num": 2,
            "priority": 1,
            "name": "Karmic Eye A",
            "coolDown": [8] * 5 + [7] * 4 + [6],
            "functions": [
                _f(
                    "addStateShort",
                    "self",
                    _sv([500 + 50 * i for i in range(10)], Turn=3, Count=-1),
                    buff={"id": 1, "type": "upCriticaldamage"},
                )
            ],
        },
        {
            "id": 835650,
            "num": 3,
            "priority": 1,
            "name": "Flame EX",
            "coolDown": [8] * 5 + [7] * 4 + [6],
            "functions": [
                _f("gainNp", "self", _sv([3000 + 200 * i for i in range(10)]), team="player"),
                _f(
                    "addStateShort",
                    "self",
                    [{"Value": 965517, "Value2": lv, "Turn": 3, "Count": -1} for lv in range(1, 11)],
                    buff={"id": 2, "type": "commandattackAfterFunction"},
                    team="player",
                ),
            ],
        },
    ],
    "noblePhantasms": [
        {
            "id": 104901,
            "num": 1,
            "priority": 101,
            "name": "Tsumukari Muramasa",
            "card": "1",
            "rank": "A+",
            "effectFlags": ["attackEnemyAll"],
            "functions": [_f("damageNpPierce", "enemyAll", _sv([4500] * 5))],
        },
        {
            "id": 104902,
            "num": 1,
            "priority": 102,
            "strengthStatus": 99,
            "condQuestId": 94147019,
            "name": "Tsumukari Muramasa",
            "card": "1",
            "rank": "EX",
            "effectFlags": ["attackEnemyAll"],
            "functions": [
                _f("subState", "enemyAll", _sv([0] * 5), traitVals=[{"id": 3006}]),
                _f("damageNpPierce", "enemyAll", _sv([6000, 7500, 8250, 8625, 9000])),
            ],
        },
    ],
    "classPassive": [
        {
            "id": 832450,
            "num": 0,
            "priority": 0,
            "name": "Ill Omen B",
            "functions": [
                _f(
                    "addStatePassive",
                    "self",
                    _sv([200]),
                    buff={"id": 3, "type": "upDamage", "ckOpIndv": [{"id": 2009}]},
                )
            ],
        }
    ],
    "appendPassive": [],
}
ALTRIA_SABER = {
    **MURAMASA,
    "id": 100100,
    "collectionNo": 2,
    "name": "Altria",
    "originalName": "アルトリア",
    "className": "saber",
    "gender": "female",
    "attribute": "sky",
    "traits": [{"id": 2002}],
    "skills": [],
    "noblePhantasms": [],
    "classPassive": [],
}
ALTRIA_LANCER = {**ALTRIA_SABER, "id": 302000, "collectionNo": 119, "className": "lancer"}
KALEIDO = {
    "id": 9400340,
    "collectionNo": 34,
    "type": "servantEquip",
    "name": "Kaleidoscope",
    "rarity": 5,
    "skills": [
        {
            "id": 990067,
            "num": 1,
            "priority": 1,
            "name": "Kaleidoscope",
            "condLimitCount": 0,
            "functions": [_f("gainNp", "self", _sv([8000]))],
        },
        {
            "id": 990068,
            "num": 1,
            "priority": 2,
            "name": "Kaleidoscope",
            "condLimitCount": 4,
            "functions": [_f("gainNp", "self", _sv([10000]))],
        },
    ],
}
CHILD = {
    965517: {
        "id": 965517,
        "functions": [_f("gainNp", "self", _sv([500, 550, 600, 650, 700, 750, 800, 850, 900, 1000]), team="player")],
    }
}
CN_NAMES = {104900: "千子村正", 100100: "阿尔托莉雅·潘德拉贡", 302000: "阿尔托莉雅·潘德拉贡", 9400340: "万华镜"}


def _catalog():
    return EffectCatalog.build(SCHEMA, SCHEMA["effects"], ValueUnits.load(UNITS, {}), None, SEMANTICS, ENUMS)


@pytest.fixture
def ctx(tmp_path):
    data = ingest_servants(
        [MURAMASA, ALTRIA_SABER, ALTRIA_LANCER],
        trigger_skills=CHILD,
        trigger_types=SCHEMA["triggerBuffTypes"],
        cn_names_by_id=CN_NAMES,
    )
    ingest_equips([KALEIDO], cn_names_by_id=CN_NAMES, result=data)
    from dataclasses import replace

    skill_cn = {
        834550: "业之瞳 A",
        835650: "焰 EX",
        104901: "无元剑制",
        104902: "无元剑制",
        832450: "当代不吉 B",
        990067: "万华镜",
        990068: "万华镜",
    }
    data.variants[:] = [replace(v, name_cn=skill_cn.get(v.id)) for v in data.variants]
    data.query_np_variants[:] = [replace(v, name_cn=skill_cn.get(v.id)) for v in data.query_np_variants]
    data.aliases.append((104900, "士郎", "mooncell"))
    path = tmp_path / "jp.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("JP", "t", "h", 2729, "now", {}))
    store = FactStore(path)
    naming = Naming(
        TRAITS,
        ENUMS,
        {
            "trait_prefix_strip": ["buff"],
            "cards": {"1": "Arts"},
            "class_name": {"saber": "剑阶", "lancer": "枪阶"},
            "trait_aliases": {"龙特性": "龙"},
        },
        lambda i: CN_NAMES.get(i),
    )
    yield store, naming
    store.close()


# 玩家通用 / 国服官方用语（NP、EA 等），以及来源署名中的专有名词
ALLOWED_LATIN = {
    "Arts",
    "Buster",
    "Quick",
    "Extra",
    "Atlas",
    "Academy",
    "Mooncell",
    "CC",
    "BY",
    "NC",
    "SA",
    "ATK",
    "HP",
    "EX",
    "QAABB",
    "NP",
    "EA",
}


def _strings(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    else:
        yield str(node)


def _leaks(view, internal_ids):
    leaks = []
    for text in _strings(view):
        for word in re.findall(r"[A-Za-z]{2,}", text):
            if word not in ALLOWED_LATIN:
                leaks.append(word)
        for number in re.findall(r"\d{5,}", text):
            if int(number) in internal_ids:
                leaks.append(number)
    return leaks


INTERNAL_IDS = {104900, 834550, 835650, 965517, 104901, 104902, 94147019, 3006, 832450, 2009, 9400340, 990067, 990068}


def test_muramasa_detail_acceptance(ctx):
    store, naming = ctx
    view = get_entity(store, _catalog(), naming, "千子村正")
    base = view["基础"]
    assert (base["职阶"], base["满级ATK"], base["配卡"], base["属性"]) == ("剑阶", 11373, "QAABB", "人")
    eye, flame = view["技能"]
    assert (eye["名称"], eye["冷却"]) == ("业之瞳 A", "6回合")
    assert eye["效果"] == [
        {"效果": "暴击威力提升", "数值": "95%", "成长": "1级 50% → 10级 95%", "对象": "自身", "持续": "3回合"}
    ]
    [np_] = view["宝具"]
    assert (np_["名称"], np_["卡色"], np_["范围"], np_["等级"]) == ("无元剑制", "Arts", "全体", "EX")
    assert np_["版本"] == "强化后（需完成强化关卡）；另有强化前版本"
    damage = next(e for e in np_["效果"] if "宝具伤害" in e["效果"])
    assert damage == {
        "效果": "无视防御的宝具伤害",
        "数值": "600%",
        "成长": "宝具等级1 600% → 宝具等级5 900%",
        "对象": "敌方全体",
    }
    assert view["职阶技能"][0]["效果"][0]["效果"] == "对王特攻"
    assert view["条件"]["技能等级"] == "10级" and "强化后" in view["条件"]["版本"]
    assert "2729" in view["来源"]["数据"] and view["昵称"] == ["士郎"]


def test_counterexamples_never_appear(ctx):
    store, naming = ctx
    view = get_entity(store, _catalog(), naming, "千子村正")
    lines = [e for block in view["技能"] + view["宝具"] for e in block["效果"]]
    assert not any(e["效果"] == "无视防御" or ("无视防御" in e["效果"] and "宝具伤害" not in e["效果"]) for e in lines)
    assert not any("强化解除" in e["效果"] for e in lines)
    assert any(e["效果"] == "解除攻击强化状态" for e in lines)
    assert not any(e["效果"] == "指令卡攻击后" for e in lines)  # 触发时机不单列为效果
    triggered = [e for e in lines if "触发" in e]
    assert triggered == [
        {
            "效果": "NP增加",
            "数值": "10%",
            "成长": "1级 5% → 10级 10%",
            "对象": "自身",
            "触发": "通常攻击后发动（3回合内）",
        }
    ]
    assert _leaks(view, INTERNAL_IDS) == []


def test_level_and_version_parameters(ctx):
    store, naming = ctx
    view = get_entity(store, _catalog(), naming, 302, kind="servant", level=6, variant="base")
    eye = view["技能"][0]
    assert eye["冷却"] == "7回合" and eye["效果"][0]["数值"] == "75%"
    [np_] = view["宝具"]
    assert np_["等级"] == "A+" and np_["效果"][0]["数值"] == "450%"
    assert view["条件"]["技能等级"] == "6级" and view["条件"]["版本"] == "强化前版本"
    with pytest.raises(QueryError):
        get_entity(store, _catalog(), naming, "千子村正", level=11)


def test_craft_essence_limit_break(ctx):
    store, naming = ctx
    view = get_entity(store, _catalog(), naming, "万华镜", kind="ce")
    [block] = view["礼装效果"]
    assert block["版本"] == "满破版本；另有未满破版本" and block["效果"][0]["数值"] == "100%"
    view = get_entity(store, _catalog(), naming, "万华镜", kind="ce", limit_count=0)
    assert view["礼装效果"][0]["效果"][0]["数值"] == "80%"


def test_ambiguous_names_show_class(ctx):
    store, naming = ctx
    with pytest.raises(AmbiguousQuery) as info:
        resolve_entity(store, "阿尔托莉雅·潘德拉贡", naming=naming)
    assert [label for _, label in info.value.candidates] == [
        "阿尔托莉雅·潘德拉贡（剑阶）",
        "阿尔托莉雅·潘德拉贡（枪阶）",
    ]
    assert resolve_entity(store, "士郎").id == 104900
    with pytest.raises(QueryError):
        resolve_entity(store, "不存在的从者")


def test_filter_entities(ctx):
    store, naming = ctx
    hits = filter_entities(store, naming, class_name="剑", rarity=5, np_card="蓝卡", np_target="全体")
    assert [entity_label(e, naming) for e in hits] == ["千子村正（剑阶）"]
    hits = filter_entities(store, naming, attribute="天", gender="女性", traits=("龙特性",))
    assert [entity_label(e, naming) for e in hits] == ["阿尔托莉雅·潘德拉贡（剑阶）", "阿尔托莉雅·潘德拉贡（枪阶）"]
    with pytest.raises(QueryError, match="不认识的特性"):
        filter_entities(store, naming, traits=("不存在的特性",))
    with pytest.raises(QueryError):
        filter_entities(store, naming, class_name="不存在的职阶")


def test_region_presence(ctx, tmp_path):
    store, naming = ctx
    cn_path = tmp_path / "cn.sqlite"
    data = ingest_servants([ALTRIA_SABER])
    build_store(cn_path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}))
    cn = FactStore(cn_path)
    try:
        muramasa = resolve_entity(store, "千子村正")
        assert region_presence({"日服": store, "国服": cn}, muramasa) == {"日服": True, "国服": False}
    finally:
        cn.close()


def test_target_declaration_conflict_is_detected(ctx, monkeypatch):
    store, naming = ctx
    from server.gamedata import targets

    wrong = dict(targets._KNOWN_TARGETS)
    wrong["ptOneOther"] = TargetSpec("ptOneOther", "ally", "single", False, True, True)  # 修复前的错误声明
    monkeypatch.setattr(targets, "_KNOWN_TARGETS", wrong)
    monkeypatch.setattr(
        Naming,
        "load_default",
        classmethod(
            lambda cls, *a, **k: Naming(
                {}, {"func_target_type": {"ptOneOther": "除选择的己方单体以外的己方全体"}, "restriction_type": {}}
            )
        ),
    )
    found = {f.check: f for f in audit_mod.run_audit(store, _catalog())}
    assert found["D20"].count == 1 and found["D20"].examples[0][0] == "ptOneOther"


REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_JP.sqlite"
REAL_ACTIONS = Path(__file__).resolve().parents[1] / "server" / "data" / "raw" / "JP" / "NiceBuffList.ActionList.json"


@pytest.mark.skipif(not (REAL_DB.exists() and REAL_ACTIONS.exists()), reason="未构建本地事实库")
def test_real_muramasa_no_leaks():
    st = FactStore(REAL_DB)
    try:
        cat = EffectCatalog.load_default(json.loads(REAL_ACTIONS.read_text(encoding="utf-8")))
        naming = Naming.load_default(lambda i: st.entities[i].name_cn if i in st.entities else None)
        view = get_entity(st, cat, naming, "千子村正")
        damage = next(e for e in view["宝具"][0]["效果"] if "宝具伤害" in e["效果"])
        assert damage["效果"] == "无视防御的宝具伤害" and damage["数值"] == "600%"
        assert [s["冷却"] for s in view["技能"]] == ["5回合", "6回合", "6回合"]
        assert len(view["职阶技能"]) == 4
        ids = {104900, *(v.id for v in st.variants.values() if v.entity_id == 104900)}
        allowed = ALLOWED_LATIN | {"Saber", "Ruler"}  # 国服官方特性译名含职阶英文
        leaks = [w for w in _leaks(view, ids) if w not in allowed]
        assert leaks == []
    finally:
        st.close()


def test_resolve_class_phrase(ctx):
    """「枪阶阿尔托莉雅」「阿尔托莉雅枪」：职阶词 + 名字消除同名歧义；职阶不符时不误命中。"""
    store, naming = ctx
    lancer = resolve_entity(store, "枪阶阿尔托莉雅·潘德拉贡", kind="servant", naming=naming)
    assert lancer.class_name == "lancer"
    assert resolve_entity(store, "阿尔托莉雅·潘德拉贡剑", kind="servant", naming=naming).class_name == "saber"
    assert resolve_entity(store, "枪阿尔托莉雅", kind="servant", naming=naming).class_name == "lancer"
    with pytest.raises(QueryError):
        resolve_entity(store, "枪阶千子村正", kind="servant", naming=naming)


def test_resolve_ignores_width_brackets_and_spaces(ctx):
    """玩家常不打全角括号、间隔号或多打空格：「阿尔托莉雅潘德拉贡(枪阶)」「阿尔托莉雅 潘德拉贡 枪」应与正式名一致（2026-11-30）。"""
    store, naming = ctx
    assert resolve_entity(store, "阿尔托莉雅潘德拉贡(枪阶)", kind="servant", naming=naming).class_name == "lancer"
    assert resolve_entity(store, "枪阶 阿尔托莉雅潘德拉贡", kind="servant", naming=naming).class_name == "lancer"
    assert resolve_entity(store, "千子 村正", kind="servant", naming=naming).id == 104900
