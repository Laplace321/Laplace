"""R5 L3 语义层：细分匹配、原生兜底、数值字段与类型、修饰 / 细分归并、一词多义澄清、命名规则、配置指纹。

缺陷导向：「眩晕」不得包含魅惑；「无视防御」不得带倍率；「强化解除」不得任选；特性不得输出 ID 或英文内部名。
"""

from __future__ import annotations

import pytest

from server.gamedata import builder
from server.gamedata.catalog import CatalogError, EffectCatalog, ValueUnits
from server.gamedata.ingest import ingest_servants
from server.gamedata.naming import Naming
from server.gamedata.query import AmbiguousQuery, find_entities
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store

SCHEMA = {
    "triggerBuffTypes": ["commandattackAfterFunction"],
    "effects": [
        {
            "name": "npDamage",
            "funcTypes": ["damageNpPierce", "damageNpIndividual"],
            "buffTypes": [],
            "aliases_zh": ["宝具倍率"],
        },
        {"name": "pierceDefence", "funcTypes": ["damageNpPierce"], "buffTypes": [], "aliases_zh": ["无视防御"]},
        {"name": "damageNpSP", "funcTypes": ["damageNpIndividual"], "buffTypes": [], "aliases_zh": ["宝具特攻"]},
        {"name": "subState", "funcTypes": ["subState"], "buffTypes": [], "aliases_zh": ["解除状态", "强化解除"]},
        {
            "name": "subStatePositive",
            "funcTypes": ["subState"],
            "buffTypes": [],
            "aliases_zh": ["解除强化", "强化解除"],
            "validate": {"type": "func_vals_contains", "traitValue": 3004},
        },
        {"name": "commandattackAfterFunction", "funcTypes": [], "buffTypes": [], "aliases_zh": ["出卡后"]},
    ],
}
SEMANTICS = {
    "effects": [
        {"name": "donotAct", "funcTypes": [], "buffTypes": ["donotAct"], "aliases_zh": ["行动不能"]},
        {
            "name": "stun",
            "funcTypes": [],
            "buffTypes": ["donotAct"],
            "aliases_zh": ["眩晕"],
            "validate": {"type": "buff_vals_contains", "traitValue": 3014},
        },
        {
            "name": "charm",
            "funcTypes": [],
            "buffTypes": ["donotAct"],
            "aliases_zh": ["魅惑"],
            "validate": {"type": "buff_vals_contains", "traitValue": 3012},
        },
    ],
    "semantics": {
        "pierceDefence": {"role": "attribute", "parent": "npDamage", "value_kind": "none"},
        "damageNpSP": {"role": "attribute", "parent": "npDamage", "value_field": "Correction", "percent_base": 10},
        "subStatePositive": {"role": "specialization", "parent": "subState"},
        "subState": {"value_kind": "none", "name_template": "解除{trait_vals}状态"},
        "stun": {"role": "specialization", "parent": "donotAct", "value_kind": "none"},
        "charm": {"role": "specialization", "parent": "donotAct", "value_kind": "none"},
    },
    "alias_resolution": {"强化解除": "clarify"},
}
ENUMS = {
    "buff_type": {"donotSkill": "技能封印", "upDamagedropnp": "受击时NP获得量提升"},
    "func_type": {"lossHpSafe": "HP减少(1)"},
}
UNITS = {
    "funcTypePercentBase": {"damageNpPierce": 10, "damageNpIndividual": 10},
    "buffTypePercentBase": {},
    "buffActionPercentBase": {},
}


def _catalog(semantics=SEMANTICS, enums=ENUMS):
    return EffectCatalog.build(SCHEMA, SCHEMA["effects"], ValueUnits.load(UNITS, {}), None, semantics, enums)


def _f(func_type, values, *, buff=None, target="enemy", traits=None, extra=None):
    svals = [{"Rate": 1000, "Value": v, **(extra or {})} for v in values]
    f = {
        "funcId": 1,
        "funcType": func_type,
        "funcTargetType": target,
        "funcTargetTeam": "playerAndEnemy",
        "buffs": [buff] if buff else [],
        "svals": svals,
    }
    if traits:
        f["traitVals"] = [{"id": t} for t in traits]
    return f


def _servant(svt_id, no, skills=(), nps=()):
    return {
        "id": svt_id,
        "collectionNo": no,
        "type": "normal",
        "name": f"S{no}",
        "originalName": f"S{no}",
        "className": "saber",
        "skills": list(skills),
        "noblePhantasms": list(nps),
        "classPassive": [],
        "appendPassive": [],
    }


STUNNER = _servant(
    1,
    1,
    skills=[
        {
            "id": 11,
            "num": 1,
            "priority": 1,
            "name": "s",
            "functions": [
                _f("addState", [0] * 10, buff={"id": 1, "type": "donotAct", "vals": [{"id": 3005}, {"id": 3014}]}),
                _f("addState", [0] * 10, buff={"id": 2, "type": "donotSkill", "vals": [{"id": 3025}]}),
            ],
        }
    ],
)
CHARMER = _servant(
    2,
    2,
    skills=[
        {
            "id": 21,
            "num": 1,
            "priority": 1,
            "name": "s",
            "functions": [
                _f("addState", [0] * 10, buff={"id": 3, "type": "donotAct", "vals": [{"id": 3012}, {"id": 3010}]}),
                _f("lossHpSafe", [1000] * 10),
            ],
        }
    ],
)
NUKER = _servant(
    3,
    3,
    nps=[
        {
            "id": 31,
            "num": 1,
            "priority": 101,
            "name": "np",
            "functions": [
                _f("damageNpPierce", [6000, 7500, 8250, 8625, 9000], target="enemyAll"),
                _f("damageNpIndividual", [4500] * 5, target="enemyAll", extra={"Correction": 1500}),
                _f("subState", [0] * 5, target="enemyAll", traits=[3006]),
            ],
        }
    ],
)


@pytest.fixture
def store(tmp_path):
    data = ingest_servants([STUNNER, CHARMER, NUKER])
    path = tmp_path / "f.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("JP", "t", "h", 1, "now", {}))
    s = FactStore(path)
    yield s
    s.close()


def _nos(ms):
    return {m.entity.collection_no for m in ms}


def test_specialization_matches_buff_traits_only(store):
    cat = _catalog()
    assert _nos(find_entities(store, cat, "眩晕")) == {1}
    assert _nos(find_entities(store, cat, "魅惑")) == {2}  # 魅惑不得被说成眩晕
    assert _nos(find_entities(store, cat, "行动不能")) == {1, 2}  # 统称包含全部细分


def test_native_fallback_names_every_visible_function(store):
    cat = _catalog()
    assert cat.effects["buff:donotSkill"].name_zh == "技能封印"
    assert _nos(find_entities(store, cat, "技能封印")) == {1}
    assert _nos(find_entities(store, cat, "HP减少(1)")) == {2}
    # 精选效果命中时不再打原生标签
    stun_fact = ingest_servants([STUNNER]).facts[0]
    assert cat.match(stun_fact) == frozenset({"donotAct", "stun"})


def test_value_field_and_kind(store):
    cat = _catalog()
    [m] = find_entities(store, cat, "宝具特攻", sources=("np",))
    assert [(e.raw_value, e.value) for e in m.evidence] == [(1500, 150.0)]  # 取 Correction，不取 Value
    [m] = find_entities(store, cat, "无视防御", sources=("np",))
    assert [e.value for e in m.evidence] == [None]  # 无视防御没有自身数值，不得带 600%
    assert find_entities(store, cat, "无视防御", sources=("np",), min_value=1) == []


def test_statements_merge_attributes_and_specializations():
    cat = _catalog()
    assert cat.statements(["npDamage", "pierceDefence"]) == [("npDamage", ("pierceDefence",))]
    assert cat.statements(["npDamage", "damageNpSP"]) == [("npDamage", ("damageNpSP",))]
    assert cat.statements(["subState", "subStatePositive"]) == [("subStatePositive", ())]
    assert cat.statements(["donotAct", "stun"]) == [("stun", ())]


def test_ambiguous_alias_requires_clarification(store):
    with pytest.raises(AmbiguousQuery) as info:
        find_entities(store, _catalog(), "强化解除")
    assert {k for k, _ in info.value.candidates} == {"subState", "subStatePositive"}


def test_semantics_validation():
    with pytest.raises(CatalogError, match="不存在的效果"):
        _catalog({"semantics": {"nope": {}}})
    with pytest.raises(CatalogError, match="value_kind"):
        _catalog({"semantics": {"npDamage": {"value_kind": "weird"}}})
    with pytest.raises(CatalogError, match="上级效果不存在"):
        _catalog({"semantics": {"pierceDefence": {"role": "attribute", "parent": "nope"}}})
    with pytest.raises(CatalogError, match="clarify"):
        _catalog({"alias_resolution": {"产星": "first"}})


def test_trigger_effect_value_is_reference():
    cat = _catalog()
    assert cat.effects["commandattackAfterFunction"].value_kind == "reference"


def test_naming_rules():
    traits = {"3006": {"CN": "buff攻击强化"}, "5000": {"CN": None, "NA": "canBeInBattle"}}
    naming = Naming(
        traits,
        {"restriction_type": {"individuality": "仅限特定成员出击"}, "td_effect_flag": {"x": "abc"}},
        {"trait_prefix_strip": ["buff"], "restriction_type": {"myGrandSvt": "冠位从者固定出击"}},
        lambda i: {600700: "某从者"}.get(i),
    )
    assert naming.trait(3006) == "攻击强化"
    assert naming.trait(5000) is None  # 英文内部名不当中文名
    assert naming.trait(600700) == "某从者本人"
    assert naming.traits([3006, 999]) == "攻击强化、特殊特性"  # 无法命名不输出 ID
    assert naming.enum("restriction_type", "myGrandSvt") == "冠位从者固定出击"
    assert naming.enum("td_effect_flag", "x") is None


def test_catalog_fingerprint_tracks_config(tmp_path, monkeypatch):
    cfg = tmp_path / "effect_semantics.json"
    cfg.write_text("{}")
    monkeypatch.setattr(builder, "CATALOG_INPUTS", (cfg,))
    before = builder.catalog_fingerprint()
    cfg.write_text('{"alias_resolution": {"产星": "clarify"}}')
    assert builder.catalog_fingerprint() != before  # 配置变化即使上游数据不变也要重建


def test_extra_stats_persisted(tmp_path):
    path = tmp_path / "s.sqlite"
    build_store(
        path,
        ingest_servants([STUNNER]),
        _catalog(),
        SnapshotMeta("JP", "t", "h", 1, "now", {}),
        extra_stats={"catalog_fingerprint": "abc", "mooncell_revisions": {"servant": 1}},
    )
    st = FactStore(path)
    try:
        stats = st.snapshot()["built_stats"]
        assert stats["catalog_fingerprint"] == "abc" and stats["mooncell_revisions"] == {"servant": 1}
    finally:
        st.close()


def test_debuff_defaults_to_enemy_not_self_demerit(tmp_path):
    """缺陷（E2E 2026-11-29）：「有眩晕的从者」把「自身眩晕」副作用也算进去。减益默认只算作用于敌方。"""
    import copy

    semantics = copy.deepcopy(SEMANTICS)
    for e in semantics["effects"]:
        if e["name"] == "stun":
            e["category"] = "debuff"
    self_stun = _servant(
        4,
        4,
        skills=[
            {
                "id": 41,
                "num": 1,
                "priority": 1,
                "name": "s",
                "functions": [
                    _f(
                        "addState",
                        [0] * 10,
                        buff={"id": 4, "type": "donotAct", "vals": [{"id": 3005}, {"id": 3014}]},
                        target="self",
                    )
                ],
            }
        ],
    )
    cat = _catalog(semantics)
    data = ingest_servants([STUNNER, self_stun])
    path = tmp_path / "f.sqlite"
    build_store(path, data, cat, SnapshotMeta("JP", "t", "h", 1, "now", {}))
    st = FactStore(path)
    try:
        assert _nos(find_entities(st, cat, "眩晕")) == {1}
        assert _nos(find_entities(st, cat, "眩晕", beneficiary="any")) == {1, 4}
    finally:
        st.close()


def test_defence_shorthand_preserves_direction():
    catalog = EffectCatalog.load_default({})
    assert catalog.resolve("降防") == catalog.resolve("减防") == catalog.resolve("防御力下降")
    assert catalog.resolve("加防") == catalog.resolve("防御力提升")
    assert catalog.resolve("降防") != catalog.resolve("加防")
