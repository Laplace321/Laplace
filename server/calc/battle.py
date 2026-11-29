"""多回合战斗模拟与技能时机搜索（L5，R6.3e，ADR-039）。

目标：周回本「一回合一面」——第 t 回合只靠宝具清掉第 t 波。每回合：
1. 放技能（前排从者技能、御主技能、换人），单体效果指定给某位队友
2. 开宝具（NP ≥ 99% 的前排从者，游戏中 99% 近似为 100%，顺序可选；第 2、3 个宝具 OC +1、+2）
   宝具内：伤害前效果 → 伤害（逐 Hit 拆分，随机数取最低 0.9）→ NP 回收（过量击杀 ×1.5）→ 伤害后效果
3. 回合结束：回合末充能（regainNp）、前排 Buff 回合数 -1、前排技能与御主技能冷却 -1

技能时机按回合深度优先搜索（每回合枚举技能子集、单体目标、宝具顺序），找到第一套成立的方案即返回；
同一状态去重，并设时间上限。

未计入（结果中注明）：普通指令卡与暴击、条件触发与概率生效的效果、敌方被动与关卡场地效果、
按数量叠加的充能 / 特攻、敌人行动。
"""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field, replace

from server.calc.attack import (
    RANDOM_MIN,
    AttackSetup,
    BuffEntry,
    EnemyTarget,
    Fighter,
    _facts,
    _match,
    _name,
    buff_actions,
    damage_input,
    fighter_traits,
    master_skill_boost,
    static_setup,
    variant,
)
from server.calc.damage import calculate_damage
from server.calc.np_gain import NpGainInput, attack_np_gain, split_hits
from server.gamedata.model import FuncFact
from server.gamedata.store import FactStore
from server.gamedata.targets import TargetSpec, target_spec

GAUGE_MAX = 30000  # 0.01% 单位
NP_READY = 9900  # 0.01% 单位；99% 即可开宝具（游戏近似为 100%，Laplace 2026-11-29）
NP_UNIT = 10000  # 100%：OC 档位按 100% / 200% / 300% 划分
FRONT = (0, 1, 2)
MAX_OC = 5
# 与模拟相关的 Buff 动作：伤害乘区 + NP 获取 + OC + 回合末充能
SIM_ACTIONS = (
    "commandNpAtk",
    "commandNpDef",
    "atk",
    "defence",
    "specialdefence",
    "damage",
    "damageIndividuality",
    "damageIndividualityActiveonly",
    "damageDef",
    "npdamage",
    "damageSpecial",
    "givenDamage",
    "receiveDamage",
    "dropNp",
    "chagetd",
    "turnendNp",
)


# ── 效果 ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Effect:
    kind: str  # buff / np / cd
    spec: TargetSpec
    value: int
    label: str
    buff_type: str = ""
    turns: int = -1
    count: int = -1
    ck_self: tuple[int, ...] = ()
    ck_op: tuple[int, ...] = ()
    functvals: tuple[int, ...] = ()


def _sim_buff_types() -> set[str]:
    actions = buff_actions()
    out: set[str] = set()
    for a in SIM_ACTIONS:
        out |= set(actions.get(a, {}).get("plusTypes", [])) | set(actions.get(a, {}).get("minusTypes", []))
    return out


def compile_effects(facts: list[FuncFact], kw: dict, label: str, notes: set[str]) -> list[Effect]:
    """技能 / 宝具函数 → 模拟用效果；无关效果（回复、产星、无敌等）丢弃。"""
    relevant = _sim_buff_types()
    out: list[Effect] = []
    for f in facts:
        if f.trigger is not None:
            notes.add(f"{label} 含条件触发的效果，未计入")
            continue
        rate = f.field_at("Rate", **kw)
        if f.func_type.startswith("addState") and f.buff is not None:
            if f.buff.type not in relevant:
                continue
            if rate is not None and 0 < rate < 1000:
                notes.add(f"{label} 含概率生效的效果，未计入")
                continue
            out.append(
                Effect(
                    "buff",
                    f.target,
                    f.value_at(**kw) or 0,
                    label,
                    f.buff.type,
                    f.turn_at(**kw) if f.turn_at(**kw) is not None else -1,
                    f.count_at(**kw) if f.count_at(**kw) is not None else -1,
                    f.buff.ck_self,
                    f.buff.ck_op,
                    f.functvals,
                )
            )
        elif f.func_type == "gainNp":
            out.append(Effect("np", f.target, f.value_at(**kw) or 0, label, functvals=f.functvals))
        elif f.func_type == "shortenSkill":
            out.append(Effect("cd", f.target, f.value_at(**kw) or 0, label, functvals=f.functvals))
        elif f.func_type in ("gainNpTargetSum", "gainNpIndividualSum", "gainNpBuffIndividualSum", "gainNpFromTargets"):
            notes.add(f"{label} 含按数量叠加的充能，未计入")
    return out


@dataclass(frozen=True)
class Skill:
    owner: int  # 编队位置
    num: int
    label: str
    cooldown: int
    effects: tuple[Effect, ...]
    single_ally: bool  # 含可选单体的我方效果


def compile_skill(
    store: FactStore, f: Fighter, num: int, notes: set[str], quest_traits: frozenset[int] | None = None
) -> Skill | None:
    v = variant(store, f.entity_id, "active", num, f.skill_ranks[num - 1])
    if v is None:
        return None
    lv = f.skill_levels[num - 1]
    label = f"{_name(store, f.entity_id)} 技能{num}「{v.name_cn or v.name}」"
    effects = tuple(
        compile_effects(_facts(store, f.entity_id, "active", v.id, quest_traits), {"level": lv}, label, notes)
    )
    cd = v.cooldown[min(lv, len(v.cooldown)) - 1] if v.cooldown else 0
    single = any(e.spec.side == "ally" and e.spec.scope == "single" and e.spec.selectable for e in effects)
    return Skill(f.position, num, label, cd, effects, single)


@dataclass(frozen=True)
class McSkill:
    index: int
    label: str
    cooldown: int
    effects: tuple[Effect, ...]
    order_change: bool
    single_ally: bool


def compile_mc(mc, level: int) -> list[McSkill]:
    out = []
    lv = min(max(level, 1), 10)
    for sk in mc.skills:
        label = f"御主技能{sk.index + 1}「{sk.name_cn or sk.name}」"
        effects: list[Effect] = []
        for target_raw, values in sk.np_charges:
            if values:
                effects.append(Effect("np", target_spec(target_raw), values[min(lv, len(values)) - 1], label))
        relevant = _sim_buff_types()
        for i, (target_raw, buff_type, values, ck_self, ck_op) in enumerate(sk.buffs):
            if not values or buff_type not in relevant:
                continue
            turns = (
                sk.buff_turns[i][min(lv, len(sk.buff_turns[i])) - 1]
                if i < len(sk.buff_turns) and sk.buff_turns[i]
                else -1
            )
            counts = (
                sk.buff_counts[i][min(lv, len(sk.buff_counts[i])) - 1]
                if i < len(sk.buff_counts) and sk.buff_counts[i]
                else -1
            )
            effects.append(
                Effect(
                    "buff",
                    target_spec(target_raw),
                    values[min(lv, len(values)) - 1],
                    label,
                    buff_type,
                    turns,
                    counts,
                    ck_self,
                    ck_op,
                )
            )
        cd = sk.cooldown[min(lv, len(sk.cooldown)) - 1] if sk.cooldown else 0
        single = any(e.spec.side == "ally" and e.spec.scope == "single" and e.spec.selectable for e in effects)
        if effects or sk.order_change:
            out.append(McSkill(sk.index, label, cd, tuple(effects), sk.order_change, single))
    return out


# ── 状态 ────────────────────────────────────────────────────


@dataclass
class BuffInst:
    entry: BuffEntry
    turns: int
    count: int
    functvals: tuple[int, ...] = ()


@dataclass
class Unit:
    fighter: Fighter
    np: int
    cds: list[int]
    buffs: list[BuffInst] = field(default_factory=list)

    def copy(self) -> Unit:
        return Unit(
            self.fighter,
            self.np,
            list(self.cds),
            [BuffInst(b.entry, b.turns, b.count, b.functvals) for b in self.buffs],
        )


@dataclass
class Foe:
    target: EnemyTarget
    bars: tuple[int, ...]
    bar: int
    hp: int
    debuffs: list[BuffInst] = field(default_factory=list)

    @property
    def alive(self) -> bool:
        return self.hp > 0

    def copy(self) -> Foe:
        return Foe(
            self.target,
            self.bars,
            self.bar,
            self.hp,
            [BuffInst(b.entry, b.turns, b.count, b.functvals) for b in self.debuffs],
        )


@dataclass
class State:
    units: dict[int, Unit]  # 编队位置 → 单位
    front: list[int]  # 场上 3 个位置（存编队位置）
    back: list[int]
    mc_cds: dict[int, int]
    foes: list[Foe] = field(default_factory=list)

    def copy(self) -> State:
        return State(
            {k: u.copy() for k, u in self.units.items()},
            list(self.front),
            list(self.back),
            dict(self.mc_cds),
            [f.copy() for f in self.foes],
        )

    def signature(self) -> tuple:
        return (
            tuple(self.front),
            tuple(sorted(self.mc_cds.items())),
            tuple(
                (
                    k,
                    u.np,
                    tuple(u.cds),
                    tuple(sorted((b.entry.buff_type, b.entry.value, b.turns, b.count) for b in u.buffs)),
                )
                for k, u in sorted(self.units.items())
            ),
        )


# ── 记录 ────────────────────────────────────────────────────


@dataclass
class NpHit:
    attacker: int
    oc: int
    np_before: int
    refund: int
    damages: list[tuple[str, int, int, bool]]  # (敌人, 最低伤害, 打前血量, 是否击破)


@dataclass
class TurnLog:
    turn: int
    actions: list[str]
    nps: list[NpHit]
    np_after: dict[int, int]
    cleared: bool


@dataclass
class BattleResult:
    success: bool
    turns: list[TurnLog]
    reached_wave: int
    reason: str
    explored: int
    timed_out: bool
    notes: list[str]


# ── 模拟器 ──────────────────────────────────────────────────


class Simulator:
    def __init__(
        self,
        store: FactStore,
        team: list[Fighter],
        waves: list[list[EnemyTarget]],
        *,
        mystic_code=None,
        mystic_code_level: int = 10,
        start_np: dict[int, int] | None = None,
        time_limit: float = 15.0,
        quest_traits: frozenset[int] | None = None,
        field_buffs: tuple = (),
    ):
        self.store = store
        self.quest_traits = quest_traits
        self.field_buffs = field_buffs
        self.team = {f.position: f for f in team}
        self.waves = waves
        self.notes: set[str] = set()
        self.skills: dict[tuple[int, int], Skill] = {}
        for f in team:
            for num in (1, 2, 3):
                sk = compile_skill(store, f, num, self.notes, quest_traits)
                if sk is not None and sk.effects:
                    self.skills[(f.position, num)] = sk
        self.mc = compile_mc(mystic_code, mystic_code_level) if mystic_code else []
        self.start_np = start_np or {}
        self.setups: dict[int, AttackSetup | None] = {}
        self.traits = {}
        for f in team:
            self.traits[f.position] = fighter_traits(store, f)
        self.time_limit = time_limit
        self.deadline = 0.0
        self.explored = 0
        self.best: tuple[int, list[TurnLog], str] = (0, [], "")
        self.seen: set = set()
        self._np_cache: dict[int, tuple] = {}
        self._damage_cache: dict[tuple, tuple[int, int, int, int]] = {}
        self._np_effect_cache: dict[tuple[int, int], tuple[list[Effect], list[Effect]]] = {}

    # ---- 基础 ----

    def _setup(self, pos: int) -> AttackSetup | None:
        if pos not in self.setups:
            try:
                self.setups[pos] = static_setup(
                    self.store,
                    self.team[pos],
                    [p for p in FRONT if p in self.team],
                    self.notes,
                    self.quest_traits,
                    self.field_buffs,
                )
            except ValueError:
                self.setups[pos] = None
        return self.setups[pos]

    def initial(self) -> State:
        units = {}
        for pos, f in self.team.items():
            units[pos] = Unit(f, min(GAUGE_MAX, self.start_np.get(pos, 0)), [0, 0, 0])
        front = [p for p in FRONT if p in units]
        back = sorted(p for p in units if p not in FRONT)
        return State(units, front, back, {m.index: 0 for m in self.mc})

    def _spawn(self, state: State, wave: int) -> None:
        state.foes = [Foe(e, e.hp or (1,), 0, (e.hp or (1,))[0]) for e in self.waves[wave]]

    # ---- 效果 ----

    def _ally_targets(self, state: State, actor: int | None, e: Effect, chosen: int | None) -> list[int]:
        s = e.spec
        if s.scope == "self":
            targets = [actor] if actor is not None else []
        elif s.scope == "all":
            targets = [
                p
                for p in state.front
                if (actor is None)
                or (p == actor and s.includes_self is not False)
                or (p != actor and s.includes_others is not False)
            ]
        elif s.scope == "single" and s.selectable:
            if chosen is None:
                return []
            ok = (
                actor is None
                or (chosen == actor and s.includes_self is not False)
                or (chosen != actor and s.includes_others is not False)
            )
            targets = [chosen] if ok and chosen in state.front else []
        else:
            self.notes.add(f"{e.label} 含非可选单体或随机目标的效果，未计入")
            return []
        if e.functvals:
            targets = [p for p in targets if _match(e.functvals, self.traits[p])]
        return targets

    def _apply(self, state: State, actor: int | None, e: Effect, chosen: int | None, foe_target: int | None) -> None:
        if e.spec.side == "enemy":
            if e.kind != "buff":
                return
            idx = [i for i, f in enumerate(state.foes) if f.alive]
            if e.spec.scope == "single":
                idx = [foe_target] if foe_target is not None and foe_target in idx else idx[:1]
            for i in idx:
                entry = BuffEntry(e.label, e.buff_type, e.value, True, e.ck_self, e.ck_op, True)
                state.foes[i].debuffs.append(BuffInst(entry, e.turns, e.count))
            return
        if e.spec.side != "ally":
            return
        for p in self._ally_targets(state, actor, e, chosen):
            u = state.units[p]
            value = e.value
            if actor is None and e.kind in ("np", "buff"):  # 御主技能：冠位强化盘「御主技能效果提升」
                setup = self._setup(p)
                value = value * (1000 + (master_skill_boost(setup.buffs) if setup else 0)) // 1000
            if e.kind == "np":
                u.np = min(GAUGE_MAX, u.np + value)
            elif e.kind == "cd":
                u.cds = [max(0, c - e.value) for c in u.cds]
            else:
                entry = BuffEntry(e.label, e.buff_type, value, False, e.ck_self, e.ck_op)
                u.buffs.append(BuffInst(entry, e.turns, e.count, e.functvals))

    def _sum_buff(self, u: Unit, action: str, enemy_traits: frozenset[int] | None = None) -> int:
        """该单位身上某一 Buff 动作的净值（含职阶技能 / 附加技能 / 礼装等常驻 Buff），检查自身与对方特性条件。"""
        spec = buff_actions().get(action, {})
        setup = self._setup(u.fighter.position)
        own_traits = self.traits[u.fighter.position]
        if setup is not None:
            from server.calc.attack import CARD_TRAITS, NP_CARD_TRAIT

            own_traits = own_traits | {CARD_TRAITS.get(setup.np_card, 0), NP_CARD_TRAIT}
        entries = [*(setup.buffs if setup else []), *(b.entry for b in u.buffs)]
        total = 0
        for e in entries:
            sign = (
                1
                if e.buff_type in spec.get("plusTypes", [])
                else -1
                if e.buff_type in spec.get("minusTypes", [])
                else 0
            )
            if not sign:
                continue
            if e.ck_self and not _match(e.ck_self, own_traits):
                continue
            if e.ck_op and (enemy_traits is None or not _match(e.ck_op, enemy_traits)):
                continue
            total += sign * e.value
        return total

    # ---- 宝具 ----

    def _fire_np(self, state: State, pos: int, chain_index: int, foe_target: int | None) -> NpHit:
        u = state.units[pos]
        f = u.fighter
        np_v, facts = self._np_facts(pos)
        oc = 1 + max(0, min(2, (u.np - NP_UNIT) // NP_UNIT)) + chain_index + self._sum_buff(u, "chagetd")
        oc = max(1, min(MAX_OC, oc))
        np_before = u.np
        u.np = 0
        kw = {"np_level": f.np_level, "overcharge": oc}
        hit = NpHit(pos, oc, np_before, 0, [])
        if np_v is None:
            return hit
        setup = self._setup(pos)
        before, after = self._np_effects(pos, oc, kw)
        for e in before:
            self._apply(state, pos, e, pos, foe_target)
        if setup is not None:
            hit.refund = self._damage(state, u, setup, oc, foe_target, hit)
            u.np = min(GAUGE_MAX, u.np + hit.refund)
            self._consume_counts(u)
        for e in after:
            self._apply(state, pos, e, pos, foe_target)
        return hit

    def _np_facts(self, pos: int):
        if pos not in self._np_cache:
            f = self.team[pos]
            np_v = variant(self.store, f.entity_id, "np", None, f.np_rank)
            facts = _facts(self.store, f.entity_id, "np", np_v.id, self.quest_traits) if np_v else []
            self._np_cache[pos] = (np_v, facts)
        return self._np_cache[pos]

    def _np_effects(self, pos: int, oc: int, kw: dict) -> tuple[list[Effect], list[Effect]]:
        """宝具伤害前 / 后的效果（按 OC 缓存）。"""
        key = (pos, oc)
        if key not in self._np_effect_cache:
            _, facts = self._np_facts(pos)
            setup = self._setup(pos)
            dmg = setup.damage_fact if setup else None
            label = f"{_name(self.store, self.team[pos].entity_id)} 宝具"
            before = [x for x in facts if dmg is None or x.position < dmg.position]
            after = [x for x in facts if dmg is not None and x.position > dmg.position]
            self._np_effect_cache[key] = (
                compile_effects(before, kw, label, self.notes),
                compile_effects(after, kw, label, self.notes),
            )
        return self._np_effect_cache[key]

    def _damage(self, state: State, u: Unit, setup: AttackSetup, oc: int, foe_target: int | None, hit: NpHit) -> int:
        aoe = "attackEnemyAll" in setup.np_variant.td_effect_flags
        targets = [i for i, fo in enumerate(state.foes) if fo.alive]
        if not aoe:
            targets = [foe_target] if foe_target in targets else targets[:1]
        own = [b.entry for b in u.buffs if not b.functvals or _match(b.functvals, self.traits[u.fighter.position])]
        np_rate = dict(setup.np_variant.td_np_gain).get("np", 0)
        refund = 0
        own_key = tuple(own)
        for i in targets:
            fo = state.foes[i]
            debuffs = tuple(b.entry for b in fo.debuffs)
            # 伤害只取决于主力 Buff、敌人减益、OC 与敌人本身：各搜索分支间大量重复，记忆化
            key = (u.fighter.position, oc, own_key, debuffs, id(fo.target))
            cached = self._damage_cache.get(key)
            if cached is None:
                np_up = min(self._sum_buff(u, "dropNp", fo.target.traits), 4000)
                local = replace(setup, buffs=setup.buffs + own + list(debuffs))
                inp, _applied, _skipped = damage_input(
                    self.store, local, fo.target, targeted=True, random=RANDOM_MIN, overcharge=oc
                )
                cached = (calculate_damage(inp).total, inp.card_up, inp.card_resist, np_up)
                self._damage_cache[key] = cached
            total, card_up, card_resist, np_up = cached
            base = NpGainInput(
                np_rate=np_rate,
                card_type=int(setup.np_card or 2),
                defender_rate=fo.target.td_rate,
                is_np=True,
                card_up=card_up,
                card_resist=card_resist,
                np_gain_up=np_up,
            )
            gain, hp_after, _ = attack_np_gain(base, fo.hp, split_hits(total, setup.np_variant.td_distribution))
            refund += gain
            hit.damages.append((fo.target.name, total, fo.hp, hp_after <= 0))
            fo.hp = hp_after
        for fo in state.foes:
            if fo.hp <= 0 and fo.bar + 1 < len(fo.bars):
                fo.bar += 1
                fo.hp = fo.bars[fo.bar]
        return refund

    def _consume_counts(self, u: Unit) -> None:
        keep = []
        for b in u.buffs:
            if b.count > 0:
                b.count -= 1
                if b.count == 0:
                    continue
            keep.append(b)
        u.buffs = keep

    # ---- 回合 ----

    def _end_turn(self, state: State) -> None:
        for p in state.front:
            u = state.units[p]
            u.np = min(GAUGE_MAX, u.np + max(0, self._sum_buff(u, "turnendNp")))
            kept = []
            for b in u.buffs:
                if b.turns > 0:
                    b.turns -= 1
                    if b.turns == 0:
                        continue
                kept.append(b)
            u.buffs = kept
            u.cds = [max(0, c - 1) for c in u.cds]
        state.mc_cds = {k: max(0, v - 1) for k, v in state.mc_cds.items()}

    def _attackers(self, state: State) -> list[int]:
        return [p for p in state.front if self._setup(p) is not None]

    def _skill_options(self, state: State) -> list[tuple]:
        """本回合可用的技能（含御主技能）；每项 (类型, 键)。"""
        opts: list[tuple] = []
        for p in state.front:
            for num in (1, 2, 3):
                if (p, num) in self.skills and state.units[p].cds[num - 1] == 0:
                    opts.append(("svt", (p, num)))
        for m in self.mc:
            if state.mc_cds.get(m.index, 0) == 0 and not m.order_change:
                opts.append(("mc", m.index))
        return opts

    def _use(self, state: State, opt: tuple, chosen: int | None, log: list[str]) -> None:
        kind, key = opt
        if kind == "svt":
            sk = self.skills[key]
            u = state.units[key[0]]
            u.cds[key[1] - 1] = sk.cooldown
            cd_effects = [e for e in sk.effects if e.kind == "cd"]
            for e in sk.effects:
                if e.kind != "cd":
                    self._apply(state, key[0], e, chosen, None)
            for e in cd_effects:
                self._apply(state, key[0], e, chosen, None)
            target = (
                f"（给{_name(self.store, state.units[chosen].fighter.entity_id)}）"
                if sk.single_ally and chosen is not None
                else ""
            )
            log.append(sk.label + target)
        else:
            m = next(x for x in self.mc if x.index == key)
            state.mc_cds[key] = m.cooldown
            for e in m.effects:
                self._apply(state, None, e, chosen, None)
            target = (
                f"（给{_name(self.store, state.units[chosen].fighter.entity_id)}）"
                if m.single_ally and chosen is not None
                else ""
            )
            log.append(m.label + target)

    def _swaps(self, state: State) -> list[tuple[int, int, McSkill] | None]:
        out: list = [None]
        for m in self.mc:
            if m.order_change and state.mc_cds.get(m.index, 0) == 0 and state.back:
                out += [(i, j, m) for i in range(len(state.front)) for j in range(len(state.back))]
        return out

    # ---- 搜索 ----

    def solve(self) -> BattleResult:
        self.deadline = time.monotonic() + self.time_limit
        state = self.initial()
        logs: list[TurnLog] = []
        ok = self._dfs(state, 0, logs)
        timed_out = time.monotonic() > self.deadline
        if ok:
            return BattleResult(True, logs, len(self.waves), "", self.explored, False, sorted(self.notes))
        reached, best_logs, reason = self.best
        return BattleResult(False, best_logs, reached, reason, self.explored, timed_out, sorted(self.notes))

    def _dfs(self, state: State, wave: int, logs: list[TurnLog]) -> bool:
        if wave >= len(self.waves):
            return True
        if time.monotonic() > self.deadline:
            return False
        sig = (wave, state.signature())
        if sig in self.seen:
            return False
        self.seen.add(sig)
        for swap in self._swaps(state):
            pre = state.copy()
            pre_log: list[str] = []
            if swap is not None:
                i, j, m = swap
                out_pos, in_pos = pre.front[i], pre.back[j]
                pre.front[i], pre.back[j] = in_pos, out_pos
                pre.mc_cds[m.index] = m.cooldown
                pre_log.append(
                    f"{m.label}：{_name(self.store, self.team[out_pos].entity_id)} 换下，{_name(self.store, self.team[in_pos].entity_id)} 上场"
                )
            if self._turn_options(pre, wave, logs, pre_log):
                return True
        return False

    def _turn_options(self, base: State, wave: int, logs: list[TurnLog], pre_log: list[str]) -> bool:
        opts = self._skill_options(base)
        attackers = self._attackers(base)
        # 「立即用不吃亏」的技能直接放：只给我方加不限次数、持续到最后一面的 Buff（早放冷却也早转好）
        remaining = len(self.waves) - wave
        forced = tuple(o for o in opts if self._persistent(o, remaining))
        free = [o for o in opts if o not in forced]
        # 先尝试用得多的组合：周回通常把能放的都放出去
        subsets = sorted(
            (forced + c for r in range(len(free), -1, -1) for c in itertools.combinations(free, r)),
            key=lambda c: -len(c),
        )
        failed: list[frozenset] = []  # 本面打不穿的技能组合：其子集（Buff 更少）同样打不穿
        seen_after: set = set()
        for subset in subsets:
            key = frozenset(subset)
            if any(key <= f for f in failed):
                continue
            need_target = [o for o in subset if self._single(o)]
            target_choices = attackers or list(base.front)
            all_short = True
            for targets in itertools.product(target_choices, repeat=len(need_target)):
                if time.monotonic() > self.deadline:
                    return False
                st = base.copy()
                self._spawn(st, wave)
                actions = list(pre_log)
                tmap = dict(zip(need_target, targets, strict=True))
                for o in subset:
                    self._use(st, o, tmap.get(o), actions)
                sig = st.signature()  # 同名从者的相同技能互换后状态一致，只算一次
                if sig in seen_after:
                    all_short = False
                    continue
                seen_after.add(sig)
                self.explored += 1
                outcome = self._np_phase(st, wave, logs, actions)
                if outcome is True:
                    return True
                if outcome != "short":
                    all_short = False
            if all_short:
                failed.append(key)
        return False

    def _persistent(self, opt: tuple, remaining: int) -> bool:
        kind, key = opt
        effects = self.skills[key].effects if kind == "svt" else next(m for m in self.mc if m.index == key).effects
        return bool(effects) and all(
            e.kind == "buff" and e.spec.side == "ally" and e.count == -1 and (e.turns == -1 or e.turns >= remaining)
            for e in effects
        )

    def _single(self, opt: tuple) -> bool:
        kind, key = opt
        return self.skills[key].single_ally if kind == "svt" else next(m for m in self.mc if m.index == key).single_ally

    def _np_phase(self, st: State, wave: int, logs: list[TurnLog], actions: list[str]) -> bool | str:
        """返回 True（后续回合全部成立）、"short"（本面打不穿或 NP 不足）或 False（本面能清但后续不成立）。"""
        ready = [p for p in st.front if st.units[p].np >= NP_READY]
        if not any(self._setup(p) for p in ready):
            self._record(wave, logs, actions, [], st, "没有能开宝具的输出从者（NP 不足 99%）")
            return "short"
        any_clear = False
        # 宝具组合：输出从者至少一人；辅助宝具可选；顺序全排列
        for r in range(1, len(ready) + 1):
            for order in itertools.permutations(ready, r):
                if not any(self._setup(p) for p in order):
                    continue
                for foe_target in self._foe_targets(st):
                    s2 = st.copy()
                    hits = [self._fire_np(s2, p, k, foe_target) for k, p in enumerate(order)]
                    cleared = all(not f.alive for f in s2.foes)
                    if not cleared:
                        left = [f for f in s2.foes if f.alive]
                        self._record(
                            wave,
                            logs,
                            actions,
                            hits,
                            s2,
                            "、".join(f"{f.target.name}剩 {f.hp:,}" for f in left) + " 未击破",
                        )
                        continue
                    any_clear = True
                    np_after = {p: s2.units[p].np for p in s2.front}
                    self._end_turn(s2)
                    if wave + 1 < len(self.waves) and not self._np_reachable(s2):
                        self._record(
                            wave + 1,
                            [*logs, TurnLog(wave + 1, actions, hits, np_after, True)],
                            [],
                            [],
                            s2,
                            "输出从者的 NP 加上本回合所有可用充能也到不了 99%（可开宝具）",
                        )
                        continue
                    logs.append(TurnLog(wave + 1, actions, hits, np_after, True))
                    if self._dfs(s2, wave + 1, logs):
                        return True
                    logs.pop()
        return False if any_clear else "short"

    def _np_reachable(self, st: State) -> bool:
        """必要条件：下回合至少一名输出从者能到可开宝具的 NP（99%）（现有 NP + 可用技能 / 御主技能的最大充能）。"""
        mc_np = sum(e.value for m in self.mc if st.mc_cds.get(m.index, 0) == 0 for e in m.effects if e.kind == "np")
        can_swap = any(m.order_change and st.mc_cds.get(m.index, 0) == 0 for m in self.mc) and st.back
        pool = list(st.front) + (list(st.back) if can_swap else [])
        for p in pool:
            if self._setup(p) is None:
                continue
            gain = mc_np
            for (owner, num), sk in self.skills.items():
                if owner not in pool or st.units[owner].cds[num - 1] > 0:
                    continue
                for e in sk.effects:
                    if e.kind != "np" or e.spec.side != "ally":
                        continue
                    if e.spec.scope == "self" and owner != p:
                        continue
                    gain += e.value
            if st.units[p].np + gain >= NP_READY:
                return True
        return False

    def _foe_targets(self, st: State) -> list[int | None]:
        """单体宝具的目标：依次尝试每个存活敌人（血量高者优先）。"""
        alive = sorted((i for i, f in enumerate(st.foes) if f.alive), key=lambda i: -st.foes[i].hp)
        return alive or [None]

    def _record(
        self, wave: int, logs: list[TurnLog], actions: list[str], hits: list[NpHit], st: State, reason: str
    ) -> None:
        if wave > self.best[0] or (wave == self.best[0] and not self.best[1]):
            partial = [*logs, TurnLog(wave + 1, actions, hits, {p: st.units[p].np for p in st.front}, False)]
            self.best = (wave, partial, f"第 {wave + 1} 回合：{reason}")


@dataclass(frozen=True)
class TurnPlan:
    """回放用的一回合操作：skills 为 (类型 svt/mc, 键, 单体目标编队位置)；nps 为开宝具顺序；target 为单体宝具目标（敌人序号）。"""

    skills: tuple[tuple[str, object, int | None], ...] = ()
    nps: tuple[int, ...] = ()
    target: int | None = None


def replay(sim: Simulator, plans: list[TurnPlan]) -> tuple[list[TurnLog], State]:
    """按给定操作逐回合执行（不搜索），用于对照样本与解释玩家给出的打法。"""
    state = sim.initial()
    logs: list[TurnLog] = []
    for wave, plan in enumerate(plans):
        sim._spawn(state, wave)
        actions: list[str] = []
        for kind, key, target in plan.skills:
            sim._use(state, (kind, key), target, actions)
        hits = [sim._fire_np(state, p, k, plan.target) for k, p in enumerate(plan.nps)]
        cleared = all(not f.alive for f in state.foes)
        np_after = {p: state.units[p].np for p in state.front}
        logs.append(TurnLog(wave + 1, actions, hits, np_after, cleared))
        sim._end_turn(state)
        if not cleared:
            break
    return logs, state
