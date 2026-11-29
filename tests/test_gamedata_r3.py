"""server/gamedata R3：礼装、灵基/满破版本、查询预设、国服中文名、多层条件触发。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.gamedata.catalog import CatalogError, EffectCatalog, ValueUnits
from server.gamedata.ingest import ingest_equips, ingest_servants
from server.gamedata.query import QueryError, find_entities
from server.gamedata.snapshot import SnapshotMeta, fetch_trigger_skills_recursive
from server.gamedata.store import FactStore, build_store

UNITS = {"funcTypePercentBase": {"gainNp": 100}, "buffTypePercentBase": {}, "buffActionPercentBase": {}}
TRIGGERS = ["delayFunction"]
SCHEMA = {
    "triggerBuffTypes": TRIGGERS,
    "effects": [
        {"name": "gainNp", "funcTypes": ["gainNp"], "buffTypes": [], "aliases_zh": ["充能", "自充"]},
        {"name": "forceInstantDeath", "funcTypes": ["forceInstantDeath"], "buffTypes": []},
        {"name": "delayFunction", "funcTypes": [], "buffTypes": []},
    ],
}
PRESETS = {
    "自充": {"effect": "gainNp", "beneficiary": "self", "aggregate": "sum", "kind": "servant"},
    "初始NP": {"effect": "gainNp", "kind": "ce"},
}


def _sv(*values, **extra):
    return [{"Rate": 1000, "Value": v, **extra} for v in values]


def _func(func_type, target, svals, buff=None):
    return {
        "funcId": 1,
        "funcType": func_type,
        "funcTargetType": target,
        "funcTargetTeam": "playerAndEnemy",
        "buffs": [buff] if buff else [],
        "svals": svals,
    }


def _skill(skill_id, num, priority, functions, **extra):
    return {"id": skill_id, "num": num, "priority": priority, "name": f"s{skill_id}", "functions": functions, **extra}


KALEIDO = {
    "id": 9400340,
    "collectionNo": 34,
    "type": "servantEquip",
    "name": "Kaleidoscope",
    "rarity": 5,
    "flag": "normal",
    "skills": [
        _skill(990067, 1, 1, [_func("gainNp", "self", _sv(8000))], condLimitCount=0),
        _skill(990068, 1, 2, [_func("gainNp", "self", _sv(10000))], condLimitCount=4),
    ],
}
SERVANT = {
    "id": 100100,
    "collectionNo": 34,
    "type": "normal",
    "name": "Same No",
    "originalName": "同号",
    "className": "saber",
    "rarity": 5,
    "skills": [
        _skill(1, 1, 1, [_func("gainNp", "self", _sv(*[2000] * 10))], condLimitCount=0),
        _skill(2, 2, 1, [_func("gainNp", "ptAll", _sv(*[1000] * 10))], condLimitCount=0),
        _skill(3, 3, 1, [_func("gainNp", "self", _sv(*[1000] * 10))], condLimitCount=4),
        _skill(4, 3, 2, [_func("gainNp", "self", _sv(*[3000] * 10))], condLimitCount=3),
        _skill(
            5,
            4,
            1,
            [_func("addState", "enemy", [{"Value": 70, "Value2": 1}] * 10, buff={"id": 9, "type": "delayFunction"})],
        ),
    ],
    "noblePhantasms": [],
    "classPassive": [],
    "appendPassive": [],
}
CHILD_SKILLS = {
    70: {
        "id": 70,
        "functions": [_func("addState", "self", [{"Value": 71, "Value2": 1}], buff={"id": 8, "type": "delayFunction"})],
    },
    71: {"id": 71, "functions": [_func("forceInstantDeath", "self", [{"Rate": 1000}])]},
}


def _catalog(presets=PRESETS):
    return EffectCatalog.build(SCHEMA, SCHEMA["effects"], ValueUnits.load(UNITS, {}), presets)


@pytest.fixture
def store(tmp_path):
    data = ingest_servants(
        [SERVANT],
        {"同号": "映射名"},
        trigger_skills=CHILD_SKILLS,
        trigger_types=TRIGGERS,
        cn_names_by_id={100100: "国服名"},
    )
    ingest_equips([KALEIDO], cn_names_by_id={9400340: "万华镜"}, result=data)
    path = tmp_path / "facts.sqlite"
    stats = build_store(path, data, _catalog(), SnapshotMeta("JP", "test", "h", 1, "now", {}))
    s = FactStore(path)
    s.stats = stats
    yield s
    s.close()


def test_ce_limit_break_variants(store):
    cat = _catalog()
    [full] = find_entities(store, cat, "初始NP")
    assert (full.entity.kind, full.entity.name_cn, full.score) == ("ce", "万华镜", 100.0)
    [base] = find_entities(store, cat, "初始NP", limit_count=0)
    assert base.score == 80.0
    assert find_entities(store, cat, "初始NP", min_value=100, limit_count=0) == []


def test_kind_separates_same_collection_no(store):
    cat = _catalog()
    assert {m.entity.kind for m in find_entities(store, cat, "gainNp")} == {"servant"}
    assert {m.entity.kind for m in find_entities(store, cat, "gainNp", kind="ce")} == {"ce"}
    assert store.stats["servants"] == 1 and store.stats["craft_essences"] == 1


def test_preset_applies_and_explicit_params_win(store):
    cat = _catalog()
    [m] = find_entities(store, cat, "自充")
    assert m.score == 20 + 10 + 30  # 自充 = 受益者含自身 + 合计；版本取最新（技能 3 为 30%）
    [m] = find_entities(store, cat, "自充", aggregate="max")
    assert m.score == 30
    # 「自充」也是 gainNp 的同义词，但预设优先于同义词
    assert cat.resolve_query("自充")[1]["beneficiary"] == "self"
    assert cat.resolve_query("充能") == (cat.effects["gainNp"], {})


def test_invalid_presets_rejected():
    with pytest.raises(CatalogError, match="不存在的效果"):
        _catalog({"x": {"effect": "nope"}})
    with pytest.raises(CatalogError, match="不支持的字段"):
        _catalog({"x": {"effect": "gainNp", "level": 6}})


def test_limit_count_filters_ascension_variants(store):
    cat = _catalog()

    def skill3(**kw):
        [m] = find_entities(store, cat, "gainNp", beneficiary="self", **kw)
        return sorted((e.skill_id, e.value) for e in m.evidence if e.skill_num == 3)

    assert skill3() == [(4, 30.0)]
    assert skill3(limit_count=3) == [(4, 30.0)]
    assert skill3(limit_count=2) == []  # 两个版本都需要更高灵基
    with pytest.raises(QueryError):
        find_entities(store, cat, "gainNp", limit_count=5)


def test_cn_name_prefers_official_id_mapping(store):
    servant = next(e for e in store.entities.values() if e.kind == "servant")
    assert servant.name_cn == "国服名"


def test_nested_triggers_expand_two_levels(store):
    cat = _catalog()
    [m] = find_entities(store, cat, "forceInstantDeath")
    [e] = m.evidence
    assert e.trigger_type == "delayFunction"
    assert store.stats["nested_triggered_facts"] == 1


class _Resp:
    def __init__(self, data):
        self.status_code = 200 if data is not None else 404
        self._data = data

    def json(self):
        return self._data


class _Session:
    def __init__(self):
        self.headers = {}
        self.requested = []

    def get(self, url, params=None, timeout=None):
        skill_id = int(url.rsplit("/", 1)[1])
        self.requested.append(skill_id)
        return _Resp(CHILD_SKILLS.get(skill_id))


def test_recursive_trigger_fetch_follows_children():
    session = _Session()
    found, missing = fetch_trigger_skills_recursive([SERVANT, KALEIDO], TRIGGERS, "JP", session)
    assert set(found) == {70, 71} and missing == []
    assert sorted(session.requested) == [70, 71]


REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_JP.sqlite"
REAL_ACTIONS = Path(__file__).resolve().parents[1] / "server" / "data" / "raw" / "JP" / "NiceBuffList.ActionList.json"


def _real_has_ce() -> bool:
    if not (REAL_DB.exists() and REAL_ACTIONS.exists()):
        return False
    st = FactStore(REAL_DB)
    try:
        return any(e.kind == "ce" for e in st.entities.values())
    except Exception:
        return False
    finally:
        st.close()


@pytest.mark.skipif(not _real_has_ce(), reason="未构建含礼装的本地事实库")
def test_real_kaleidoscope():
    st = FactStore(REAL_DB)
    cat = EffectCatalog.load_default(json.loads(REAL_ACTIONS.read_text(encoding="utf-8")))
    try:
        scores = {
            lc: next(m.score for m in find_entities(st, cat, "初始NP", limit_count=lc) if m.entity.collection_no == 34)
            for lc in (0, None)
        }
        assert scores == {0: 80.0, None: 100.0}
    finally:
        st.close()
