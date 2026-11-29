"""R6.0 计算输入：常量与关系表、关卡羁绊 / 经验、羁绊曲线（L1 → L2）。

反例：缺失常量时计算器不得默默使用默认值（审计 D21 为 hard）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.gamedata.constants import CONSTANT_FILES, ingest_constants
from server.gamedata.snapshot import CONTENT_FILES

RAW = {
    "NiceConstant.json": {"MAX_FRIEND_SHIP_UP_RATIO": 5000, "SOME_FLAG": True, "NAME": "x"},
    "NiceUserLevel.json": {"1": {"maxCost": 20, "maxAp": 20}, "200": {"maxCost": 118, "maxAp": 152}},
    "NiceClassAttackRate.json": {"saber": 1000, "archer": 950},
    "NiceClassRelation.json": {"saber": {"lancer": 2000, "archer": 500}},
    "NiceAttributeRelation.json": {"human": {"sky": 1100}},
}


def test_ingest_constants():
    c = ingest_constants(RAW)
    assert c.values == {"MAX_FRIEND_SHIP_UP_RATIO": 5000}  # 布尔与字符串常量不入数值表
    assert c.user_levels[200] == (118, 152)
    assert c.class_attack_rate["archer"] == 950
    assert c.class_relation[("saber", "lancer")] == 2000
    assert c.attribute_relation[("human", "sky")] == 1100


def test_missing_files_give_empty_tables():
    c = ingest_constants({})
    assert not c.values and not c.user_levels and not c.class_relation


def test_constant_files_are_fetched_with_content():
    assert set(CONSTANT_FILES) <= set(CONTENT_FILES)


REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_JP.sqlite"


@pytest.mark.skipif(not REAL_DB.exists(), reason="未构建本地事实库")
def test_real_store_has_calculation_inputs():
    from server.gamedata.store import FactStore

    st = FactStore(REAL_DB)
    try:
        if st.constant("MAX_FRIEND_SHIP_UP_RATIO") is None:
            pytest.skip("本地事实库尚未包含计算常量（需重新构建）")
        assert st.constant("MAX_FRIEND_SHIP_UP_RATIO") == 5000
        assert st.max_user_cost() == 118
        assert st.class_relation("saber", "lancer") == 2000
        assert st.attribute_relation("human", "sky") == 1100
        muramasa = st.detail(104900)
        assert muramasa.bond_growth[:3] == (3500, 12000, 19000) and len(muramasa.bond_growth) >= 15
        bonds = [r[0] for r in st._conn.execute("SELECT bond FROM quest_phase WHERE stage_count > 0 AND bond > 0")]
        assert bonds and max(bonds) > 500
    finally:
        st.close()


def test_raw_relation_shape_matches_atlas():
    path = Path(__file__).resolve().parents[1] / "server" / "data" / "raw" / "JP" / "NiceClassRelation.json"
    if not path.exists():
        pytest.skip("未下载原始导出")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["saber"]["lancer"] == 2000
