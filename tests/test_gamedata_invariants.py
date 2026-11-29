"""全量数据不变量（AGENTS.md §17）：在真实事实库上逐类扫描缺陷，而不是只断言单个案例。

- hard：必须为 0
- gap：已知缺口，不得超过棘轮基线（tests/fixtures/gamedata_audit_baseline.json），修复后下调基线
本地未构建事实库时跳过；审计逻辑本身由下方夹具测试覆盖。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.gamedata.audit import load_trait_names, run_audit
from server.gamedata.catalog import EffectCatalog, ValueUnits
from server.gamedata.ingest import ingest_servants
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"
REAL_ACTIONS = ROOT / "server" / "data" / "raw" / "JP" / "NiceBuffList.ActionList.json"
BASELINE = json.loads((ROOT / "tests" / "fixtures" / "gamedata_audit_baseline.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def real_findings():
    if not (REAL_DB.exists() and REAL_ACTIONS.exists()):
        pytest.skip("未构建本地事实库")
    store = FactStore(REAL_DB)
    try:
        catalog = EffectCatalog.load_default(json.loads(REAL_ACTIONS.read_text(encoding="utf-8")))
        yield {f.check: f for f in run_audit(store, catalog, trait_names=load_trait_names())}
    finally:
        store.close()


def test_hard_invariants_hold(real_findings):
    broken = {k: (f.title, f.examples) for k, f in real_findings.items() if f.kind == "hard" and f.count}
    assert broken == {}


def test_known_gaps_do_not_grow(real_findings):
    grown = {
        check: (real_findings[check].count, limit)
        for check, limit in BASELINE["gap"].items()
        if check in real_findings and real_findings[check].count > limit
    }
    assert grown == {}, "缺口变多：在根因层修复，或确认原因后更新基线"


def test_every_check_declares_layer_and_kind(real_findings):
    for f in real_findings.values():
        assert f.layer in {"L0", "L1", "L2", "L3", "L4", "L5", "L6", "L7"}
        assert f.kind in {"hard", "gap", "review"}


# ── 审计逻辑自身的夹具测试 ─────────────────────────────────────


def _sv(*values):
    return [{"Rate": 1000, "Value": v, "Turn": 3} for v in values]


def _func(func_type, svals, buff=None, target="self", traits=None):
    f = {
        "funcId": 1,
        "funcType": func_type,
        "funcTargetType": target,
        "funcTargetTeam": "playerAndEnemy",
        "buffs": [buff] if buff else [],
        "svals": svals,
    }
    if traits:
        f["traitVals"] = [{"id": t} for t in traits]
    return f


def test_audit_detects_each_defect_class(tmp_path):
    schema = {
        "triggerBuffTypes": [],
        "effects": [
            {"name": "npDamage", "funcTypes": ["damageNpPierce"], "buffTypes": [], "aliases_zh": ["宝具倍率"]},
            {
                "name": "pierceDefence",
                "funcTypes": ["damageNpPierce"],
                "buffTypes": [],
                "aliases_zh": ["无视防御", "强化解除"],
            },
            {"name": "subState", "funcTypes": ["subState"], "buffTypes": [], "aliases_zh": ["强化解除"]},
        ],
    }
    units = {"funcTypePercentBase": {"damageNpPierce": 10}, "buffTypePercentBase": {}, "buffActionPercentBase": {}}
    catalog = EffectCatalog.build(schema, schema["effects"], ValueUnits.load(units, {}))
    servant = {
        "id": 1,
        "collectionNo": 1,
        "type": "normal",
        "name": "X",
        "originalName": "X",
        "className": "saber",
        "skills": [
            {
                "id": 10,
                "num": 1,
                "priority": 1,
                "name": "Skill",
                "functions": [
                    _func(
                        "addState", _sv(*[300] * 10), buff={"id": 1, "type": "donotAct"}, target="enemy"
                    ),  # D1 未识别
                    _func("subState", _sv(*[1] * 10), target="enemy", traits=[999999]),  # D5 无名特性
                ],
            }
        ],
        "noblePhantasms": [
            {
                "id": 11,
                "num": 1,
                "priority": 1,
                "name": "NP",
                "functions": [
                    _func("damageNpPierce", _sv(6000, 7500, 8250, 8625, 9000), target="enemyAll"),  # D2 多标签
                ],
            }
        ],
        "classPassive": [],
        "appendPassive": [],
    }
    path = tmp_path / "f.sqlite"
    build_store(path, ingest_servants([servant]), catalog, SnapshotMeta("JP", "t", "h", 1, "now", {}))
    store = FactStore(path)
    try:
        found = {f.check: f for f in run_audit(store, catalog, trait_names={"999998": {"CN": "有名"}})}
    finally:
        store.close()
    assert found["D1"].count == 1 and found["D1"].examples[0][0] == ["addState", "donotAct"]
    assert found["D2"].examples[0][0] == ["npDamage", "pierceDefence"]
    assert [999999, 1] in found["D5"].examples
    assert ["强化解除", ["pierceDefence", "subState"]] in found["D11"].examples
    assert found["D6a"].count == 1 and found["D6b"].count == 2  # 无中文名；技能与宝具名为英文
    assert found["D14"].count == 0 and found["D15"].count == 0


# ── 礼装「A 且 B」条件不能丢（2026-11-30：检查报告 = 秩序且善，曾被当成对全员生效） ──


def _raw_and_conditions(path: Path) -> dict[int, tuple[tuple[int, ...], ...]]:
    """原始导出中带「同时具有」条件的函数：函数编号 → 特性组。日服在 overWriteTvalsList，国服在 script.overwriteTvals。"""
    out: dict[int, tuple[tuple[int, ...], ...]] = {}
    for e in json.loads(path.read_text(encoding="utf-8")):
        for sk in e.get("skills") or []:
            for f in sk.get("functions") or []:
                raw = f.get("overWriteTvalsList") or (f.get("script") or {}).get("overwriteTvals") or []
                groups = tuple(tuple(int(t["id"]) for t in g) for g in raw if g)
                if groups:
                    out[int(f["funcId"])] = groups
    return out


@pytest.mark.parametrize(("region", "raw_name"), [("JP", "nice_equip_lang_en.json"), ("CN", "nice_equip.json")])
def test_and_conditions_are_kept(region, raw_name):
    db = ROOT / "server" / "data" / f"gamedata_{region}.sqlite"
    raw = ROOT / "server" / "data" / "raw" / region / raw_name
    if not (db.exists() and raw.exists()):
        pytest.skip("未构建本地事实库")
    expected = _raw_and_conditions(raw)
    store = FactStore(db)
    try:
        kept = {}
        for ce_id in {
            r[0] for r in store._conn.execute("SELECT DISTINCT entity_id FROM func_fact WHERE source='equip'")
        }:
            for fact, _tags in store.facts_of_entity(ce_id):
                if fact.func_id in expected:
                    kept[fact.func_id] = fact.target_groups
        if not kept:
            pytest.skip("本地事实库尚未包含「且」条件（需重新构建）")
        lost = {fid: groups for fid, groups in expected.items() if fid in kept and kept[fid] != groups}
        assert not lost, f"丢了「且」条件的函数：{lost}"
    finally:
        store.close()
