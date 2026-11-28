"""R6.3f 活动特攻：从者活动加成（extraPassive）与只在特定关卡生效的函数（funcquestTvals）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.calc.attack import event_bonus_applies
from server.gamedata.ingest import event_bonuses
from server.gamedata.model import EventBonus

ROOT = Path(__file__).resolve().parents[1]


def _svt():
    def skill(sid, event_id, func, buff, value, tvals, started=0, ended=0):
        return {
            "id": sid,
            "name": f"技能{sid}",
            "extraPassive": [{"eventId": event_id, "startedAt": started, "endedAt": ended}],
            "functions": [
                {
                    "funcType": func,
                    "buffs": [{"type": buff, "ckOpIndv": []}] if buff else [],
                    "svals": [{"Value": value}],
                    "funcquestTvals": [{"id": t} for t in tvals],
                }
            ],
        }

    return {
        "extraPassive": [
            skill(1, 80301, "addStateShort", "upDamage", 200, [94000109]),
            skill(2, 80414, "gainNp", None, 3000, [94000140]),
            skill(3, 80313, "servantFriendshipUp", None, 300, []),  # 羁绊加成不属于伤害 / 充能
            skill(4, 0, "addStateShort", "upDamage", 500, []),  # 非活动（eventId 0）
        ]
    }


def test_ingest_keeps_only_event_damage_and_charge():
    rows = event_bonuses(100100, _svt())
    assert [(b.skill_id, b.func_type, b.buff_type, b.value, b.quest_traits) for b in rows] == [
        (1, "addStateShort", "upDamage", 200, (94000109,)),
        (2, "gainNp", "", 3000, (94000140,)),
    ]


def test_bonus_applies_only_in_event_quests_or_period():
    """缺陷类别：活动特攻在非活动关卡、或活动结束后仍被计入。"""
    gated = EventBonus(1, 1, "特攻", 80301, "addStateShort", "upDamage", 200, (94000109,))
    assert event_bonus_applies(gated, frozenset({94000109, 2392}))
    assert not event_bonus_applies(gated, frozenset({2392}))
    timed = EventBonus(1, 2, "期间特攻", 80302, "addStateShort", "upDamage", 200, (), (), 100, 200)
    assert event_bonus_applies(timed, frozenset(), now=150)
    assert not event_bonus_applies(timed, frozenset(), now=250)


@pytest.mark.skipif(not (ROOT / "server" / "data" / "gamedata_JP.sqlite").exists(), reason="未构建本地事实库")
def test_real_event_bonus_table_and_quest_gated_facts():
    from server.calc.attack import _facts
    from server.gamedata.store import FactStore

    st = FactStore(ROOT / "server" / "data" / "gamedata_JP.sqlite")
    try:
        if st.snapshot().get("parser_version", "") < "2026.11.29-r6g":
            pytest.skip("本地事实库需按 r6g 重建")
        n = st._conn.execute("SELECT COUNT(*) FROM event_bonus").fetchone()[0]
        assert n > 5000
        gated = st._conn.execute(
            "SELECT entity_id, source, owner_id, quest_traits FROM func_fact WHERE quest_traits != '[]' LIMIT 1"
        ).fetchone()
        if gated is None:
            pytest.skip("没有限定关卡的函数")
        eid, source, owner, traits = gated
        import json

        trait = json.loads(traits)[0]
        assert all(not f.quest_traits for f in _facts(st, eid, source, owner))  # 无关卡上下文：不计入
        assert any(f.quest_traits for f in _facts(st, eid, source, owner, frozenset({trait})))
    finally:
        st.close()
