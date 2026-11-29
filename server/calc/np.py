"""首回合 NP（R6.2，ADR-034：按公开规则独立实现）。

首回合第一次出卡前，前排成员能攒到多少 NP：

- 开场：礼装开场充能（按满破 / 未满破版本）、附加技能 2「魔力装填」（需指定已解放的等级）
- 技能：前排三人主动技能中的立即充能（``gainNp``），按 L3 作用对象语义分配——自身、全体（含 / 不含自己）、
  可选单体（优先给主力）；非可选单体（如「HP 最低者」）与随机目标不计入
- 魔术礼装：充能技能按礼装等级取值；若有换人技能，被换下者先放完技能，再换上后排一名并放其技能，
  自动挑选对主力最有利的后排成员
- 不计入：条件触发的充能、按敌人 / 特性数量叠加的充能（``gainNpTargetSum`` 等）、宝具充能（首回合尚未开宝具）
数值单位：Atlas ``gainNp`` 的 Value 为 1/100 %（2000 = 20%）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from server.gamedata.model import FuncFact, SkillVariant
from server.gamedata.query import _selected_variants
from server.gamedata.store import FactStore
from server.gamedata.targets import target_spec

NP_FUNC = "gainNp"
SPECIAL_NP_FUNCS = ("gainNpTargetSum", "gainNpIndividualSum", "gainNpBuffIndividualSum", "gainNpFromTargets")
FRONT = (0, 1, 2)
GAUGE_MAX = 300  # NP 槽上限（%）
# 能开宝具的 NP（%）：游戏中 99% 会近似为 100% 而可以开宝具（Laplace 2026-11-29）
NP_READY_PCT = 99
APPEND_MANA_LOADING = 101  # Atlas 附加技能编号从 100 起：101 为附加技能 2「魔力装填」


@dataclass(frozen=True)
class NpMember:
    position: int  # 0–2 前排、3–5 后排
    entity_id: int | None
    skill_levels: tuple[int, int, int] = (10, 10, 10)
    append2_level: int = 0  # 附加技能 2「魔力装填」等级；0 = 未解放
    ce_id: int | None = None
    ce_limit_break: bool = True
    support: bool = False
    extra_ces: tuple[tuple[int, bool], ...] = ()  # 冠位从者的第二 / 第三礼装 (礼装, 是否满破)
    extra_sources: tuple[tuple[str, float], ...] = ()  # 其他开场充能（职阶星图 / 冠位强化盘），百分比
    skill_ids: tuple[int | None, ...] = ()  # 记录中的技能版本（分享队伍）；为空时按最新版本


@dataclass(frozen=True)
class NpSource:
    label: str
    percent: float


@dataclass
class MemberNp:
    position: int
    entity_id: int
    sources: list[NpSource] = field(default_factory=list)

    @property
    def total(self) -> float:
        return min(sum(s.percent for s in self.sources), GAUGE_MAX)


@dataclass
class FirstTurnNp:
    attacker: int  # 主力的编队位置
    members: dict[int, MemberNp]  # 位置 → 首回合出卡前 NP
    swap: tuple[int, int] | None  # (换下的前排位置, 换上的后排位置)
    notes: list[str] = field(default_factory=list)

    @property
    def attacker_np(self) -> float:
        return self.members[self.attacker].total


def _pct(value: int | None) -> float:
    return (value or 0) / 100


def _immediate_np_facts(store: FactStore, entity_id: int, source: str, owner_ids: set[int]) -> list[FuncFact]:
    return [
        f
        for f, _ in store.facts_of_entity(entity_id)
        if f.source == source and f.owner_id in owner_ids and f.func_type == NP_FUNC and f.trigger is None
    ]


def _special_np(store: FactStore, entity_id: int, owner_ids: set[int]) -> bool:
    return any(
        f.source == "active"
        and f.owner_id in owner_ids
        and (f.func_type in SPECIAL_NP_FUNCS or (f.func_type == NP_FUNC and f.trigger))
        for f, _ in store.facts_of_entity(entity_id)
    )


def active_skills(store: FactStore, entity_id: int) -> dict[int, SkillVariant]:
    """各技能槽（1–3）最新版本。"""
    allowed = _selected_variants(store, "latest", None)
    out: dict[int, SkillVariant] = {}
    for key, v in store.variants.items():
        if v.entity_id == entity_id and v.source == "active" and key in allowed:
            out[v.num] = v
    return out


def member_skill(store: FactStore, m: NpMember, num: int) -> SkillVariant | None:
    """成员第 num 个技能（1–3）：优先用记录中的技能版本（如分享队伍的强化前 / 形态切换技能），否则取最新版本。"""
    sid = m.skill_ids[num - 1] if num - 1 < len(m.skill_ids) else None
    if sid is not None:
        v = store.variants.get((m.entity_id, "active", sid))
        if v is not None:
            return v
    return active_skills(store, m.entity_id).get(num)


def _skill_label(store: FactStore, owner: int, v: SkillVariant) -> str:
    name = store.entities[owner].name_cn if owner in store.entities else "从者"
    return f"{name}：技能{v.num}" + (f"「{v.name_cn}」" if v.name_cn else "")


def _apply(
    fact: FuncFact,
    level: int,
    actor: int,
    attacker: int,
    field_pos: dict[int, int],
    members: dict[int, MemberNp],
    label: str,
    notes: set[str],
) -> None:
    """把一个充能函数按作用对象分配到前排成员。actor / attacker 为编队位置；field_pos 为前排位置 → 编队位置。"""
    t = fact.target
    value = _pct(fact.value_at(level=level))
    if not value or t.side != "ally":
        return
    on_field = list(field_pos.values())
    if t.scope == "self":
        targets = [actor]
    elif t.scope == "all":
        targets = [p for p in on_field if (p == actor and t.includes_self) or (p != actor and t.includes_others)]
    elif t.scope == "single" and t.selectable:
        ok = (attacker == actor and t.includes_self) or (attacker != actor and t.includes_others)
        targets = [attacker] if ok and attacker in on_field else []
    else:
        notes.add("非可选单体或随机目标的充能未计入")
        return
    for p in targets:
        members[p].sources.append(NpSource(label, value))


def _use_skills(
    store: FactStore,
    m: NpMember,
    attacker: int,
    field_pos: dict[int, int],
    members: dict[int, MemberNp],
    notes: set[str],
) -> None:
    skills = active_skills(store, m.entity_id)
    for num, v in sorted(skills.items()):
        level = m.skill_levels[num - 1] if num - 1 < len(m.skill_levels) else 10
        label = _skill_label(store, m.entity_id, v) + (f"（{level}级）" if level != 10 else "")
        for fact in _immediate_np_facts(store, m.entity_id, "active", {v.id}):
            _apply(fact, level, m.position, attacker, field_pos, members, label, notes)
        if _special_np(store, m.entity_id, {v.id}):
            notes.add(f"{_skill_label(store, m.entity_id, v)} 含条件触发或按数量叠加的充能，未计入")


def _start_np(store: FactStore, m: NpMember, target: MemberNp) -> None:
    for ce_id, limit_break in ((m.ce_id, m.ce_limit_break), *m.extra_ces):
        if not ce_id or ce_id not in store.entities:
            continue
        allowed = _selected_variants(store, "latest", None if limit_break else 0)
        owners = {oid for (eid, src, oid) in allowed if eid == ce_id and src == "equip"}
        for fact in _immediate_np_facts(store, ce_id, "equip", owners):
            if fact.target.raw == "self":
                name = store.entities[ce_id].name_cn or "礼装"
                target.sources.append(NpSource(f"礼装「{name}」开场", _pct(fact.value_at(level=1))))
    for label, pct in m.extra_sources:
        target.sources.append(NpSource(label, pct))
    if m.append2_level > 0:
        for (eid, src, oid), v in store.variants.items():
            if eid == m.entity_id and src == "append" and v.num == APPEND_MANA_LOADING:
                for fact in _immediate_np_facts(store, m.entity_id, "append", {oid}):
                    target.sources.append(
                        NpSource(f"附加技能 2（{m.append2_level}级）开场", _pct(fact.value_at(level=m.append2_level)))
                    )
                break


def _mc_charges(
    mc, mc_level: int, attacker: int, on_field: list[int], members: dict[int, MemberNp], skip: int | None
) -> None:
    for sk in mc.skills:
        if sk.index == skip:
            continue
        for target_raw, values in sk.np_charges:
            if not values:
                continue
            value = _pct(values[min(max(mc_level, 1), len(values)) - 1])
            spec = target_spec(target_raw)
            label = f"御主技能{sk.index + 1}「{sk.name_cn or sk.name}」"
            if spec.scope == "all":
                for p in on_field:
                    members[p].sources.append(NpSource(label, value))
            elif spec.scope == "single" and spec.selectable and attacker in on_field:
                members[attacker].sources.append(NpSource(label, value))


def first_turn_np(
    store: FactStore,
    team: list[NpMember],
    *,
    attacker: int = 0,
    mystic_code_id: int | None = None,
    mystic_code_level: int = 10,
    allow_order_change: bool = True,
) -> FirstTurnNp:
    """主力（编队位置 attacker）首回合出卡前最多能攒多少 NP；若魔术礼装可换人，自动挑选最有利的换人方案。"""
    by_pos = {m.position: m for m in team if m.entity_id is not None}
    if attacker not in by_pos or attacker not in FRONT:
        raise ValueError("主力需要在前排")
    mc = store.mystic_code(mystic_code_id) if mystic_code_id else None
    order_change = next((sk.index for sk in mc.skills if sk.order_change), None) if mc else None

    def scenario(swap: tuple[int, int] | None) -> FirstTurnNp:
        notes: set[str] = set()
        members = {p: MemberNp(p, m.entity_id) for p, m in by_pos.items()}
        for p, m in by_pos.items():
            if p in FRONT:
                _start_np(store, m, members[p])
        field_pos = {p: p for p in FRONT if p in by_pos}
        for p in sorted(field_pos):
            _use_skills(store, by_pos[p], attacker, field_pos, members, notes)
        if swap is not None:
            out_pos, in_pos = swap
            field_pos.pop(out_pos, None)
            field_pos[in_pos] = in_pos
            _start_np(store, by_pos[in_pos], members[in_pos])
            _use_skills(store, by_pos[in_pos], attacker, field_pos, members, notes)
        if mc is not None:
            _mc_charges(
                mc, mystic_code_level, attacker, list(field_pos.values()), members, order_change if swap else None
            )
        shown = {p: mb for p, mb in members.items() if p in field_pos.values()}
        return FirstTurnNp(attacker, shown, swap, sorted(notes))

    best = scenario(None)
    if allow_order_change and order_change is not None:
        backups = [p for p in by_pos if p not in FRONT]
        outs = [p for p in FRONT if p in by_pos and p != attacker]
        for out_pos in outs:
            for in_pos in backups:
                cand = scenario((out_pos, in_pos))
                if cand.attacker_np > best.attacker_np:
                    best = cand
    if mc is None and mystic_code_id:
        best.notes.append("未找到该魔术礼装，未计入御主技能")
    return best


# ── 按实际操作重放（分享链接） ─────────────────────────────────


@dataclass(frozen=True)
class ReplayAction:
    slot: int | None  # 前排位置（0–2）；None 为御主技能
    skill: int  # 技能序号（0 起）
    player_target: int  # 选择的前排位置


def replay_first_turn(
    store: FactStore,
    team: list[NpMember],
    actions: list[ReplayAction],
    *,
    mystic_code_id: int | None = None,
    mystic_code_level: int = 10,
    swaps: list[tuple[int, int]] | None = None,
) -> dict[int, MemberNp]:
    """按记录的首回合操作（第一次出卡前）重放充能，返回前排各编队位置的 NP。"""
    by_pos = {m.position: m for m in team if m.entity_id is not None}
    members = {p: MemberNp(p, m.entity_id) for p, m in by_pos.items()}
    field = {i: i for i in FRONT if i in by_pos}  # 前排位置 → 编队位置
    backup = {i: 3 + i for i in range(3) if 3 + i in by_pos}  # 后排序号 → 编队位置
    for p in field.values():
        _start_np(store, by_pos[p], members[p])
    mc = store.mystic_code(mystic_code_id) if mystic_code_id else None
    pending = list(swaps or [])
    notes: set[str] = set()
    for act in actions:
        if act.slot is None:
            sk = mc.skills[act.skill] if mc and 0 <= act.skill < len(mc.skills) else None
            if sk is None:
                continue
            if sk.order_change and pending:
                on_idx, back_idx = pending.pop(0)
                if on_idx in field and back_idx in backup:
                    field[on_idx], backup[back_idx] = backup[back_idx], field[on_idx]
                    _start_np(store, by_pos[field[on_idx]], members[field[on_idx]])
                continue
            target = field.get(act.player_target)
            _mc_charges(
                mc, mystic_code_level, target if target is not None else -1, list(field.values()), members, None
            )
            # 单体御主技能只给所选目标：_mc_charges 以 attacker 参数表示所选目标
            continue
        actor = field.get(act.slot)
        if actor is None:
            continue
        m = by_pos[actor]
        v = member_skill(store, m, act.skill + 1)
        if v is None:
            continue
        level = m.skill_levels[act.skill] if act.skill < len(m.skill_levels) else 10
        chosen = field.get(act.player_target, actor)
        for fact in _immediate_np_facts(store, m.entity_id, "active", {v.id}):
            _apply(fact, level, actor, chosen, dict(field), members, _skill_label(store, m.entity_id, v), notes)
    return {p: members[p] for p in field.values()}
