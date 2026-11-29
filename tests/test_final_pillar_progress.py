"""第二部终章「支柱七树战」（2026-11-30，Laplace：「终章柱子战」默认指第二部终章）。

- L2：带 raid 的场地 AI 记为有条件；「異聞編纂」改写职阶相性单独保存；进度技能「空想別離」按击破数解析
- L2：活动加成按羁绊分档（「流星之绊」E–EX）保存槽位与羁绊条件
- L3：玩家说法 → 决断战 / 追忆战关卡
- L5：改写相性生效；「只对全体宝具」的减防只在全体宝具时计入；同槽位羁绊分档只取最高档
- 全量：日服数据与 UP 主「叫我棉被」整理的表格一致（缺陷：数值漂移）
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from server.calc.attack import AOE_NP_TRAIT, EnemyTarget, class_advantage, pick_bond_tiers
from server.gamedata.battle_field import field_ai_refs, parse_field_buffs, parse_progress_skill
from server.gamedata.ingest import event_bonuses
from server.gamedata.progress import PillarNotSpecified, quest_label, resolve_progress_quest, rule_notes


def _ai(buff: dict, target: str = "enemy") -> dict:
    return {
        "acts": [
            {
                "actNum": "anytime",
                "cond": "none",
                "skillLv": 1,
                "skill": {
                    "name": "異聞編纂",
                    "functions": [
                        {"funcType": "addState", "funcTargetType": target, "funcTargetTeam": "playerAndEnemy",
                         "buffs": [buff], "svals": [{"Rate": 5000, "Turn": -1}]}
                    ],
                },
            }
        ]
    }  # fmt: skip


RELATION = {
    "type": "overwriteClassRelation",
    "name": "異聞編纂",
    "script": {
        "relationId": {
            "atkSide": {"rider": {"saber": {"damageRate": 2000}}},
            "defSide": {"avenger": {"rider": {"damageRate": 2000}}},
        }
    },
}


def test_raid_field_ai_is_conditional():
    phases = {(1, 1): {"stages": [{"fieldAis": [{"raid": 1, "id": 5}, {"id": 6}]}]}}
    assert field_ai_refs(phases) == {(1, 1): [(5, True), (6, False)]}
    arts_down = {"type": "downCommandall", "ckSelfIndv": [], "ckOpIndv": []}
    data = _ai(arts_down, "ptAll")
    data["acts"][0]["skill"]["functions"][0]["svals"] = [{"Value": 500}]
    buffs = parse_field_buffs({(1, 1): [(5, True), (6, False)]}, {5: data, 6: data})
    assert [b.conditional for b in buffs] == [True, False]  # 第一部魔神柱战：随讨伐进度生效，不当常驻


def test_class_relation_overwrite_parsed_defside_only():
    (fb,) = parse_field_buffs({(1, 1): [9]}, {9: _ai(RELATION)})
    assert fb.buff_type == "overwriteClassRelation" and not fb.conditional
    assert fb.relation == (("avenger", "rider", 2000),)  # 只取「被攻击时」，攻击我方的相性与玩家伤害无关


def test_progress_skill_parsed():
    skill = {
        "name": "空想別離",
        "functions": [
            {"funcType": "addStateShort", "funcTargetType": "enemy", "svals": [{"Value": 300}],
             "buffs": [{"type": "downSpecialdefence", "name": "特殊耐性ダウン", "ckOpIndv": []}]},
            {"funcType": "addStateShort", "funcTargetType": "enemy", "svals": [{"Value": 200}],
             "buffs": [{"type": "downDefence", "name": "防御力ダウン〔全体攻撃宝具〕",
                        "ckOpIndv": [{"id": AOE_NP_TRAIT, "name": "aoeNP"}]}]},
            {"funcType": "addStateShort", "funcTargetType": "ptAll", "svals": [{"Value": 999}],
             "buffs": [{"type": "upAtk", "name": "我方"}]},
        ],
    }  # fmt: skip
    buffs = parse_progress_skill("终章决断战", 3, skill)
    assert [(b.buff_type, b.value, b.ck_op) for b in buffs] == [
        ("downSpecialdefence", 300, ()),
        ("downDefence", 200, (AOE_NP_TRAIT,)),
    ]


@pytest.mark.parametrize(
    ("text", "quest_id"),
    [
        ("终章柱子战Lb4", 4000754),
        ("第三根柱子 决断战", 4000753),
        ("柱子战 M柱", 4000758),
        ("终章柱子战 Lb2 追忆战 α", 4000812),
        ("终章柱子战 第2柱 追忆战", 4000807),  # 追忆战没说难度：最低难度 ζ
    ],
)
def test_pillar_phrases(text, quest_id):
    assert resolve_progress_quest(text) == ("终章决断战", quest_id)


@pytest.mark.parametrize(
    ("text", "quest_id"),
    [
        ("如何打狂阶柱子", 4000751),
        ("术阶柱子怎么配队", 4000753),
        ("打杀阶柱子", 4000754),
        ("弓兵柱子攻略", 4000755),
        ("剑士柱子", 4000756),
        ("枪阶柱子怎么过", 4000757),
        ("伪装者柱子", 4000758),
        ("M柱怎么打", 4000758),
        ("骑阶柱子 追忆战 α", 4000812),
    ],
)
def test_pillar_by_class_phrases(text, quest_id):
    """玩家实际是按职阶问柱子（Laplace 2026-11-30），不会说 Lb 编号。"""
    assert resolve_progress_quest(text) == ("终章决断战", quest_id)


def test_class_words_never_guess_when_ambiguous():
    for text in ("术阶和杀阶柱子", "怎么打柱子"):
        with pytest.raises(PillarNotSpecified):
            resolve_progress_quest(text)
    assert resolve_progress_quest("冠位戴冠战狂阶") is None  # 戴冠战的职阶说法不能被柱子抢走
    assert resolve_progress_quest("狂阶从者有哪些") is None


def test_pillar_unspecified_and_non_pillar():
    with pytest.raises(PillarNotSpecified) as exc:
        resolve_progress_quest("终章柱子战用3宝金时能打吗")
    assert len(exc.value.candidates) == 8
    assert resolve_progress_quest("冠位戴冠战狂阶") is None  # 不抢戴冠战等其他说法
    assert resolve_progress_quest("MC 是什么") is None


def test_labels_and_rules():
    assert quest_label(4000754)[0].startswith("第4柱（Lb4）")
    assert "追忆战α" in quest_label(4000812)[0]
    assert rule_notes("终章决断战", 1) == []
    assert len(rule_notes("终章决断战", 4)) == 2


def test_class_overwrite_in_damage():
    store = SimpleNamespace(class_relation=lambda a, d: 1000)
    boss = EnemyTarget("柱", "rider", "", frozenset(), class_overrides=(("avenger", 2000),))
    assert class_advantage(store, "avenger", boss) == 2000
    assert class_advantage(store, "saber", boss) == 1000


def test_bond_tiers_pick_highest_per_slot():
    tiers = [SimpleNamespace(event_id=80593, slot=10, friendship_rank=r, value=v) for r, v in ((5, 200), (10, 1000))]
    plain = SimpleNamespace(event_id=1, slot=1, friendship_rank=0, value=500)
    assert [b.value for b in pick_bond_tiers([*tiers, plain])] == [500, 1000]
    assert [b.value for b in pick_bond_tiers(tiers, bond_rank=7)] == [200]
    assert pick_bond_tiers(tiers, bond_rank=4) == []


def test_event_bonus_keeps_slot_and_rank():
    svt = {
        "extraPassive": [
            {"id": 940420, "name": "流星の絆 E",
             "extraPassive": [{"eventId": 80593, "num": 10, "condFriendshipRank": 5, "startedAt": 1, "endedAt": 2}],
             "functions": [{"funcType": "addStateShort", "svals": [{"Value": 200}], "buffs": [{"type": "upDamage"}]}]}
        ]
    }  # fmt: skip
    (b,) = event_bonuses(1, svt)
    assert (b.slot, b.friendship_rank) == (10, 5)


REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_JP.sqlite"


@pytest.mark.skipif(not REAL_DB.exists(), reason="未构建本地事实库")
def test_real_progress_matches_community_table():
    """日服技能数值与「决断后 BUFF 情况」表一致：特殊耐性下降 10%×n；3 柱起对全体宝具防御力下降 20%，4 柱起再 30%。"""
    from server.gamedata.store import FactStore

    st = FactStore(REAL_DB)
    try:
        if not st.progress_buffs("终章决断战", 1):
            pytest.skip("本地事实库尚未包含活动进度效果（需重新构建）")
        for n in range(1, 8):
            buffs = st.progress_buffs("终章决断战", n)
            special = sum(b.value for b in buffs if b.buff_type == "downSpecialdefence")
            aoe_def = sorted(b.value for b in buffs if b.buff_type == "downDefence" and AOE_NP_TRAIT in b.ck_op)
            assert special == 100 * n
            assert aoe_def == ([] if n < 3 else [200] if n == 3 else [200, 300])
        for qid in range(4000751, 4000759):
            rel = [fb for fb in st.field_buffs(qid, 1) if fb.relation]
            assert rel and not rel[0].conditional  # 每根柱子都有「異聞編纂」
    finally:
        st.close()


# ── 终章柱子战共享队伍（2026-11-30）：决断战没有共享队伍，队伍在同一根柱子的追忆战 α ──


def test_team_tier_and_quest_mapping():
    from server.gamedata.progress import team_tier, teams_quest

    assert team_tier("终章决断战") == "α"
    quest_id, note = teams_quest(4000754)  # 第 4 柱决断战
    assert quest_id == 4000824 and "追忆战α" in note and "没有共享队伍" in note
    assert teams_quest(4000824) == (4000824, None)  # 已经是追忆战
    assert teams_quest(94150537) == (94150537, None)  # 其他关卡原样


def test_each_pillar_maps_to_a_distinct_top_tier_quest():
    from server.gamedata.progress import group_config, teams_quest

    ids = [teams_quest(int(p["决断战"]))[0] for p in group_config("终章决断战")["据点"]]
    assert len(set(ids)) == 8 and all(
        i == int(p["追忆战"]["α"]) for i, p in zip(ids, group_config("终章决断战")["据点"])
    )


@pytest.mark.skipif(not REAL_DB.exists(), reason="未构建本地事实库")
def test_pillar_targets_are_top_tier_replays():
    from server.gamedata.chaldea_teams import targets
    from server.gamedata.store import FactStore

    st = FactStore(REAL_DB)
    try:
        rows = [r for r in targets(st) if r["类别"] == "终章决断战"]
        assert [r["关卡ID"] for r in rows] == [4000806 + 6 * i for i in range(8)]
        assert all("追忆战" in r["据点"] and "α" in r["据点"] for r in rows)
    finally:
        st.close()
