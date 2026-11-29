"""R6.2 首回合 NP（ADR-034 独立实现）。

场景 × 缺陷：
- 正例：礼装开场（满破 / 未满破）、附加技能 2、自身 / 全体 / 可选单体充能按作用对象分配、
  魔术礼装充能、换人后后排技能、按实际操作重放
- 反例：可选单体充能重复给多人；「除自己外」充能给到自己；条件触发充能被当作立即充能；
  后排从者未换人就放技能；超过 NP 槽上限
"""

from __future__ import annotations

import pytest

from server.calc.np import GAUGE_MAX, NpMember, ReplayAction, first_turn_np, replay_first_turn
from server.gamedata.content import ContentIngestResult, ingest_content
from server.gamedata.ingest import ingest_equips, ingest_servants
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store
from tests.test_gamedata_query_ir import _catalog


def _np(target, values):
    return {
        "funcId": 1,
        "funcType": "gainNp",
        "funcTargetType": target,
        "funcTargetTeam": "playerAndEnemy",
        "buffs": [],
        "svals": [{"Rate": 1000, "Value": v} for v in values],
    }


def _lv(lo, hi):
    return [lo + (hi - lo) * i // 10 for i in range(9)] + [hi]


def _svt(sid, skills, append2=None):
    return {
        "id": sid,
        "collectionNo": sid,
        "type": "normal",
        "name": f"S{sid}",
        "className": "caster",
        "rarity": 5,
        "cost": 16,
        "skills": [
            {"id": sid * 10 + i, "num": i, "priority": 1, "name": f"K{i}", "functions": fns}
            for i, fns in enumerate(skills, 1)
        ],
        "noblePhantasms": [],
        "classPassive": [],
        "appendPassive": [
            {
                "num": 101,
                "priority": 0,
                "skill": {"id": sid * 100 + 1, "num": 101, "name": "魔力装填", "functions": [_np("self", append2)]},
            }
        ]
        if append2
        else [],
    }


ATTACKER = _svt(1, [[_np("self", _lv(2000, 3000))]], append2=_lv(1000, 2000))
SUPPORT_A = _svt(2, [[_np("ptOne", _lv(3000, 5000))], [_np("ptAll", _lv(1000, 2000))]])
SUPPORT_B = _svt(3, [[_np("ptOther", _lv(1000, 2000))]])
BACKUP = _svt(4, [[_np("ptOne", _lv(2000, 3000))]])
KALEIDO = {
    "id": 9400340,
    "collectionNo": 34,
    "type": "servantEquip",
    "name": "万华镜",
    "rarity": 5,
    "cost": 12,
    "skills": [
        {"id": 990067, "num": 1, "priority": 1, "name": "k", "condLimitCount": 0, "functions": [_np("self", [8000])]},
        {"id": 990068, "num": 1, "priority": 2, "name": "k", "condLimitCount": 4, "functions": [_np("self", [10000])]},
    ],
}
PLUGSUIT = {
    "id": 20,
    "name": "战斗服",
    "maxLv": 10,
    "skills": [
        {"id": 1, "name": "全体强化", "functions": [{"funcType": "addStateShort"}]},
        {"id": 2, "name": "Gandr", "functions": [{"funcType": "addState"}]},
        {"id": 3, "name": "Order Change", "functions": [{"funcType": "replaceMember"}]},
    ],
}
ATLAS = {
    "id": 30,
    "name": "协会制服",
    "maxLv": 10,
    "skills": [
        {"id": 4, "name": "全体回复", "functions": []},
        {
            "id": 5,
            "name": "灵子转让",
            "functions": [{"funcType": "gainNp", "funcTargetType": "ptOne", "svals": [{"Value": 2000}] * 10}],
        },
    ],
}


@pytest.fixture
def store(tmp_path):
    data = ingest_servants(
        [ATTACKER, SUPPORT_A, SUPPORT_B, BACKUP], cn_names_by_id={1: "主力", 2: "辅助甲", 3: "辅助乙", 4: "后排"}
    )
    ingest_equips([KALEIDO], cn_names_by_id={9400340: "万华镜"}, result=data)
    content = ingest_content(mystic_codes=[PLUGSUIT, ATLAS], result=ContentIngestResult())
    path = tmp_path / "cn.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}), None, content)
    st = FactStore(path)
    yield st
    st.close()


def _sources(member):
    return {s.label.split("：")[0].split("「")[0]: s.percent for s in member.sources}


def test_target_semantics(store):
    team = [NpMember(0, 1), NpMember(1, 2), NpMember(2, 3)]
    r = first_turn_np(store, team)
    main = r.members[0]
    # 自身 30 + 甲单体 50 + 甲全体 20 + 乙「除自己外」20
    assert main.total == 120
    assert r.members[1].total == 20 + 20  # 甲：自己的全体 20 + 乙给其他人 20（单体只给主力）
    assert r.members[2].total == 20  # 乙：只收到甲的全体 20，自己的「除自己外」不给自己


def test_start_np_ce_and_append(store):
    team = [NpMember(0, 1, ce_id=9400340, append2_level=10)]
    assert first_turn_np(store, team).attacker_np == 100 + 20 + 30
    team = [NpMember(0, 1, ce_id=9400340, ce_limit_break=False, append2_level=1)]
    assert first_turn_np(store, team).attacker_np == 80 + 10 + 30


def test_skill_levels(store):
    team = [NpMember(0, 1, skill_levels=(1, 10, 10))]
    assert first_turn_np(store, team).attacker_np == 20


def test_mystic_code_charge(store):
    team = [NpMember(0, 1), NpMember(1, 2)]
    r = first_turn_np(store, team, mystic_code_id=30)
    assert r.attacker_np == 30 + 50 + 20 + 20


def test_order_change_brings_backup_skills(store):
    team = [NpMember(0, 1), NpMember(1, 2), NpMember(2, 3), NpMember(3, 4)]
    without = first_turn_np(store, team, mystic_code_id=30)
    with_oc = first_turn_np(store, team, mystic_code_id=20)
    assert without.swap is None
    assert with_oc.swap is not None and with_oc.swap[1] == 3
    assert with_oc.attacker_np == 120 + 30  # 换上后排再给主力单体 30
    no_backup = first_turn_np(store, team[:3], mystic_code_id=20)
    assert no_backup.swap is None and no_backup.attacker_np == 120


def test_gauge_cap(store):
    team = [NpMember(0, 1, ce_id=9400340, append2_level=10), NpMember(1, 2), NpMember(2, 2), NpMember(3, 4)]
    r = first_turn_np(store, team, mystic_code_id=20)
    assert r.attacker_np == GAUGE_MAX


def test_attacker_must_be_front(store):
    with pytest.raises(ValueError):
        first_turn_np(store, [NpMember(0, 1), NpMember(3, 2)], attacker=3)


def test_replay_follows_recorded_targets(store):
    team = [NpMember(0, 1), NpMember(1, 2), NpMember(2, 3), NpMember(3, 4)]
    actions = [
        ReplayAction(1, 0, 2),  # 甲的单体充能给了乙（不是主力）
        ReplayAction(None, 2, 0),  # 换人：前排 2 ↔ 后排 1
        ReplayAction(1, 0, 0),  # 换上来的后排给主力 30
    ]
    r = replay_first_turn(store, team, actions, mystic_code_id=20, swaps=[(1, 0)])
    assert r[0].total == 30  # 主力：只有后排给的 30（自己的技能没放）
    assert r[2].total == 50  # 乙收到甲的单体 50
    assert 1 not in r and 3 in r  # 甲已换下，后排已上场


REAL_DB = __import__("pathlib").Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_CN.sqlite"


@pytest.mark.skipif(not REAL_DB.exists(), reason="未构建本地事实库")
def test_real_double_skadi_plugsuit():
    st = FactStore(REAL_DB)
    try:
        if not any(sk.np_charges for mc in st.mystic_codes() if mc for sk in mc.skills):
            pytest.skip("本地事实库尚未包含魔术礼装充能（需重新构建）")
        team = [NpMember(0, 104900, ce_id=9400480), NpMember(1, 503900), NpMember(2, 503900), NpMember(3, 501900)]
        r = first_turn_np(st, team, mystic_code_id=20)
        assert r.swap == (1, 3) and r.attacker_np == 200
    finally:
        st.close()


def test_np_ready_threshold_is_99_percent():
    """Laplace 2026-11-29：游戏中 99% 会近似为 100% 而可以开宝具；OC 档位仍按 100% / 200% / 300%。"""
    from server.calc import battle
    from server.calc.np import NP_READY_PCT

    assert NP_READY_PCT == 99 and battle.NP_READY == 9900 and battle.NP_UNIT == 10000


# ── 分享队伍重放：按记录的技能版本（2026-11-29 修复：曾一律取最新版本） ──

UPGRADED = {
    **_svt(5, []),
    "skills": [
        {"id": 51, "num": 1, "priority": 1, "name": "旧版", "functions": [_np("self", _lv(1000, 1000))]},
        {"id": 52, "num": 1, "priority": 2, "name": "新版", "functions": [_np("self", _lv(3000, 3000))]},
    ],
}


@pytest.fixture
def variant_store(tmp_path):
    data = ingest_servants([UPGRADED], cn_names_by_id={5: "多版本"})
    path = tmp_path / "jp.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("JP", "t", "h", 1, "now", {}), None, ContentIngestResult())
    st = FactStore(path)
    yield st
    st.close()


def test_replay_uses_recorded_skill_version(variant_store):
    act = [ReplayAction(0, 0, 0)]
    assert replay_first_turn(variant_store, [NpMember(0, 5)], act)[0].total == 30  # 未记录版本：取最新
    recorded = NpMember(0, 5, skill_ids=(51, None, None))
    assert replay_first_turn(variant_store, [recorded], act)[0].total == 10  # 按记录的旧版本
    unknown = NpMember(0, 5, skill_ids=(999, None, None))
    assert replay_first_turn(variant_store, [unknown], act)[0].total == 30  # 记录的版本不在库中：退回最新
