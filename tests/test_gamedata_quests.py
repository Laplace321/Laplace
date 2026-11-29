"""server/gamedata R2：关卡与敌人数据（内联夹具；真实快照校验无数据时跳过）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.gamedata.catalog import EffectCatalog, ValueUnits
from server.gamedata.ingest import IngestResult
from server.gamedata.query import QueryError, find_quests, get_quest_phase
from server.gamedata.quests import ingest_quests, select_detail_phases
from server.gamedata.snapshot import SnapshotMeta, fetch_quest_phases, load_quest_phases
from server.gamedata.store import FactStore, build_store

WARS = [
    {
        "id": 8396,
        "name": "冠位戴冠戦\nセイバー",
        "originalName": "冠位戴冠戦\nセイバー",
        "spots": [
            {
                "quests": [
                    {
                        "id": 94145400,
                        "name": "冠位解放戦〔セイバー〕",
                        "type": "event",
                        "warId": 8396,
                        "recommendLv": "100",
                        "phases": [1],
                        "phasesWithEnemies": [1],
                    },
                    {
                        "id": 94145410,
                        "name": "冠位認定戦〔セイバー〕",
                        "type": "event",
                        "warId": 8396,
                        "recommendLv": "100★",
                        "phases": [1],
                        "phasesWithEnemies": [1],
                    },
                ]
            }
        ],
    },
    {
        "id": 100,
        "name": "冬木",
        "originalName": "冬木",
        "spots": [
            {
                "quests": [
                    {
                        "id": 93000001,
                        "name": "未確認座標X-A",
                        "type": "free",
                        "warId": 100,
                        "phases": [1, 2, 3],
                        "phasesWithEnemies": [1, 2, 3],
                    }
                ]
            },
            # 同一关卡挂在多个地点时只导入一次
            {
                "quests": [
                    {
                        "id": 93000001,
                        "name": "未確認座標X-A",
                        "type": "free",
                        "warId": 100,
                        "phases": [1, 2, 3],
                        "phasesWithEnemies": [1, 2, 3],
                    }
                ]
            },
            {
                "quests": [
                    {
                        "id": 1000001,
                        "name": "主线",
                        "type": "main",
                        "warId": 100,
                        "phases": [1],
                        "phasesWithEnemies": [1],
                    }
                ]
            },
        ],
    },
]


def _enemy(npc, hp, *, deck="enemy", deck_id=1, shift=None, uid=None, cls="saber"):
    return {
        "uniqueId": uid or npc,
        "deck": deck,
        "deckId": deck_id,
        "npcId": npc,
        "name": "空位・宮本武蔵",
        "lv": 100,
        "hp": hp,
        "atk": 4235,
        "deathRate": 0,
        "chargeTurn": 4,
        "roleType": "servant",
        "traits": [{"id": 100}, {"id": 2000}],
        "enemyScript": {"shift": shift} if shift else {},
        "svt": {"id": 9946120, "className": cls, "attribute": "human"},
        "skills": {"skillId1": 970703, "skillLv1": 1, "skillId2": 0},
        "noblePhantasm": {"noblePhantasmId": 9946121, "noblePhantasmLv": 1},
        "classPassive": {"classPassive": [{"id": 1}], "addPassive": [{"id": 2}]},
    }


DETAILS = {
    (94145400, 1): {
        "individuality": [],
        "restrictions": [
            {
                "restriction": {
                    "id": 94145401,
                    "name": "セイバーのみ\n編成可能",
                    "type": "individuality",
                    "rangeType": "equal",
                    "targetVals": [100],
                    "targetVals2": [],
                },
                "noticeMessage": "〔セイバー〕クラスのみ編成可能",
            }
        ],
        "stages": [
            {
                "wave": 1,
                "enemies": [
                    _enemy(94145400, 306200, deck_id=2, shift=[94145401]),
                    _enemy(94145401, 443990, deck="shift"),
                ],
            }
        ],
    },
    (94145410, 1): {
        "individuality": [],
        "restrictions": [
            {"restriction": {"id": 1, "name": "", "type": "myGrandSvt", "rangeType": "equal", "targetVals": [100]}}
        ],
        "stages": [
            {
                "wave": 1,
                "enemies": [
                    _enemy(94145409, 459300, deck_id=2, shift=[94145410, 94145411, 94145499]),
                    _enemy(94145410, 566470, deck="shift", deck_id=1),
                    _enemy(94145411, 765500, deck="shift", deck_id=2),
                ],
            }
        ],
    },
    (93000001, 1): {
        "individuality": [{"id": 2038}, {"id": 2039}],
        "restrictions": [],
        "stages": [
            {"wave": 1, "enemies": [_enemy(20001, 808, uid=1)]},
            {"wave": 2, "enemies": [_enemy(20001, 808, uid=2), _enemy(20001, 1007, deck_id=2, uid=3)]},
        ],
    },
}

CONFIG = {"warNameContains": ["冠位戴冠戦"], "questTypes": ["free"], "warIds": [], "questIds": []}


@pytest.fixture
def store(tmp_path):
    expected = select_detail_phases(WARS, CONFIG)
    quests = ingest_quests(WARS, DETAILS, expected)
    catalog = EffectCatalog.build({"effects": []}, [], ValueUnits({}, {}, {}, {}))
    path = tmp_path / "facts.sqlite"
    stats = build_store(path, IngestResult(), catalog, SnapshotMeta("JP", "test", "h", 1, "now", {}), quests)
    s = FactStore(path)
    s.stats = stats
    yield s
    s.close()


def test_select_detail_phases_by_war_name_and_type():
    assert select_detail_phases(WARS, CONFIG) == [
        (93000001, 1),
        (93000001, 2),
        (93000001, 3),
        (94145400, 1),
        (94145410, 1),
    ]
    assert select_detail_phases(WARS, {"questIds": [1000001]}) == [(1000001, 1)]


def test_battle_phases_fallback_for_cn_export():
    cn_quest = {"id": 1, "phases": [1, 2, 3], "phasesNoBattle": [2], "phasesWithEnemies": []}
    wars = [
        {"id": 1, "name": "冠位戴冠战\n剑士", "originalName": "冠位戴冠战\n剑士", "spots": [{"quests": [cn_quest]}]}
    ]
    assert select_detail_phases(wars, {"warNameContains": ["冠位戴冠战"]}) == [(1, 1), (1, 3)]


def test_quest_metadata_imported_once_and_searchable(store):
    assert store.stats["quests"] == 4
    assert [q.id for q in find_quests(store, name_contains="冠位")] == [94145400, 94145410]
    assert [q.id for q in find_quests(store, quest_type="free")] == [93000001]
    assert {q.id for q in find_quests(store, with_detail_only=True)} == {94145400, 94145410, 93000001}
    with pytest.raises(QueryError):
        find_quests(store, limit=0)


def test_restriction_and_hp_bars(store):
    view = get_quest_phase(store, 94145400, 1)
    [r] = view.restrictions
    assert (r.type, r.target_vals, r.name) == ("individuality", (100,), "セイバーのみ編成可能")
    [[boss]] = view.waves
    assert boss.hp_bars == (306200, 443990) and boss.total_hp == 750190
    assert boss.enemy.skills == ((970703, 1),) and boss.enemy.noble_phantasm == (9946121, 1)
    assert boss.enemy.passive_ids == (1, 2) and boss.enemy.traits == (100, 2000)


def test_unresolved_shift_is_reported_not_dropped_silently(store):
    view = get_quest_phase(store, 94145410, 1)
    [[boss]] = view.waves
    assert boss.hp_bars == (459300, 566470, 765500)
    assert view.unresolved_shift_npc_ids == (94145499,)
    assert [r.type for r in view.restrictions] == ["myGrandSvt"]


def test_waves_field_traits_and_duplicate_npc(store):
    view = get_quest_phase(store, 93000001, 1)
    assert view.field_traits == (2038, 2039)
    assert [[e.enemy.hp for e in w] for w in view.waves] == [[808], [808, 1007]]


def test_missing_phase_reported_and_query_refuses(store):
    assert store.stats["missing_quest_phases"] == [[93000001, 2], [93000001, 3]]
    with pytest.raises(QueryError, match="尚未同步"):
        get_quest_phase(store, 93000001, 2)
    with pytest.raises(QueryError, match="没有关卡"):
        get_quest_phase(store, 1, 1)


def test_stage_without_enemies_is_reported_as_missing_data(tmp_path):
    # 国服 Atlas 导出：有关卡结构与编队限制，但敌人列表为空
    wars = [{"id": 1, "name": "冠位戴冠战", "spots": [{"quests": [{"id": 5, "name": "国服", "phases": [1]}]}]}]
    details = {(5, 1): {"individuality": [], "restrictions": [], "stages": [{"wave": 1, "enemies": []}]}}
    catalog = EffectCatalog.build({"effects": []}, [], ValueUnits({}, {}, {}, {}))
    path = tmp_path / "cn.sqlite"
    meta = SnapshotMeta("CN", "test", "h", 1, "now", {})
    build_store(path, IngestResult(), catalog, meta, ingest_quests(wars, details, [(5, 1)]))
    st = FactStore(path)
    try:
        with pytest.raises(QueryError, match="未提供敌人明细"):
            get_quest_phase(st, 5, 1)
    finally:
        st.close()


class _Resp:
    def __init__(self, status, text="{}"):
        self.status_code = status
        self.text = text


class _Session:
    def __init__(self):
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        if url.endswith("/2"):
            return _Resp(404)
        return _Resp(200, '{"stages": []}')


def test_fetch_quest_phases_caches_and_reports_failures(tmp_path):
    session = _Session()
    fetched, failed = fetch_quest_phases([(1, 1), (1, 2)], "JP", tmp_path, session=session, workers=1)
    assert (fetched, failed) == (1, [(1, 2)])
    again, _ = fetch_quest_phases([(1, 1)], "JP", tmp_path, session=session, workers=1)
    assert again == 0 and len(session.calls) == 2  # 已缓存的阶段不重复请求
    assert load_quest_phases([(1, 1), (1, 2)], "JP", tmp_path) == {(1, 1): {"stages": []}}


REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_JP.sqlite"


def _real_has_quests() -> bool:
    if not REAL_DB.exists():
        return False
    st = FactStore(REAL_DB)
    try:
        return st.quest_phase(94145400, 1) is not None
    except Exception:
        return False
    finally:
        st.close()


@pytest.mark.skipif(not _real_has_quests(), reason="未构建含关卡明细的本地事实库")
def test_real_saber_coronation_liberation():
    st = FactStore(REAL_DB)
    try:
        view = get_quest_phase(st, 94145400, 1)
        assert any(r.type == "individuality" and 100 in r.target_vals for r in view.restrictions)
        assert view.waves[0][0].hp_bars == (306200, 443990)
    finally:
        st.close()
