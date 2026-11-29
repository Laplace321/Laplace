"""周回本等玩家用语（L3）、全量周回本同步范围（L1）与缓存压缩。"""

from __future__ import annotations

import json

from server.gamedata.quest_terms import categories_of, matches, resolve_term
from server.gamedata.quests import select_detail_phases
from server.gamedata.snapshot import compact_phase, load_quest_phases


def _q(qid, name, qtype="event", after="repeatLast", consume="ap", flags=(), lv="90", phases=(1,)):
    return {
        "id": qid,
        "name": name,
        "type": qtype,
        "afterClear": after,
        "consumeType": consume,
        "flags": list(flags),
        "recommendLv": lv,
        "phases": list(phases),
        "phasesWithEnemies": list(phases),
    }


def test_farming_definition_follows_mooncell():
    """周回本 = 可重复、需战斗、消耗 AP、非高难（含自由本 / 日常本 / 活动材料本 / 讨伐本）。"""
    assert "周回本" in categories_of(_q(1, "屋敷跡", "free"))
    assert "周回本" in categories_of(_q(2, "月曜 種火集め", after="resetInterval"))
    assert {"周回本", "讨伐本"} <= set(categories_of(_q(3, "制圧戦", flags=("raid",))))
    hard = categories_of(_q(4, "【高難易度】決戦", flags=("superBoss",)))
    assert "高难" in hard and "周回本" not in hard
    assert "周回本" not in categories_of(_q(5, "プロローグ", "main", after="close"))
    assert "周回本" not in categories_of(_q(6, "第七特異点 メモリアルクエスト"))
    assert "周回本" not in categories_of(_q(7, "スーパーリコレクションクエスト", flags=("recollection",)))
    assert "90++" in categories_of(_q(8, "常夏の休暇", "free", lv="90++"))
    # 只有首次通关有掉落的关卡不能反复刷掉落（如 11 周年「爆走！世紀末物販」、冠位名代戦）
    assert "周回本" not in categories_of(_q(9, "爆走！世紀末物販", flags=("dropFirstTimeOnly", "notRetrievable")))


def test_terms_resolve_aliases():
    assert resolve_term("周回") == "周回本"
    assert resolve_term("FQ") == "自由本"
    assert resolve_term("狗粮本") == "种火本"
    assert resolve_term("不存在") is None


def test_sync_selects_last_phase_of_farming_quests_for_jp_only():
    wars = [
        {
            "id": 1,
            "name": "活动",
            "spots": [{"quests": [_q(10, "素材集め", phases=(1, 2, 3)), _q(11, "剧情", "main", after="close")]}],
        }
    ]
    cfg = {"includeCategories": ["周回本"], "includeCategoriesRegions": ["JP"]}
    assert select_detail_phases(wars, cfg, "JP") == [(10, 3)]
    assert select_detail_phases(wars, cfg, "CN") == []


def test_compact_phase_keeps_ids_only(tmp_path):
    raw = {
        "bond": 815,
        "stages": [
            {
                "wave": 1,
                "enemies": [
                    {
                        "hp": 1000,
                        "skills": {"skillId1": 5, "skillLv1": 1, "skill1": {"id": 5, "functions": ["很长"]}},
                        "noblePhantasm": {"noblePhantasmId": 9, "noblePhantasmLv": 1, "noblePhantasm": {"x": 1}},
                        "classPassive": {"classPassive": [{"id": 7, "functions": ["很长"]}], "addPassive": []},
                    }
                ],
            }
        ],
    }
    enemy = compact_phase(raw)["stages"][0]["enemies"][0]
    assert enemy["skills"] == {"skillId1": 5, "skillLv1": 1}
    assert enemy["noblePhantasm"] == {"noblePhantasmId": 9, "noblePhantasmLv": 1}
    assert enemy["classPassive"] == {"classPassive": [{"id": 7}], "addPassive": []}
    assert raw["bond"] == 815


def test_quest_phases_are_loaded_lazily(tmp_path):
    cache = tmp_path / "JP_quests"
    cache.mkdir()
    (cache / "1_1.json").write_text(json.dumps({"stages": []}), encoding="utf-8")
    phases = load_quest_phases([(1, 1), (2, 1)], "JP", tmp_path)
    assert len(phases) == 1 and list(phases) == [(1, 1)]
    (cache / "1_1.json").write_text(json.dumps({"stages": [{"wave": 1}]}), encoding="utf-8")
    assert phases[(1, 1)] == {"stages": [{"wave": 1}]}  # 按需读取：读到的是最新文件


def test_detail_sync_keeps_first_time_drop_quests_but_farming_excludes_them():
    """缺陷（2026-11-29 同步告警 JP 6296 → 6162）：周回本排除「只有首次掉落」后，这些关卡（高难本、迦勒底之门一次性
    关卡等）的敌人明细也不再同步，查不到敌人。敌人明细选取与周回本定义分开。"""
    one_time = _q(20, "Advanced Quest", flags=("dropFirstTimeOnly",), phases=(1,))
    wars = [{"id": 1, "name": "活动", "spots": [{"quests": [one_time]}]}]
    cfg = {
        "includeCategories": ["周回本"],
        "includeCategoriesRegions": ["JP"],
        "includeCategoriesIgnoreFlags": ["dropFirstTimeOnly"],
    }
    assert select_detail_phases(wars, cfg, "JP") == [(20, 1)]
    assert not matches(one_time, "周回本")  # 仍不算周回本（不会被推荐或列为周回本）
