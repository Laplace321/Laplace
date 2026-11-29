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
TOP_ATTACKERS_FOR_SUPPORT = 8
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


def default_bond_ce(store: FactStore) -> int | None:
    """主力默认礼装：羁绊加成礼装中，不带开场充能、羁绊加成无条件生效、满级攻击力最高者（同攻击力取羁绊倍率高者）。

    礼装按满级计算攻击力（Laplace 2026-11-29）。结果按事实库缓存。
    """
    cache = store.__dict__.setdefault("_default_bond_ce", {})
    if "id" in cache:
        return cache["id"]
    from server.calc.bond import ce_bond_effects

    best, best_key = None, None
    ids = {
        r[0]
        for r in store._conn.execute(
            "SELECT DISTINCT entity_id FROM func_fact WHERE func_type='servantFriendshipUp' AND source='equip'"
        )
    }
    for ce_id in ids:
        detail = store.detail(ce_id)
        if detail is None or ce_id not in store.entities:
            continue
        effects = ce_bond_effects(store, ce_id, True)
        if not effects or any(x.target_traits or x.wearer_trait or x.event_id for x in effects):
            continue
        if any(f.func_type == "gainNp" for f, _ in store.facts_of_entity(ce_id)):
            continue
        atk = detail.atk_growth[detail.lv_max - 1] if detail.atk_growth else detail.atk_max
        key = (atk, max(x.rate for x in effects))
        if best_key is None or key > best_key:
            best, best_key = ce_id, key
    cache["id"] = best
    return best


def _fighter(store: FactStore, pos: int, entity_id: int) -> Fighter:
    rarity = store.entities[entity_id].rarity
    np_level = 5 if pos == 0 and rarity <= LOW_RARITY_NP5 else 1
    ce = default_bond_ce(store) if pos == 0 and load_templates().get("主力礼装") == "羁绊礼装" else None
    return Fighter(
        pos,
        entity_id,
        atk_fou=DEFAULT_FOU if pos == 0 else 0,
        np_level=np_level,
        append_levels=FULL_APPENDS,
        ce_id=ce,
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


def role_candidates(
    store: FactStore,
    waves: list[list[EnemyTarget]],
    required: list[int],
    *,
    top: int = 12,
    quest_traits: frozenset[int] | None = None,
) -> list[Candidate]:
    """指定从者时的候选（R6.5，ADR-040）：按数据判断其角色——

    - 打手（全体伤害宝具）：辅助从「同卡色模板 + 辅助池前若干名 + 其他指定辅助」两两组合（允许同名双辅助）
    - 辅助：打手为其增益卡色的全体宝具从者；第二辅助取辅助池前若干名或它自己（双同名）
    团队须包含全部指定从者；后排取辅助池中未上场的最高分者。
    """
    from itertools import combinations_with_replacement

    from server.calc.roles import SUPPORT_MIN_SCORE, profiles, support_pool

    cfg = load_templates()
    profs = profiles(store)
    by_card = aoe_attackers(store)
    req_attackers = [r for r in required if profs.get(r) and profs[r].is_attacker and profs[r].aoe]
    req_supports = [
        r for r in required if profs.get(r) and max(profs[r].support.values(), default=0) >= SUPPORT_MIN_SCORE
    ]
    teams: dict[tuple, tuple[int, str]] = {}

    def add(attacker: int, s1: int, s2: int, label: str) -> None:
        front = (attacker, *sorted((s1, s2)))
        if not set(required) <= set(front) | set(support_pool(store, card_of(attacker), top=3)):
            return
        teams.setdefault(front, (attacker, label))

    def card_of(eid: int) -> str:
        return profs[eid].np_card or "2"

    for a in req_attackers:
        card = card_of(a)
        seeds = [tuple(t["前排"]) for t in cfg["templates"] if t["卡色"] == card]
        pool = [*dict.fromkeys([*support_pool(store, card, top=6, exclude={a}), *req_supports])]
        for s1, s2 in [*seeds, *combinations_with_replacement(pool, 2)]:
            if a not in (s1, s2):
                add(a, s1, s2, "指定打手")
    for sup in req_supports:
        prof = profs[sup]
        best = max(prof.support.values())
        for card, score in prof.support.items():
            if score < max(SUPPORT_MIN_SCORE, best * 0.85):
                continue  # 只看它最擅长的卡色
            # 先用「打手 + 双同名辅助」粗排打手，取前若干名再展开第二辅助
            ranked = sorted(
                (a for a in by_card.get(card, []) if a != sup),
                key=lambda a: (
                    -_margin(
                        store,
                        [_fighter(store, 0, a), _fighter(store, 1, sup), _fighter(store, 2, sup)],
                        waves,
                        quest_traits,
                    )
                ),
            )[:TOP_ATTACKERS_FOR_SUPPORT]
            partners = [sup, *support_pool(store, card, top=4, exclude={sup})]
            for a in ranked:
                for s2 in partners:
                    add(a, sup, s2, "指定辅助")
    out: list[Candidate] = []
    for front, (attacker, label) in teams.items():
        others = [x for x in front if x != attacker]
        if attacker not in front or len(others) != 2:
            continue
        back = next((b for b in support_pool(store, card_of(attacker), top=8) if b not in front), None)
        team = [_fighter(store, 0, attacker), _fighter(store, 1, others[0]), _fighter(store, 2, others[1])]
        if back is not None:
            team.append(_fighter(store, 3, back))
        if not set(required) <= {f.entity_id for f in team}:
            continue
        names = "＋".join(sorted({store.entities[x].name_cn or "从者" for x in others}))
        out.append(Candidate(attacker, f"{label}：{names}", team, _margin(store, team, waves, quest_traits)))
    out.sort(key=lambda c: -c.margin)
    return out[:top]


def _has_start_np(store: FactStore, ce_id: int) -> bool:
    return any(f.func_type == "gainNp" and f.source == "equip" for f, _ in store.facts_of_entity(ce_id))


def rank_key(store: FactStore, rec: Recommendation, order: list[str]) -> tuple:
    """ADR-040 排序：不需要初始 NP 礼装优先 → 宝具等级低 → 稀有度低 → 不依赖助战 → 余量大。"""
    team = rec.candidate.team
    attacker = team[0]
    needs_np_ce = any(f.ce_id and _has_start_np(store, f.ce_id) for f in team)  # 需要开场充能礼装的方案排后
    ids = [f.entity_id for f in team[1:3]]
    values = {
        "初始NP礼装": int(needs_np_ce),
        "宝具等级": attacker.np_level,
        "稀有度": store.entities[attacker.entity_id].rarity,
        "助战": int(len(ids) != len(set(ids))),  # 同名双辅助需要借用助战
        "余量": -rec.candidate.margin,
    }
    return tuple(values[k] for k in order if k in values)


def recommend(
    store: FactStore,
    waves: list[list[EnemyTarget]],
    *,
    must_use: set[int] | None = None,
    limit: int = 3,
    budget_seconds: float = 25.0,
    quest_traits: frozenset[int] | None = None,
    stats: dict | None = None,
) -> tuple[list[Recommendation], int, bool]:
    """返回 (成立的编队, 验证的候选数, 是否因时间预算提前结束)；stats 可选，写入候选数与最高预筛比值。"""
    cfg = load_templates()
    deadline = time.monotonic() + budget_seconds
    found: list[Recommendation] = []
    tried = 0
    if must_use:
        pool = role_candidates(store, waves, sorted(must_use), quest_traits=quest_traits)
    else:
        pool = candidates(store, waves, quest_traits=quest_traits)
    if stats is not None:
        stats["candidates"] = len(pool)
        stats["best_margin"] = max((c.margin for c in pool), default=0.0)
    for cand in pool:
        if len(found) >= limit:
            break
        if any(r.candidate.attacker == cand.attacker for r in found):
            continue  # 同一主力只推荐一种配法
        if cand.margin * HEADROOM < 1:
            continue  # 前排技能全开单发宝具都打不到一半以上：后排与御主技能也补不回来，不必模拟
        if time.monotonic() > deadline:
            found.sort(key=lambda r: rank_key(store, r, cfg.get("排序", [])))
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
    order = cfg.get("排序", ["初始NP礼装", "宝具等级", "稀有度", "助战", "余量"])
    found.sort(key=lambda r: rank_key(store, r, order))
    return found, tried, False
