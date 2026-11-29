"""server/gamedata 原型：效果目录、原生事实与通用查询。

全部使用内联夹具，不依赖网络与本地快照；真实快照校验见末尾（无快照时跳过）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.gamedata.catalog import CatalogError, EffectCatalog, ValueUnits
from server.gamedata.ingest import ingest_servants
from server.gamedata.query import QueryError, find_entities
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store
from server.gamedata.targets import target_spec
from server.sync_chaldea import extract_value_units

# ── 夹具 ────────────────────────────────────────────────────

UNITS = {
    "funcTypePercentBase": {"gainNp": 100, "gainMultiplyNp": 10},
    "buffTypePercentBase": {},
    "buffActionPercentBase": {"commandAtk": 10, "atk": 10},
}
BUFF_ACTIONS = {
    "commandAtk": {"plusTypes": ["upCommandall"], "minusTypes": ["downCommandall"]},
    "atk": {"plusTypes": ["upAtk"], "minusTypes": ["downAtk"]},
}
SCHEMA = {
    "triggerBuffTypes": ["commandattackAfterFunction"],
    "effects": [
        {"name": "gainNp", "funcTypes": ["gainNp", "gainMultiplyNp"], "buffTypes": [], "aliases_zh": ["充能"]},
        {"name": "gainStar", "funcTypes": ["gainStar"], "buffTypes": [], "aliases_zh": ["产星"]},
        {"name": "upAtk", "funcTypes": [], "buffTypes": ["upAtk"], "aliases_zh": ["加攻"]},
        {
            "name": "upBuster",
            "funcTypes": [],
            "buffTypes": ["upCommandall"],
            "validate": {"type": "buff_ckSelfIndv_contains", "traitValue": 4002},
            "aliases_zh": ["红魔放"],
        },
        {"name": "commandattackAfterFunction", "funcTypes": [], "buffTypes": [], "aliases_zh": ["出卡后触发"]},
        {"name": "damageBoost", "composite": True, "includes": ["upAtk", "upBuster"], "aliases_zh": ["增伤"]},
    ],
}


def _sv(*values, **extra):
    return [{"Rate": 1000, "Value": v, **extra} for v in values]


def _func(func_type, target, svals, *, buff=None, team="playerAndEnemy", **extra):
    return {
        "funcId": 1,
        "funcType": func_type,
        "funcTargetType": target,
        "funcTargetTeam": team,
        "buffs": [buff] if buff else [],
        "svals": svals,
        **extra,
    }


def _skill(skill_id, num, priority, functions, **extra):
    return {"id": skill_id, "num": num, "priority": priority, "name": f"s{skill_id}", "functions": functions, **extra}


def _servant(svt_id, no, *, skills=(), nps=(), name="X"):
    return {
        "id": svt_id,
        "collectionNo": no,
        "type": "normal",
        "name": name,
        "originalName": name,
        "className": "saber",
        "rarity": 5,
        "skills": list(skills),
        "noblePhantasms": list(nps),
        "classPassive": [],
        "appendPassive": [],
    }


LANLING_BASE = _skill(543350, 2, 1, [_func("gainNp", "ptOne", _sv(*range(1000, 2100, 100))[:10])])
LANLING_UP = _skill(
    543450,
    2,
    2,
    [_func("gainNp", "ptOne", _sv(2000, 2100, 2200, 2300, 2400, 2500, 2600, 2700, 2800, 3000))],
    strengthStatus=99,
    condQuestId=94140751,
)
JASON = _skill(633452, 3, 1, [_func("gainNp", "ptOther", _sv(*[2000] * 10))])
GILLES_NP = {
    "id": 900,
    "num": 1,
    "priority": 101,
    "name": "np",
    "functions": [
        {
            **_func("gainNp", "ptAll", _sv(3000, 3000, 3000, 3000, 3000)),
            "svals2": _sv(*[3000] * 5),
        }
    ],
}
BIG_NP = {
    "id": 901,
    "num": 1,
    "priority": 101,
    "name": "np",
    "functions": [_func("gainNp", "self", _sv(*[5000] * 5))],
}
TRIGGER_PARENT = _skill(
    700,
    1,
    1,
    [
        _func(
            "addStateShort",
            "self",
            [{"Rate": 1000, "Value": 9999, "Value2": lv} for lv in range(1, 11)],
            buff={"id": 1, "type": "commandattackAfterFunction"},
        ),
        _func("gainNp", "self", _sv(*[1000] * 10)),
    ],
)
TRIGGER_CHILD = {9999: {"id": 9999, "functions": [_func("gainNp", "self", _sv(*range(100, 1100, 100)))]}}
BUSTER = _skill(
    800,
    1,
    1,
    [
        _func(
            "addState", "ptAll", _sv(*[300] * 10), buff={"id": 2, "type": "upCommandall", "ckSelfIndv": [{"id": 4002}]}
        )
    ],
)
QUICK_AS_BUSTER_TYPE = _skill(
    801,
    2,
    1,
    [_func("addState", "self", _sv(*[300] * 10), buff={"id": 3, "type": "upCommandall", "ckSelfIndv": [4003]})],
)
MYSTERY = _skill(802, 3, 1, [_func("gainNp", "ptBrandNewTarget", _sv(*[5000] * 10))])


def _catalog(schema=SCHEMA):
    return EffectCatalog.build(schema, schema["effects"], ValueUnits.load(UNITS, BUFF_ACTIONS))


@pytest.fixture
def store(tmp_path):
    servants = [
        _servant(1, 227, skills=[LANLING_UP, LANLING_BASE], name="Lanling"),  # 故意强化版在前
        _servant(2, 254, skills=[JASON], name="Jason"),
        _servant(3, 32, nps=[GILLES_NP], name="Gilles"),
        _servant(4, 463, nps=[BIG_NP], name="Big"),
        _servant(5, 500, skills=[TRIGGER_PARENT, BUSTER, QUICK_AS_BUSTER_TYPE, MYSTERY], name="Mixed"),
    ]
    data = ingest_servants(servants, trigger_skills=TRIGGER_CHILD, trigger_types=SCHEMA["triggerBuffTypes"])
    path = tmp_path / "facts.sqlite"
    stats = build_store(path, data, _catalog(), SnapshotMeta("JP", "test", "h", 1, "now", {}))
    s = FactStore(path)
    s.stats = stats
    yield s
    s.close()


def _nos(matches):
    return {m.entity.collection_no for m in matches}


# ── 单位表同步 ────────────────────────────────────────────


def test_extract_value_units_from_dart(tmp_path):
    dart = tmp_path / "const_data.dart"
    dart.write_text(
        "const kBuffActionPercentTypes = {\n  BuffAction.atk: 10,\n  BuffAction.turnendNp: 100,\n};\n"
        "const kBuffTypePercentType = <BuffType, int>{\n  BuffType.gutsRatio: 10,\n};\n"
        "const kFuncValPercentType = <FuncType, int>{\n  FuncType.gainNp: 100,\n  FuncType.damageNp: 10,\n};\n"
    )
    units = extract_value_units(dart)
    assert units["funcTypePercentBase"] == {"gainNp": 100, "damageNp": 10}
    assert units["buffActionPercentBase"]["turnendNp"] == 100
    assert units["buffTypePercentBase"] == {"gutsRatio": 10}


def test_extract_value_units_missing_table_raises(tmp_path):
    dart = tmp_path / "const_data.dart"
    dart.write_text("const kFuncValPercentType = <FuncType, int>{ FuncType.gainNp: 100 };")
    with pytest.raises(ValueError):
        extract_value_units(dart)


# ── 效果目录 ──────────────────────────────────────────────


def test_unknown_validate_rule_fails_at_load():
    schema = {**SCHEMA, "effects": [{"name": "x", "funcTypes": ["f"], "validate": {"type": "brand_new_rule"}}]}
    with pytest.raises(CatalogError, match="未知的 validate 规则"):
        _catalog(schema)


def test_validate_rule_missing_param_fails():
    schema = {**SCHEMA, "effects": [{"name": "x", "buffTypes": ["b"], "validate": {"type": "buff_ckOpIndv_contains"}}]}
    with pytest.raises(CatalogError, match="缺少参数"):
        _catalog(schema)


def test_composite_cycle_and_dangling_reference_fail():
    cyc = {
        **SCHEMA,
        "effects": [
            {"name": "a", "composite": True, "includes": ["b"]},
            {"name": "b", "composite": True, "includes": ["a"]},
        ],
    }
    with pytest.raises(CatalogError, match="循环"):
        _catalog(cyc)
    dangling = {**SCHEMA, "effects": [{"name": "a", "composite": True, "includes": ["nope"]}]}
    with pytest.raises(CatalogError, match="不存在"):
        _catalog(dangling)


def test_unmatchable_effect_reported_and_trigger_type_matchable():
    schema = {**SCHEMA, "effects": [*SCHEMA["effects"], {"name": "orphan", "funcTypes": [], "buffTypes": []}]}
    cat = _catalog(schema)
    assert cat.diagnostics["unmatchable"] == ["orphan"]
    assert cat.effects["commandattackAfterFunction"].buff_types == frozenset({"commandattackAfterFunction"})


def test_resolve_alias_and_expand_composite():
    cat = _catalog()
    assert cat.resolve("红魔放").key == "upBuster"
    assert cat.expand("damageBoost") == frozenset({"upAtk", "upBuster"})
    with pytest.raises(KeyError):
        cat.resolve("不存在的效果")


def test_units_follow_func_type_and_buff_action():
    cat = _catalog()
    [np_fact] = ingest_servants([_servant(1, 1, nps=[GILLES_NP])]).facts
    assert cat.to_percent(np_fact, 3000) == 30.0
    multiply = ingest_servants(
        [_servant(1, 1, skills=[_skill(1, 1, 1, [_func("gainMultiplyNp", "self", _sv(1000))])])]
    ).facts[0]
    assert cat.to_percent(multiply, 1000) == 100.0  # 同属 gainNp 效果，但基数为 10
    buster = ingest_servants([_servant(1, 1, skills=[BUSTER])]).facts[0]
    assert cat.to_percent(buster, 300) == 30.0  # upCommandall → BuffAction.commandAtk → 10
    star = ingest_servants([_servant(1, 1, skills=[_skill(1, 1, 1, [_func("gainStar", "self", _sv(10))])])]).facts[0]
    assert not cat.is_percent(star) and cat.to_percent(star, 10) == 10.0
    assert cat.to_percent(star, None) is None


def test_validate_distinguishes_card_color():
    cat = _catalog()
    facts = ingest_servants([_servant(1, 1, skills=[BUSTER, QUICK_AS_BUSTER_TYPE])]).facts
    assert [cat.match(f) for f in facts] == [frozenset({"upBuster"}), frozenset()]


# ── 原生事实 ──────────────────────────────────────────────


def test_target_semantics_are_explicit():
    assert target_spec("ptOther").includes_self is False
    assert target_spec("ptOne").includes_self is True and target_spec("ptOne").selectable
    assert target_spec("ptAll").scope == "all"
    unknown = target_spec("ptBrandNewTarget")
    assert not unknown.known and unknown.includes_self is None


def test_ingest_keeps_all_variants_and_levels():
    data = ingest_servants([_servant(1, 227, skills=[LANLING_UP, LANLING_BASE])])
    assert {(v.id, v.priority) for v in data.variants} == {(543350, 1), (543450, 2)}
    up = next(f for f in data.facts if f.owner_id == 543450)
    assert (up.value_at(level=1), up.value_at(level=6), up.value_at(level=10)) == (2000, 2500, 3000)


def test_np_values_are_np_level_by_overcharge_matrix():
    [fact] = ingest_servants([_servant(1, 1, nps=[GILLES_NP])]).facts
    assert len(fact.values) == 2 and fact.value_at(np_level=5, overcharge=2) == 3000
    assert fact.value_at(np_level=1, overcharge=5) is None  # 缺失 ≠ 0


def test_trigger_child_values_follow_parent_value2():
    data = ingest_servants(
        [_servant(1, 1, skills=[TRIGGER_PARENT])],
        trigger_skills=TRIGGER_CHILD,
        trigger_types=SCHEMA["triggerBuffTypes"],
    )
    child = next(f for f in data.facts if f.trigger)
    assert child.trigger.buff_type == "commandattackAfterFunction" and child.trigger.skill_id == 9999
    assert (child.value_at(level=1), child.value_at(level=10)) == (100, 1000)


def test_missing_trigger_skill_is_reported():
    data = ingest_servants([_servant(1, 1, skills=[TRIGGER_PARENT])], trigger_types=SCHEMA["triggerBuffTypes"])
    assert data.missing_trigger_skills == {9999}


# ── 通用查询 ──────────────────────────────────────────────


def test_np_charge_threshold_uses_catalog_unit(store):
    # 旧实现中两个入口分别 ×100 / ×10，同一问题返回 2 名与 43 名；30% 的宝具被误收
    assert _nos(find_entities(store, _catalog(), "gainNp", sources=("np",), min_value=50)) == {463}
    assert _nos(find_entities(store, _catalog(), "充能", sources=("np",), min_value=30)) == {32, 463}


def test_variant_selection_is_order_independent(store):
    cat = _catalog()

    def lanling(**kw):
        [m] = [
            m for m in find_entities(store, cat, "gainNp", sources=("active",), **kw) if m.entity.collection_no == 227
        ]
        return [(e.skill_id, e.value) for e in m.evidence]

    assert lanling(level=6) == [(543450, 25.0)]
    assert lanling(level=6, variant="base") == [(543350, 15.0)]
    assert len(lanling(variant="all")) == 2


def test_beneficiary_self_excludes_party_other(store):
    cat = _catalog()
    assert 254 in _nos(find_entities(store, cat, "gainNp", sources=("active",)))
    self_charge = _nos(find_entities(store, cat, "gainNp", sources=("active",), beneficiary="self"))
    assert 254 not in self_charge and 227 in self_charge  # ptOne 可以选自己
    assert 254 in _nos(find_entities(store, cat, "gainNp", sources=("active",), beneficiary="other_ally"))


def test_sum_aggregation_excludes_triggered_effects(store):
    cat = _catalog()
    [m] = [
        m
        for m in find_entities(store, cat, "gainNp", sources=("active",), beneficiary="self", aggregate="sum")
        if m.entity.collection_no == 500
    ]
    assert m.score == 10.0  # 只计直接 10%；攻击后触发的 10% 列为证据但不相加
    assert {e.trigger_type for e in m.evidence} == {None, "commandattackAfterFunction"}
    no_trigger = find_entities(store, cat, "gainNp", sources=("active",), include_triggered=False)
    assert all(e.trigger_type is None for m in no_trigger for e in m.evidence)


def test_unknown_target_excluded_by_default_and_reported(store):
    cat = _catalog()
    [m] = [
        m
        for m in find_entities(store, cat, "gainNp", sources=("active",), include_unknown_target=True)
        if m.entity.collection_no == 500
    ]
    assert any(e.target_type == "ptBrandNewTarget" for e in m.evidence)
    [m] = [m for m in find_entities(store, cat, "gainNp", sources=("active",)) if m.entity.collection_no == 500]
    assert all(e.target_type != "ptBrandNewTarget" for e in m.evidence)
    assert store.stats["unknown_targets"] == {"ptBrandNewTarget": 1}


def test_composite_and_card_color_query(store):
    cat = _catalog()
    assert _nos(find_entities(store, cat, "红魔放", beneficiary="all_allies", min_value=30)) == {500}
    assert 500 in _nos(find_entities(store, cat, "增伤"))


def test_invalid_query_parameters(store):
    cat = _catalog()
    with pytest.raises(QueryError):
        find_entities(store, cat, "不存在")
    with pytest.raises(QueryError):
        find_entities(store, cat, "gainNp", level=11)
    with pytest.raises(QueryError):
        find_entities(store, cat, "gainNp", sources=("mystery",))


# ── 真实快照（本地已构建时运行） ─────────────────────────────

REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_JP.sqlite"
REAL_ACTIONS = Path(__file__).resolve().parents[1] / "server" / "data" / "raw" / "JP" / "NiceBuffList.ActionList.json"


@pytest.mark.skipif(not (REAL_DB.exists() and REAL_ACTIONS.exists()), reason="未构建本地事实库")
def test_real_snapshot_known_cases():
    st = FactStore(REAL_DB)
    cat = EffectCatalog.load_default(json.loads(REAL_ACTIONS.read_text(encoding="utf-8")))
    try:
        [lan] = [
            m for m in find_entities(st, cat, "gainNp", sources=("active",), level=6) if m.entity.collection_no == 227
        ]
        assert [(e.skill_id, e.target_type, e.value) for e in lan.evidence] == [(543450, "ptOne", 25.0)]
        [jason] = [m for m in find_entities(st, cat, "gainNp", sources=("active",)) if m.entity.collection_no == 254]
        assert {e.target_type for e in jason.evidence} == {"ptOther"}
        assert 32 not in _nos(find_entities(st, cat, "gainNp", sources=("np",), min_value=50))
        assert st.snapshot()["built_stats"]["unknown_targets"] == {}
    finally:
        st.close()
