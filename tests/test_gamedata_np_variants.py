"""QA-01: 查询宝具候选独立于历史宝具和计算器事实。"""

import json
import sqlite3
from pathlib import Path

import pytest

from server.gamedata.catalog import EffectCatalog
from server.gamedata.ingest import ingest_servants
from server.gamedata.model import NpFormAvailability
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store

_RAW = Path(__file__).resolve().parents[1] / "server/data/raw"


def _build(path, servants):
    build_store(
        path,
        ingest_servants(iter(servants)),
        EffectCatalog.load_default({}),
        SnapshotMeta("JP", "test", "hash", 1, "now", {}),
    )


@pytest.mark.parametrize("region,filename", [("JP", "nice_servant_lang_en.json"), ("CN", "nice_servant.json")])
def test_snapshot_reachable_np_variants(tmp_path, region, filename):
    raw_path = _RAW / region / filename
    if not raw_path.exists():
        pytest.skip(f"missing local Atlas {region} snapshot")
    raw = json.loads(raw_path.read_text())
    path = tmp_path / "np.sqlite"
    _build(path, raw)
    store = FactStore(path)
    try:
        assert store.has_canonical_np_variants
        assert set(store.entities) == {s["id"] for s in raw if s["type"] in {"normal", "heroine"} and s["collectionNo"]}
        expected = {
            2300600: {2300601: ("1", "attackEnemyAll"), 2300698: ("1", "support")},
            205000: {205001: ("2", "attackEnemyOne"), 205002: ("1", "attackEnemyAll")},
            304800: {304801: ("1", "attackEnemyOne"), 304802: ("2", "attackEnemyAll")},
            200100: {200102: ("2", "attackEnemyAll"), 200197: ("1", "attackEnemyAll")},
            2501400: {2501401: ("1", "support"), 2501501: ("1", "attackEnemyAll")},
            1100900: {
                1100901: ("1", "attackEnemyAll"),
                1100997: ("2", "attackEnemyAll"),
                1100998: ("3", "attackEnemyAll"),
            },
        }
        for servant, expected_variants in expected.items():
            variants = store.query_np_variants(servant)
            assert {v.id: (v.td_card, *v.td_effect_flags) for v in variants} == expected_variants
            assert {f.owner_id for f, _ in store.query_np_facts(servant)} == set(expected_variants)
            assert all(v.entity_id == servant and v.np_form_availability for v in variants)

        assert {v.id for v in store.query_np_variants(600700)} == {600702}  # Hyde cannot cast either placeholder
        assert {v.id for v in store.query_np_variants(106000)} == {106001}  # story placeholder 106099
        assert (200100, "np", 200198) in store.variants  # pre-strengthening switch preserved for legacy
        assert (2501400, "np", 2501501) not in store.variants
        assert 2501500 not in store.entities and not store.query_np_variants(2501500)
        assert not any(f.owner_id == 2501501 for f, _ in store.facts_of_entity(2501400))
        assert any(
            f.owner_id == 2501501 and f.func_type.startswith("damageNp") for f, _ in store.query_np_facts(2501400)
        )
        aoko_form = next(v for v in store.query_np_variants(2501400) if v.id == 2501501)
        assert NpFormAvailability(1, 2501500, 1) in aoko_form.np_form_availability
        for servant, transformed_np in [(205000, 205002), (304800, 304802)]:
            transformed = next(v for v in store.query_np_variants(servant) if v.id == transformed_np)
            assert NpFormAvailability(4, servant, 3) in transformed.np_form_availability
            assert all(a.initial_limit_count != 1 for a in transformed.np_form_availability)
    finally:
        store.close()


def _np(np_id, priority, *funcs, **extra):
    return {
        "id": np_id,
        "num": 1,
        "priority": priority,
        "functions": list(funcs) or [{"funcType": "damageNp", "svals": [{"Value": 1000}]}],
        **extra,
    }


def _servant(eid, collection, *nps):
    return {
        "id": eid,
        "collectionNo": collection,
        "type": "normal",
        "noblePhantasms": list(nps),
        "limits": [{"limitCount": 0}, {"limitCount": 3}],
    }


def _transform(target, kind="self", **sval):
    return {"funcType": "transformServant", "funcTargetType": kind, "svals": [{"Value": target, **sval}]}


def test_transform_edges_from_available_sources_only(tmp_path):
    root = _servant(
        100,
        1,
        _np(101, 101, _transform(400)),  # superseded NP cannot make its form reachable
        _np(102, 102, _transform(200), _transform(400, "enemy"), _transform(400, Rate=0)),
        _np(
            103,
            103,
            _transform(400),
            releaseConditions=[
                {"condType": "equipWithTargetCostume", "condTargetId": 999, "condNum": 3, "condGroup": 0},
                {"condType": "unknownGate", "condGroup": 1},
            ],
        ),
    )
    root["svtChange"] = [{"battleSvtId": 400}]
    root["skills"] = [
        {"id": 105, "num": 1, "priority": 1, "functions": [_transform(400)]},
        {"id": 106, "num": 1, "priority": 2, "functions": []},
    ]
    second = _servant(200, 0, _np(201, 101, _transform(300, SetLimitCount=3)))
    third = _servant(300, 0, _np(301, 101, _transform(100)))  # cycle
    unreachable = _servant(400, 0, _np(401, 101))
    path = tmp_path / "np.sqlite"
    _build(path, [unreachable, third, second, root])
    store = FactStore(path)
    try:
        assert tuple(store.entities) == (100,)
        assert tuple(v.id for v in store.query_np_variants(100)) == (102, 201, 301)
        assert store.query_np_variants(100)[-1].np_form_availability == (
            NpFormAvailability(0, 300, 3),
            NpFormAvailability(3, 300, 3),
        )
    finally:
        store.close()


def test_legacy_db_fallback_is_not_canonical(tmp_path):
    servant = _servant(100, 1, _np(101, 101), _np(102, 102, _transform(200)))
    path = tmp_path / "legacy.sqlite"
    _build(path, [servant, _servant(200, 0, _np(201, 101))])
    with sqlite3.connect(path) as conn:
        for table in ("query_np_variant", "query_np_form_fact", "query_np_effect_tag"):
            conn.execute(f"DROP TABLE {table}")
    store = FactStore(path)
    try:
        assert not store.has_canonical_np_variants
        assert [v.id for v in store.query_np_variants(100)] == [102]
        assert not store.query_np_variants(100)[0].np_form_availability
        assert {f.owner_id for f, _ in store.query_np_facts(100)} == {102}
        assert store.query_np_variants(999) == store.query_np_facts(999) == ()
    finally:
        store.close()
