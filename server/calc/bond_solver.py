"""最大羁绊配队求解（R6.1，ADR-038；按公开规则独立实现，未复制 Chaldea 代码）。

问题：给定关卡（基础羁绊）、COST 上限、可用从者与礼装，选出自有成员与羁绊礼装，使全队单场羁绊之和最大。

v1 范围（回答中写明）：
- 自由礼装只取「全队生效、与佩戴者无关」的羁绊礼装（含带接收者特性条件的，如「对 FSN 从者 +10%」）；
  活动限定礼装仅在本活动关卡计入；仅对佩戴者生效的礼装不参与自动选择
- 助战默认在前排第 3 位，不产出羁绊；助战礼装按「助战数值」生效（不受持有限制）
- 不含冠位从者与第三礼装、从者活动被动、活动 campaign；羁绊 15 加成仅对指定的固定成员计入

算法：
1. 礼装按效果分类（效果向量 + COST 相同即同类），按类的「件数」枚举组合（同类内卡面不同不再排列），
   受全队张数限制（指定组 / 指定礼装 / 带特性条件的礼装每张一次；通用礼装可重复）
2. 每个组合下，从者得分只取决于「前 / 后排 + COST + 命中了哪些特性条件」，据此分组；
   在组上做「前排人数 × 后排人数 × COST × 必选从者」的动态规划，同组内任选即可（得分相同）
3. 组合按上界（忽略 COST 的最好情形）降序评估，下一个组合上界不超过当前最好值即停止 → 已证明最优
4. 最优队伍用 ``team_bond`` 逐人精确复算并核对
"""

from __future__ import annotations

import itertools
import time
from collections import defaultdict
from dataclasses import dataclass, field

from server.calc.bond import BondEffect, BondMember, BondRules, TeamBond, ce_bond_effects, default_rules, team_bond
from server.gamedata.store import FactStore

FRONT_OWN = (0, 1)  # 助战在第 3 位（2）
BACK_OWN = (3, 4, 5)
SUPPORT_POSITION = 2
NEG = -(10**12)
SOLVE_SECONDS = 12.0  # 单次求解的时间上限：超时返回目前最好的队伍（未证明最优），一个都没有则报错，绝不无限等待
PER_GROUP_KEEP = 5  # 同组最多可能选入的人数（自有位置数）
SUBSTITUTE_SHOWN = 6  # 每个位置列出的等价替换从者数


class SolverError(ValueError):
    """无法求解；消息为面向玩家的中文。"""


@dataclass(frozen=True)
class CeClass:
    key: tuple  # (效果向量, COST)
    team_rate: int
    team_add: int
    targets: tuple[tuple[int, ...], ...]  # 接收者特性条件（空 = 全员；多组满足其一，组内全部满足）
    cost: int
    capacity: int  # 本次最多可用几件
    ids: tuple[tuple[int, bool], ...]  # 可用卡面 (礼装 ID, 是否满破)，按受限身份去重后的代表


@dataclass
class SolveResult:
    team: TeamBond | None
    members: list[BondMember]
    total: int
    proven_optimal: bool
    evaluated_combos: int
    total_combos: int
    cost_used: int
    budget: int
    notes: list[str] = field(default_factory=list)
    alternatives: list[tuple[int, list[BondMember]]] = field(default_factory=list)
    substitutes: dict[int, list[int]] = field(default_factory=dict)  # 成员 → 可等价替换的从者（得分与 COST 相同）


@dataclass(frozen=True)
class Box:
    """玩家持有（导入 Chaldea 备份后）；None 字段表示「全部可用」。"""

    servants: frozenset[int] | None = None
    ces: dict[int, bool] | None = None  # 礼装 ID → 是否满破
    bond_levels: dict[int, int] | None = None
    bond_limits: dict[int, int] | None = None

    def capped(self, svt_id: int) -> bool:
        if self.bond_levels is None or self.bond_limits is None:
            return False
        lv = self.bond_levels.get(svt_id)
        return lv is not None and lv >= self.bond_limits.get(svt_id, 10)


def _matches(targets: tuple[tuple[int, ...], ...], traits: frozenset[int]) -> bool:
    from server.calc.bond import _traits_match

    return _traits_match(targets, traits)


def _identity(ce_id: int, targets: tuple[tuple[int, ...], ...], rules: BondRules) -> tuple | None:
    """受限身份：同身份全队最多一张；None 表示可重复的通用礼装。"""
    for name, group in rules.unique_groups.items():
        if ce_id in group:
            return ("group", name)
    if ce_id in rules.unique_ids or targets:
        return ("id", ce_id)
    return None


def _free_effects(
    effects: tuple[BondEffect, ...], event_id: int
) -> tuple[int, int, tuple[tuple[int, ...], ...]] | None:
    """礼装能否作为自由候选：全部有效效果都是全队、无佩戴者条件，且目标条件一致。返回 (倍率, 加值, 目标条件)。"""
    active = [e for e in effects if not e.event_id or e.event_id == event_id]
    if not active or any(not e.team or e.wearer_trait for e in active):
        return None
    targets = {e.target_traits for e in active}
    if len(targets) > 1:
        return None
    return sum(e.rate for e in active), sum(e.add for e in active), active[0].target_traits


def ce_classes(store: FactStore, event_id: int, box: Box, rules: BondRules, slots: int) -> list[CeClass]:
    ids = [
        r[0]
        for r in store._conn.execute("SELECT DISTINCT entity_id FROM func_fact WHERE func_type='servantFriendshipUp'")
    ]
    groups: dict[tuple, dict] = {}
    for ce_id in sorted(ids):
        if ce_id not in store.entities:
            continue
        if box.ces is not None and ce_id not in box.ces:
            continue
        mlb = box.ces[ce_id] if box.ces is not None else True
        free = _free_effects(ce_bond_effects(store, ce_id, mlb, rules), event_id)
        if free is None:
            continue
        rate, add, targets = free
        detail = store.detail(ce_id)
        cost = detail.cost if detail else 0
        key = ((rate, add, targets), cost)
        entry = groups.setdefault(key, {"identities": {}, "repeatable": None})
        ident = _identity(ce_id, targets, rules)
        if ident is None:
            entry["repeatable"] = entry["repeatable"] or (ce_id, mlb)
        else:
            entry["identities"].setdefault(ident, (ce_id, mlb))
    classes = []
    for key, entry in groups.items():
        (rate, add, targets), cost = key
        if entry["repeatable"] is not None:
            reps = (entry["repeatable"],) * slots
        else:
            reps = tuple(entry["identities"].values())[:slots]
        classes.append(CeClass(key, rate, add, targets, cost, len(reps), reps))
    return classes


def _support_options(store: FactStore, event_id: int, rules: BondRules) -> list[tuple[int | None, int, int]]:
    """助战礼装候选：(礼装 ID, 全队倍率, 全队加值)；助战礼装是借来的，不受持有限制。"""
    ids = [
        r[0]
        for r in store._conn.execute("SELECT DISTINCT entity_id FROM func_fact WHERE func_type='servantFriendshipUp'")
    ]
    best: dict[tuple[int, int], int] = {}
    for ce_id in sorted(ids):
        for eff in ce_bond_effects(store, ce_id, True, rules):
            if eff.team and eff.support_rate is not None and not eff.target_traits and not eff.wearer_trait:
                if eff.event_id and eff.event_id != event_id:
                    continue
                best.setdefault((eff.support_rate, eff.support_add or 0), ce_id)
    options: list[tuple[int | None, int, int]] = [(None, 0, 0)]
    options += [(ce_id, rate, add) for (rate, add), ce_id in best.items()]
    return options


def _ce_name(store: FactStore, ce_id: int) -> str:
    e = store.entities.get(ce_id)
    return (e.name_cn or "未收录的礼装") if e else "未收录的礼装"


def _member_score(base: int, front: bool, rate: int, add: int, cap: int, rules: BondRules) -> int:
    first = base * (1000 + (rules.frontline_self_rate if front else 0)) // 1000
    return first * (1000 + min(rate, cap)) // 1000 + add


def solve_max_bond(
    store: FactStore,
    quest_bond: int,
    *,
    event_id: int = 0,
    budget: int | None = None,
    box: Box | None = None,
    required: tuple[int, ...] = (),
    excluded: frozenset[int] = frozenset(),
    with_support: bool = True,
    rules: BondRules | None = None,
    alternatives: int = 2,
    no_ce: frozenset[int] = frozenset(),
    time_limit: float = SOLVE_SECONDS,
    required_front: bool = False,
) -> SolveResult:
    """no_ce：这些必选从者不带羁绊礼装（礼装位留给 NP 礼装等）；time_limit：时间上限（秒）；
    required_front：必选从者按给定顺序优先占前排（要出场战斗的从者），前排放不下的才排后排。"""
    deadline = time.monotonic() + time_limit
    rules = rules or default_rules()
    box = box or Box()
    if quest_bond <= 0:
        raise SolverError("这个关卡没有基础羁绊数据（多为剧情或特殊关卡），无法求解")
    budget = budget or store.max_user_cost() or 118
    cap = store.constant("MAX_FRIEND_SHIP_UP_RATIO") or 5000
    front_slots = list(FRONT_OWN) if with_support else [0, 1, 2]
    back_slots = list(BACK_OWN)
    n_front, n_back = len(front_slots), len(back_slots)
    own_slots = n_front + n_back
    if len(required) > own_slots:
        raise SolverError(f"指定的从者超过 {own_slots} 名")
    if len(set(required)) != len(required):  # 同一从者自己只能带一名（第二名只能是助战，由调用方处理）
        raise SolverError("同一从者自己只能带一名；想再借一名同样的从者作助战，请把它放在助战位")
    if not no_ce <= set(required):
        raise SolverError("「不带羁绊礼装」的从者必须同时是指定要带的从者")

    # 从者池
    pool: list[tuple[int, int, frozenset[int]]] = []  # (ID, COST, 特性)
    for e in store.entities.values():
        if e.kind != "servant" or e.collection_no <= 0 or e.id in excluded:
            continue
        if box.servants is not None and e.id not in box.servants and e.id not in required:
            continue
        if box.capped(e.id) and e.id not in required:
            continue
        d = store.detail(e.id)
        if d is None or not d.cost:
            continue
        pool.append((e.id, d.cost, frozenset(d.traits)))
    missing = [r for r in required if r not in {p[0] for p in pool}]
    if missing:
        raise SolverError("指定的从者不在可用范围内（未持有或已达羁绊上限）")
    req_index = {svt: i for i, svt in enumerate(required)}
    cost_of = {p[0]: p[1] for p in pool}
    if sum(cost_of[r] for r in required) > budget:  # 必选从者本身就超 COST：不用搜索
        raise SolverError(f"指定的从者 COST 合计 {sum(cost_of[r] for r in required)}，超过队伍 COST 上限 {budget}")

    classes = ce_classes(store, event_id, box, rules, own_slots)
    targets_used = sorted({c.targets for c in classes if c.targets})
    supports = _support_options(store, event_id, rules) if with_support else [(None, 0, 0)]
    front_support_rate = rules.frontline_support_team_rate if with_support and SUPPORT_POSITION in (0, 1, 2) else 0

    # 按「COST + 命中的特性条件」分组；必选从者各自成组
    groups: dict[tuple, list[int]] = defaultdict(list)
    peers: dict[tuple, list[int]] = defaultdict(list)  # 同 COST、同加成命中的全部从者：互为等价替换（多个最优解）
    for svt, cost, traits in sorted(pool, key=lambda p: store.entities[p[0]].collection_no):
        profile = tuple(_matches(t, traits) for t in targets_used)
        key = ("req", req_index[svt]) if svt in req_index else ("free", cost, profile)
        if key[0] == "free":
            peers[key].append(svt)
        if svt in req_index or len(groups[key]) < PER_GROUP_KEEP:
            groups[key].append(svt)
    group_info = []
    for key, members in groups.items():
        svt0 = members[0]
        cost = next(p[1] for p in pool if p[0] == svt0)
        traits = next(p[2] for p in pool if p[0] == svt0)
        profile = tuple(_matches(t, traits) for t in targets_used)
        group_info.append((key, members, cost, profile))

    # 枚举礼装组合（类的件数）× 助战礼装
    combos = []
    ranges = [range(0, c.capacity + 1) for c in classes]
    for counts in itertools.product(*ranges) if classes else [()]:
        n = sum(counts)
        if n > own_slots:
            continue
        ce_cost = sum(k * c.cost for k, c in zip(counts, classes, strict=True))
        if ce_cost > budget:
            continue
        for sup in supports:
            combos.append((counts, ce_cost, sup))

    def profile_rate(counts, sup, profile) -> tuple[int, int]:
        rate = sup[1] + front_support_rate
        add = sup[2]
        for k, c in zip(counts, classes, strict=True):
            if k and (not c.targets or profile[targets_used.index(c.targets)]):
                rate += k * c.team_rate
                add += k * c.team_add
        return rate, add

    def upper_bound(counts, sup) -> int:
        """忽略 COST 的最好情形：必选从者先各占一个前 / 后排位置（枚举站位），其余位置按得分从高到低填自由成员。
        必选约束进入上界后剪枝才有效（原先忽略必选，指定从者越多评估的组合越多）。"""
        free_f: list[int] = []
        free_b: list[int] = []
        req: list[tuple[int, int]] = []
        for g in group_info:
            rate, add = profile_rate(counts, sup, g[3])
            sf = _member_score(quest_bond, True, rate, add, cap, rules)
            sb = _member_score(quest_bond, False, rate, add, cap, rules)
            if g[0][0] == "req":
                req.append((sf, sb, g[0][1]))
            else:
                free_f += [sf] * len(g[1])
                free_b += [sb] * len(g[1])
        free_f.sort(reverse=True)
        free_b.sort(reverse=True)
        pf = [0]
        for v in free_f[:n_front]:
            pf.append(pf[-1] + v)
        pb = [0]
        for v in free_b[:n_back]:
            pb.append(pb[-1] + v)
        best = NEG
        if required_front:  # 必选从者的站位固定：按指定顺序先占前排
            front_set = {k for k, r in enumerate(req) if r[2] < n_front}
            a, b = len(front_set), len(req) - len(front_set)
            if b > n_back:
                return NEG
            sc = sum(req[k][0] if k in front_set else req[k][1] for k in range(len(req)))
            return sc + pf[min(n_front - a, len(pf) - 1)] + pb[min(n_back - b, len(pb) - 1)]
        for a in range(0, min(len(req), n_front) + 1):
            b = len(req) - a
            if b > n_back:
                continue
            for front_set in itertools.combinations(range(len(req)), a):
                sc = sum(req[k][0] if k in front_set else req[k][1] for k in range(len(req)))
                free_front = min(n_front - a, len(pf) - 1)
                free_back = min(n_back - b, len(pb) - 1)
                best = max(best, sc + pf[free_front] + pb[free_back])
        return best

    scored = sorted(((upper_bound(c, s), c, cc, s) for c, cc, s in combos), key=lambda x: -x[0])
    full_mask = (1 << len(required)) - 1
    best_total, best_plan = NEG, None
    found: list[tuple[int, tuple]] = []
    evaluated = 0
    timed_out = False
    for ub, counts, ce_cost, sup in scored:
        if time.monotonic() > deadline:
            timed_out = True
            break
        if best_plan is not None and ub <= best_total and len(found) > alternatives:
            break
        if ub < (found[-1][0] if len(found) > alternatives else NEG):
            continue
        evaluated += 1
        n_ce = sum(counts)
        cap_cost = budget - ce_cost
        # dp[(f, b, mask)] = list over cost → (score, picks)
        dp: dict[tuple[int, int, int], dict[int, tuple[int, tuple]]] = {(0, 0, 0): {0: (0, ())}}
        for gi, (key, members, cost, profile) in enumerate(group_info):
            if time.monotonic() > deadline:
                timed_out = True
                break
            rate, add = profile_rate(counts, sup, profile)
            s_front = _member_score(quest_bond, True, rate, add, cap, rules)
            s_back = _member_score(quest_bond, False, rate, add, cap, rules)
            is_req = key[0] == "req"
            size = len(members)
            nxt: dict[tuple[int, int, int], dict[int, tuple[int, tuple]]] = {k: dict(v) for k, v in dp.items()}
            for (f, b, mask), by_cost in dp.items():
                for a in range(0, min(size, n_front - f) + 1):
                    for c in range(0, min(size - a, n_back - b) + 1):
                        if a == 0 and c == 0:
                            continue
                        if is_req and required_front and (a, c) != ((1, 0) if key[1] < n_front else (0, 1)):
                            continue
                        add_cost = (a + c) * cost
                        new_mask = mask | (1 << key[1]) if is_req else mask
                        gain = a * s_front + c * s_back
                        tgt = nxt.setdefault((f + a, b + c, new_mask), {})
                        for spent, (score, picks) in by_cost.items():
                            nc = spent + add_cost
                            if nc > cap_cost:
                                continue
                            cand = score + gain
                            if cand > tgt.get(nc, (NEG,))[0]:
                                tgt[nc] = (cand, (*picks, (gi, a, c)))
            dp = nxt
        if timed_out:  # 这一组合的动态规划没算完，结果不完整，丢弃
            break
        best_here = (NEG, None, 0)
        for (f, b, mask), by_cost in dp.items():
            if mask != full_mask or f + b - len(no_ce) < n_ce:  # 不带羁绊礼装的成员不占礼装位
                continue
            for spent, (score, picks) in by_cost.items():
                if score > best_here[0]:
                    best_here = (score, picks, spent)
        if best_here[1] is None:
            continue
        plan = (best_here[0], counts, sup, best_here[1], ce_cost + best_here[2])
        found.append((best_here[0], plan))
        found.sort(key=lambda x: -x[0])
        if best_here[0] > best_total:
            best_total, best_plan = best_here[0], plan
    if best_plan is None:
        if timed_out:
            raise SolverError("计算超时：条件太多，暂时没算出结果，可以放宽限制（如去掉部分必带从者）后再问")
        raise SolverError("在当前 COST 与条件下找不到可行的队伍")
    # 没超时：循环只在「剩余组合的上界都不超过当前最好值」时提前结束，因此结果已证明最优；超时则只是目前最好的
    proven = not timed_out

    def materialize(plan) -> tuple[list[BondMember], int]:
        _score, counts, sup, picks, cost_used = plan
        front_ids, back_ids = [], []
        for gi, a, c in picks:
            members = group_info[gi][1]
            front_ids += members[:a]
            back_ids += members[a : a + c]
        ce_list = [rep for k, c in zip(counts, classes, strict=True) for rep in c.ids[:k]]
        wearers = front_ids + back_ids
        members: list[BondMember] = []
        for pos, svt in zip(front_slots, front_ids, strict=False):
            members.append(BondMember(pos, svt))
        for pos, svt in zip(back_slots, back_ids, strict=False):
            members.append(BondMember(pos, svt))
        # 礼装效果是全队的，与佩戴者无关：依次分给可以佩戴的成员（「不带羁绊礼装」的成员跳过）
        slots = iter(range(len(ce_list)))
        assigned: list[BondMember] = []
        for m in members:
            i = None if m.entity_id in no_ce else next(slots, None)
            assigned.append(
                BondMember(
                    m.position,
                    m.entity_id,
                    ce_id=ce_list[i][0] if i is not None else None,
                    ce_limit_break=ce_list[i][1] if i is not None else True,
                )
            )
        members = assigned
        assert len(ce_list) <= len([w for w in wearers if w not in no_ce])
        if with_support:
            members.append(BondMember(SUPPORT_POSITION, None, support=True, ce_id=sup[0]))
        return sorted(members, key=lambda m: m.position), cost_used

    best_members, cost_used = materialize(best_plan)
    chosen = {m.entity_id for m in best_members if m.entity_id}
    substitutes: dict[int, list[int]] = {}
    for gi, _a, _c in best_plan[3]:
        key = group_info[gi][0]
        if key[0] != "free":
            continue
        others = [svt for svt in peers[key] if svt not in chosen]
        for svt in group_info[gi][1]:
            if svt in chosen:
                substitutes[svt] = others[:SUBSTITUTE_SHOWN]
    verified = team_bond(
        store, quest_bond, best_members, event_id=event_id, rules=rules, ce_label=lambda i: _ce_name(store, i)
    )
    total = sum(m.bond for m in verified.members)
    if total != best_total:  # 精确复算与求解不一致说明实现有误：如实报告，不掩盖
        raise SolverError("计算结果核对不一致，请稍后再试")
    alts = []
    seen = {best_total}
    for score, plan in found:
        if score in seen:
            continue
        seen.add(score)
        alts.append((score, materialize(plan)[0]))
        if len(alts) >= alternatives:
            break
    notes = ["未计入冠位从者与第三礼装、从者活动被动、活动加成"]
    if box.servants is not None:
        notes.append("按导入的持有数据计算")
    return SolveResult(
        team=verified,
        members=best_members,
        total=total,
        proven_optimal=proven,
        evaluated_combos=evaluated,
        total_combos=len(scored),
        cost_used=cost_used,
        budget=budget,
        notes=notes,
        alternatives=alts,
        substitutes=substitutes,
    )
