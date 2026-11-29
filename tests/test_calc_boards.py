"""R6.8 战斗外增益：职阶星图（默认不满树）、冠位强化盘（冠位从者默认点满）、关卡场地效果（戴冠战试炼）。

缺陷导向：默认口径不得偷偷计入满树；冠位只给符合职阶的从者；试炼只给对应职阶；有条件的场地效果不计入；
「…Function」类数值（触发函数编号）不得当作加成。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.gamedata.battle_field import compact_field_ai, parse_class_boards, parse_field_buffs

ROOT = Path(__file__).resolve().parents[1]
JP_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"
BERSERKER_FINAL = 94146537  # 冠位研鑽戦〔バーサーカー〕 Ⅶ（狂戦士の試練：狂阶特殊威力 +50%）
KRIEMHILD = 704200  # 狂阶
ALTRIA_SABER = 100100  # 剑阶（非狂阶）


def _skill(sid, buff_type, values, target="self", functvals=()):
    return {
        "id": sid,
        "name": f"技能{sid}",
        "functions": [
            {
                "funcType": "addStateShort",
                "funcTargetType": target,
                "funcTargetTeam": "playerAndEnemy",
                "functvals": [{"id": t} for t in functvals],
                "buffs": [{"type": buff_type, "ckSelfIndv": [], "ckOpIndv": []}],
                "svals": [{"Value": v} for v in values],
            }
        ],
    }


def test_class_board_levels_accumulate_per_skill():
    """同一技能被多个格子提升时等级累加，取点满等级的数值；令咒格忽略。"""
    sk = _skill(1, "upNpdamage", [50, 100, 150])
    board = {
        "id": 7,
        "classes": [{"className": "berserker"}],
        "squares": [
            {"targetSkill": sk, "upSkillLv": 1},
            {"targetSkill": sk, "upSkillLv": 1},
            {"targetCommandSpell": {"id": 1}},
        ],
    }
    (b,) = parse_class_boards([board])
    assert (b.value, b.grand, b.classes) == (100, False, ("berserker",))
    assert parse_class_boards([{**board, "id": 10007}])[0].grand


def test_field_ai_conditional_acts_are_marked():
    raw = {
        "mainAis": [
            {
                "actNum": "anytime",
                "cond": "none",
                "aiAct": {"skillLv": 1, "skill": _skill(9, "upDamageSpecial", [500])},
            },
            {
                "actNum": "turnStart",
                "cond": "checkSelfBuff",
                "aiAct": {"skillLv": 1, "skill": _skill(8, "upAtk", [300])},
            },
        ]
    }
    data = compact_field_ai(5, raw)
    buffs = parse_field_buffs({(1, 1): [5]}, {5: data})
    assert [(b.buff_type, b.value, b.conditional) for b in buffs] == [
        ("upDamageSpecial", 500, False),
        ("upAtk", 300, True),
    ]


needs_db = pytest.mark.skipif(not JP_DB.exists(), reason="未构建本地事实库")


@pytest.fixture(scope="module")
def st():
    from server.gamedata.store import FactStore

    s = FactStore(JP_DB)
    yield s
    s.close()


@needs_db
def test_coronation_trial_only_for_matching_class(st):
    from server.calc.attack import Fighter, prepare_attack
    from server.calc.boards import quest_battle_context

    field, grand_trait = quest_battle_context(st, BERSERKER_FINAL, 1)
    assert grand_trait == 106
    trial = [f for f in field if f.buff_type == "upDamageSpecial" and not f.conditional]
    assert trial and trial[0].value == 500
    ber = prepare_attack(st, [Fighter(0, KRIEMHILD)], field_buffs=field)
    cas = prepare_attack(st, [Fighter(0, ALTRIA_SABER)], field_buffs=field)
    assert any("狂戦士の試練" in b.label and b.value == 500 for b in ber.buffs)
    assert not any("試練" in b.label for b in cas.buffs)  # 缺陷：试炼给了非狂阶


@needs_db
def test_default_board_is_not_full_and_is_stated(st):
    from server.calc.attack import Fighter, prepare_attack

    plain = prepare_attack(st, [Fighter(0, KRIEMHILD)])
    assert not any("星图" in b.label or "强化盘" in b.label for b in plain.buffs)
    assert "职阶星图按未点（不满树）计算" in plain.notes
    full = prepare_attack(st, [Fighter(0, KRIEMHILD, class_board=True)])
    np_up = [b for b in full.buffs if "星图" in b.label and b.buff_type == "upNpdamage"]
    assert sum(b.value for b in np_up) == 100  # 狂阶满树宝具威力 +10%
    assert "职阶星图按满树计算" in full.notes


@needs_db
def test_grand_servant_gets_board_and_atk(st):
    from server.calc.attack import Fighter, attacker_atk, prepare_attack

    base, _ = attacker_atk(st, Fighter(0, KRIEMHILD))
    grand, note = attacker_atk(st, Fighter(0, KRIEMHILD, grand=True))
    assert grand - base == 1000 and "冠位" in note
    setup = prepare_attack(st, [Fighter(0, KRIEMHILD, grand=True)])
    board = [b for b in setup.buffs if "强化盘" in b.label]
    assert any(b.buff_type == "upCommandall" for b in board)
    assert not any(b.buff_type.endswith("Function") for b in board)  # 缺陷：函数编号被当作加成数值


@needs_db
def test_mark_grand_picks_matching_class_only(st):
    from server.calc.attack import Fighter
    from server.calc.boards import mark_grand

    team = [Fighter(0, ALTRIA_SABER), Fighter(1, KRIEMHILD)]
    marked, note = mark_grand(st, team, 106)
    assert [f.grand for f in marked] == [False, True] and "冠位从者" in note
    unmarked, none = mark_grand(st, team, None)  # 普通关卡不指定冠位
    assert not any(f.grand for f in unmarked) and none is None


@needs_db
def test_master_skill_boost_scales_mystic_code_buffs(st):
    from server.calc.attack import Fighter, prepare_attack

    mc = next(m for m in st.mystic_codes() if any(sk.buffs for sk in m.skills) and m.id == 20)
    idx = next(i for i, sk in enumerate(mc.skills) if any(b[2] for b in sk.buffs))
    normal = prepare_attack(st, [Fighter(0, KRIEMHILD)], mystic_code_id=mc.id, mystic_skills_used=(idx,))
    grand = prepare_attack(st, [Fighter(0, KRIEMHILD, grand=True)], mystic_code_id=mc.id, mystic_skills_used=(idx,))
    n = [b.value for b in normal.buffs if b.label.startswith("御主技能")]
    g = [b.value for b in grand.buffs if b.label.startswith("御主技能")]
    assert n and g == [v * 15 // 10 for v in n]  # 冠位强化盘「御主技能效果」点满 +50%（基础 20% + 总羁绊满额 30%）


def test_grand_board_progress_scaling_uses_full_values():
    """缺陷（E2E 2026-11-29）：冠位强化盘只取基础值（卡色 +20%），漏了随职阶星图 / 总羁绊追加的部分（满额 +50%）。"""
    sv = {"Value": 200, "CondParamRangeType": 1, "CondParamRangeMaxCount": 62, "CondParamRangeMaxValue": 300}
    sk = _skill(1, "upCommandall", [sv["Value"]])
    sk["functions"][0]["svals"] = [sv]
    start = {"id": 2, "name": "毎ターンNP獲得", "functions": [{"funcType": "gainNp", "funcTargetType": "self",
             "svals": [{"Value": 0, "CondParamRangeType": 2, "CondParamRangeMaxCount": 200, "CondParamRangeMaxValue": 1000}]}]}  # fmt: skip
    board = {"id": 10001, "classes": [{"className": "grandSaber"}], "squares": [
        {"targetSkill": sk, "upSkillLv": 1}, {"targetSkill": start, "upSkillLv": 1}]}  # fmt: skip
    got = {(b.buff_type, b.value) for b in parse_class_boards([board])}
    assert got == {("upCommandall", 500), ("gainNp", 1000)}


@needs_db
def test_grand_servant_start_np(st):
    from server.calc.attack import Fighter
    from server.calc.farm_view import start_np

    assert start_np(st, Fighter(0, KRIEMHILD, grand=True)) - start_np(st, Fighter(0, KRIEMHILD)) == 1000


def test_board_value_for_partial_squares_and_progress():
    """分享队伍自带星图设定：只计点亮的格子，追加值按养成进度（与 Chaldea 公式一致）。"""
    from server.gamedata.battle_field import BoardBuff

    b = BoardBuff(10007, True, ("grandBerserker",), 1, "毎ターンNP獲得", "gainNp", "self", 1000, (), (), (),
                  squares=((6, 1),), level_values=(0,) * 10, cond_type=2, cond_max_count=200, cond_max_value=1000)  # fmt: skip
    assert b.value_for() == 1000  # 点满
    assert b.value_for({6}, {2: 180}) == 900  # 总羁绊 180 → 9%
    assert b.value_for({1, 2}, {2: 200}) is None  # 没点这一格


@needs_db
def test_shared_team_counts_grand_extra_ces_and_board_np(st):
    """缺陷（E2E 2026-11-29）：戴冠战共享队伍的首回合 NP 只看第一礼装，漏了冠位从者的第二 / 第三礼装与冠位强化盘开场充能，
    真实通关的队伍被标成「NP 不足」。"""
    from server.gamedata import chaldea_teams as ct
    from server.gamedata.share_link import _board_start_np, decode_share_link, parse_share_team

    teams = ct.lookup([94146537, 94146507])
    if not teams:
        pytest.skip("未收集共享队伍")
    members = [m for t in teams for m in parse_share_team(decode_share_link(t["share_data"])).members if m]
    grand = [m for m in members if m.grand and m.grand_board_squares]
    assert grand and any(m.extra_ces for m in grand)
    assert any(_board_start_np(st, m) for m in grand)
