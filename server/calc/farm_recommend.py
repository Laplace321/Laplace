"""周回本配队推荐（L5，R6.4，ADR-039）。

1. 候选主力：区服已实装、宝具为全体伤害的从者；按辅助模板（config/farm_supports.json）的卡色配对
2. 预筛：主力 + 双辅助全部技能下，对每一波每个敌人的最低伤害 / 血量；取「最弱一波」比值最高的若干名
3. 用 3T 模拟器（battle.Simulator）逐个验证，只输出模拟成立的编队（含每回合操作）

默认练度同 ADR-039（满练最优）；三星及以下主力按宝具 5 计算（低星宝具 5 容易达成），其余按宝具 1。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from server.calc.attack import RANDOM_MIN, EnemyTarget, Fighter, damage_input, prepare_attack
from server.calc.battle import BattleResult, Simulator
from server.calc.damage import calculate_damage
from server.calc.farm_view import DEFAULT_FOU, FULL_APPENDS, start_np
from server.gamedata.store import FactStore

CONFIG = Path(__file__).resolve().parents[1] / "config" / "farm_supports.json"
LOW_RARITY_NP5 = 3
PER_CANDIDATE_SECONDS = 1.5  # 推荐时每个候选的搜索时限：成立的方案多在 2 秒内找到，失败的组合要穷尽搜索、耗时长
HEADROOM = 1.8  # 预筛上界：后排换人与御主技能可追加的增益、宝具 OC 提升的余量


def load_templates() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


@dataclass
class Candidate:
    attacker: int
    template: str
    team: list[Fighter]
    margin: float  # 最弱一波：最低伤害 / 血量（全部技能、单次宝具）


@dataclass
class Recommendation:
    candidate: Candidate
    mystic_code_id: int
    result: BattleResult


def _fighter(store: FactStore, pos: int, entity_id: int) -> Fighter:
    rarity = store.entities[entity_id].rarity
    np_level = 5 if pos == 0 and rarity <= LOW_RARITY_NP5 else 1
    return Fighter(
        pos, entity_id, atk_fou=DEFAULT_FOU if pos == 0 else 0, np_level=np_level, append_levels=FULL_APPENDS
    )


def aoe_attackers(store: FactStore) -> dict[str, list[int]]:
    """宝具卡色 → 全体伤害宝具的从者（各从者取最新宝具）。"""
    latest: dict[int, object] = {}
    for v in store.variants.values():
        if v.source == "np" and (v.entity_id not in latest or v.priority > latest[v.entity_id].priority):
            latest[v.entity_id] = v
    out: dict[str, list[int]] = {}
    for eid, v in latest.items():
        e = store.entities.get(eid)
        if e is not None and e.kind == "servant" and "attackEnemyAll" in v.td_effect_flags:
            out.setdefault(v.td_card, []).append(eid)
    return out


def _margin(
    store: FactStore, team: list[Fighter], waves: list[list[EnemyTarget]], quest_traits: frozenset[int] | None = None
) -> float:
    """最弱一波的「最低伤害 / 血量」（全部技能、单发宝具）：只用于排序，不作门槛。"""
    try:
        setup = prepare_attack(store, team[:3], skills_used=None, quest_traits=quest_traits)
    except ValueError:
        return 0.0
    worst = float("inf")
    for enemies in waves:
        for e in enemies:
            inp, _, _ = damage_input(store, setup, e, targeted=True, random=RANDOM_MIN)
            worst = min(worst, calculate_damage(inp).total / max(1, e.hp[0] if e.hp else 1))
    return worst


def candidates(
    store: FactStore,
    waves: list[list[EnemyTarget]],
    *,
    must_use: set[int] | None = None,
    top: int = 12,
    quest_traits: frozenset[int] | None = None,
) -> list[Candidate]:
    cfg = load_templates()
    pool: list[Candidate] = []
    by_card = aoe_attackers(store)
    for tpl in cfg["templates"]:
        supports = tpl["前排"]
        if any(s not in store.entities for s in supports):
            continue
        backs = [b for b in tpl.get("后排", []) if b in store.entities]
        for attacker in by_card.get(tpl["卡色"], []):
            if attacker in supports:
                continue
            team = [_fighter(store, 0, attacker), _fighter(store, 1, supports[0]), _fighter(store, 2, supports[1])]
            team += [_fighter(store, 3 + i, b) for i, b in enumerate(backs[:1])]
            ids = {f.entity_id for f in team}
            if must_use and not must_use <= ids:
                continue
            pool.append(Candidate(attacker, tpl["名称"], team, _margin(store, team, waves, quest_traits)))
    pool.sort(key=lambda c: -c.margin)
    return pool[:top]


def recommend(
    store: FactStore,
    waves: list[list[EnemyTarget]],
    *,
    must_use: set[int] | None = None,
    limit: int = 3,
    budget_seconds: float = 25.0,
    quest_traits: frozenset[int] | None = None,
) -> tuple[list[Recommendation], int, bool]:
    """返回 (成立的编队, 验证的候选数, 是否因时间预算提前结束)。"""
    cfg = load_templates()
    deadline = time.monotonic() + budget_seconds
    found: list[Recommendation] = []
    tried = 0
    pool = candidates(store, waves, must_use=must_use, quest_traits=quest_traits)
    for cand in pool:
        if len(found) >= limit:
            break
        if any(r.candidate.attacker == cand.attacker for r in found):
            continue  # 同一主力只推荐一种配法
        if cand.margin * HEADROOM < 1:
            continue  # 前排技能全开单发宝具都打不到一半以上：后排与御主技能也补不回来，不必模拟
        if time.monotonic() > deadline:
            return found, tried, True
        tried += 1
        for mc_id in cfg.get("mysticCodes", []):
            mc = store.mystic_code(mc_id)
            if mc is None:
                continue
            remaining = max(0.5, min(PER_CANDIDATE_SECONDS, deadline - time.monotonic()))
            sim = Simulator(
                store,
                cand.team,
                waves,
                mystic_code=mc,
                start_np={f.position: start_np(store, f, quest_traits) for f in cand.team},
                time_limit=remaining,
                quest_traits=quest_traits,
            )
            if not sim._np_reachable(sim.initial()):
                continue  # 第 1 回合开场 NP 加上全部可用充能也到不了 100%
            result = sim.solve()
            if result.success:
                found.append(Recommendation(cand, mc_id, result))
                break
    return found, tried, False
