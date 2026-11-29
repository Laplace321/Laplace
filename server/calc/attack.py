"""宝具伤害的 Buff 归集与击破判断（R6.3b，ADR-034）。

流程（首回合、第一次出卡时）：
1. 主力 ATK：从者等级 ATK + 芙芙 + 礼装等级 ATK
2. 收集 Buff（按时间顺序）：主力职阶技能、礼装、附加技能 → 前排（及换人上场者）放的技能 → 魔术礼装技能 → 主力宝具中伤害之前的效果
   - 我方 Buff 按作用对象语义落到主力（可选单体默认给主力），对敌减益落到目标敌人（全体 / 所选单体）
   - 生效条件：Buff 的自身条件（ckSelfIndv，含卡色 4001–4004、宝具卡 4007）、对方条件（ckOpIndv，特攻）、
     作用对象特性筛选（functvals）
3. 按游戏 Buff 规则表（BuffAction）把 Buff 类型归入乘区，并按规则表上限截断净值
4. 交给 ``damage.calculate_damage``：随机数取 0.9 / 1.0 / 1.099 给出最低 / 平均 / 最高

未计入（结果中注明）：条件触发的 Buff、概率低于 100% 的 Buff、敌方被动与关卡场地效果、按数量 / 状态叠加的特殊宝具。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from server.calc.damage import DamageInput, calculate_damage
from server.calc.np import FRONT
from server.gamedata.model import FuncFact, SkillVariant
from server.gamedata.store import FactStore
from server.gamedata.targets import target_spec

RANDOM_MIN, RANDOM_AVG, RANDOM_MAX = 900, 1000, 1099
CARD_TRAITS = {"1": 4001, "2": 4002, "3": 4003, "4": 4004}
NP_CARD_TRAIT = 4007
AOE_NP_TRAIT = 4101  # 全体宝具（「对全体攻击宝具防御力下降」等 Buff 的对方条件）
DAMAGE_FUNCS = {"damageNp", "damageNpPierce", "damageNpIndividual", "damageNpStateIndividualFix"}
UNSUPPORTED_DAMAGE = {
    "damageNpIndividualSum",
    "damageNpRare",
    "damageNpAndOrCheckIndividuality",
    "damageNpHpratioLow",
    "damageNpCounter",
    "damageNpSafe",
}
# 乘区 ← Buff 规则表中的动作（宝具）：(乘区字段, 规则表动作, 我方 / 敌方)
NP_BUCKETS = (
    ("card_up", "commandNpAtk", "self"),
    ("card_resist", "commandNpDef", "enemy"),
    ("atk_up", "atk", "self"),
    ("def_up", "defence", "enemy"),
    ("special_def", "specialdefence", "enemy"),
    ("damage_up", "damage", "self"),
    ("damage_up", "damageIndividuality", "self"),
    ("damage_up", "damageIndividualityActiveonly", "self"),
    ("damage_def", "damageDef", "enemy"),
    ("np_damage_up", "npdamage", "self"),
    ("special_damage_up", "damageSpecial", "self"),
    ("damage_add", "givenDamage", "self"),
    ("damage_receive", "receiveDamage", "enemy"),
)
ACTIONS_PATH = Path(__file__).resolve().parents[2] / "server" / "data" / "raw" / "JP" / "NiceBuffList.ActionList.json"


@lru_cache(maxsize=1)
def buff_actions() -> dict:
    return json.loads(ACTIONS_PATH.read_text(encoding="utf-8")) if ACTIONS_PATH.exists() else {}


# ── 输入 ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Fighter:
    position: int  # 0–2 前排、3–5 后排
    entity_id: int
    level: int | None = None  # None：自然满级（lvMax）
    atk_fou: int = 0
    skill_levels: tuple[int, int, int] = (10, 10, 10)
    skill_ranks: tuple[int | None, int | None, int | None] = (None, None, None)  # 强化阶段（1 = 未强化）；None = 最新
    np_level: int = 1
    np_rank: int | None = None
    append_levels: tuple[int, ...] = (0, 0, 0, 0, 0)
    ce_id: int | None = None
    ce_limit_break: bool = True
    ce_level: int | None = None  # None：礼装满级
    class_board: bool = False  # 职阶星图满树（默认不满树，R6.8）
    grand: bool = False  # 冠位从者：冠位强化盘点满 + 冠位 ATK 加成


@dataclass(frozen=True)
class SkillUse:
    actor: int  # 编队位置
    skill: int  # 1–3
    target: int | None = None  # 可选单体的目标编队位置；None 给主力


@dataclass(frozen=True)
class EnemyTarget:
    name: str
    class_name: str
    attribute: str
    traits: frozenset[int]
    hp: tuple[int, ...] = ()  # 多段血条
    td_rate: int = 1000  # 敌人 NP 获取补正（千分比）
    class_overrides: tuple[tuple[str, int], ...] = ()  # 场地效果改写的被攻击相性：(攻击方职阶, 倍率‰)


@dataclass(frozen=True)
class BuffEntry:
    label: str
    buff_type: str
    value: int  # ‰ 或固定值
    enemy_side: bool  # True：作用于敌方
    ck_self: tuple[int, ...] = ()
    ck_op: tuple[int, ...] = ()
    enemy_scope_all: bool = True  # 敌方减益：全体 / 所选单体


@dataclass
class AttackSetup:
    attacker: Fighter
    atk: int
    atk_note: str
    np_variant: SkillVariant
    damage_fact: FuncFact
    np_card: str
    hits: int
    buffs: list[BuffEntry] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ── 版本、ATK、宝具 ─────────────────────────────────────────


def variant(store: FactStore, entity_id: int, source: str, num: int | None, rank: int | None) -> SkillVariant | None:
    slots = sorted(
        (
            v
            for v in store.variants.values()
            if v.entity_id == entity_id and v.source == source and (num is None or v.num == num)
        ),
        key=lambda v: v.priority,
    )
    if not slots:
        return None
    if rank is None:
        return slots[-1]
    return slots[min(max(rank, 1), len(slots)) - 1]


def ce_variants(store: FactStore, ce_id: int, limit_break: bool) -> list[SkillVariant]:
    """礼装每个技能槽（主效果、活动加成等）各取满破 / 未满破版本；只取一个槽会丢掉主效果。"""
    nums = sorted({v.num for v in store.variants.values() if v.entity_id == ce_id and v.source == "equip"})
    out = [variant(store, ce_id, "equip", n, None if limit_break else 1) for n in nums]
    return [v for v in out if v is not None]


def attacker_atk(store: FactStore, f: Fighter) -> tuple[int, str]:
    d = store.detail(f.entity_id)
    level = f.level or (d.lv_max if d else 0)
    base = d.atk_growth[level - 1] if d and d.atk_growth and 0 < level <= len(d.atk_growth) else (d.atk_max if d else 0)
    parts = [f"从者 {level} 级 ATK {base}"]
    total = base + f.atk_fou
    if f.atk_fou:
        parts.append(f"芙芙 +{f.atk_fou}")
    if f.ce_id:
        cd = store.detail(f.ce_id)
        if cd:
            lv = f.ce_level or cd.lv_max
            ce_atk = cd.atk_growth[lv - 1] if cd.atk_growth and 0 < lv <= len(cd.atk_growth) else cd.atk_max
            total += ce_atk
            parts.append(f"礼装 {lv} 级 +{ce_atk}")
    if f.grand:
        from server.calc.boards import grand_info

        g = grand_info(store, f.entity_id)
        if g is not None and g.adjust_atk:
            total += g.adjust_atk
            parts.append(f"冠位 +{g.adjust_atk}")
    return total, "，".join(parts)


def _facts(
    store: FactStore, entity_id: int, source: str, owner_id: int, quest_traits: frozenset[int] | None = None
) -> list[FuncFact]:
    """某技能的函数（按位置）。只在特定关卡生效的函数（活动加成等）仅当关卡特性匹配时保留；无关卡上下文时不计入。"""
    return sorted(
        (
            f
            for f, _ in store.facts_of_entity(entity_id)
            if f.source == source
            and f.owner_id == owner_id
            and (not f.quest_traits or (quest_traits is not None and bool(set(f.quest_traits) & quest_traits)))
        ),
        key=lambda f: f.position,
    )


def _name(store: FactStore, entity_id: int) -> str:
    e = store.entities.get(entity_id)
    return (e.name_cn or "从者") if e else "从者"


# ── Buff 收集 ───────────────────────────────────────────────


def _buffs_from(
    facts: list[FuncFact],
    level_kw: dict,
    actor: int,
    attacker: int,
    field_pos: list[int],
    attacker_traits: frozenset[int],
    label: str,
    target: int | None,
    notes: set[str],
) -> list[BuffEntry]:
    out: list[BuffEntry] = []
    for f in facts:
        if f.buff is None or f.trigger is not None or not f.func_type.startswith("addState"):
            continue
        rate = f.field_at("Rate", **level_kw)
        if rate is not None and 0 < rate < 1000:
            notes.add(f"{label} 的部分效果为概率生效，未计入")
            continue
        value = f.value_at(**level_kw) or 0
        t = f.target
        if t.side == "enemy":
            out.append(BuffEntry(label, f.buff.type, value, True, f.buff.ck_self, f.buff.ck_op, t.scope != "single"))
            continue
        if t.side != "ally":
            continue
        if t.scope == "self":
            hits = actor == attacker
        elif t.scope == "all":
            hits = attacker in field_pos and (
                (actor == attacker and t.includes_self) or (actor != attacker and t.includes_others)
            )
        elif t.scope == "single" and t.selectable:
            chosen = attacker if target is None else target
            hits = chosen == attacker and (
                (actor == attacker and t.includes_self) or (actor != attacker and t.includes_others)
            )
        else:
            notes.add(f"{label} 含非可选单体或随机目标的效果，未计入")
            continue
        if hits and f.functvals and not _match(f.functvals, attacker_traits):
            hits = False
        if hits:
            out.append(BuffEntry(label, f.buff.type, value, False, f.buff.ck_self, f.buff.ck_op))
    return out


def _match(required: tuple[int, ...], traits: frozenset[int]) -> bool:
    if not required:
        return True
    return any((t > 0 and t in traits) or (t < 0 and -t not in traits) for t in required)


def fighter_traits(store: FactStore, f: Fighter) -> frozenset[int]:
    """从者常驻特性；冠位从者另加冠位特性。"""
    detail = store.detail(f.entity_id)
    traits = frozenset(detail.traits if detail else ())
    if f.grand:
        from server.calc.boards import grand_info

        g = grand_info(store, f.entity_id)
        if g is not None:
            traits |= frozenset(g.traits)
    return traits


def static_setup(
    store: FactStore,
    me: Fighter,
    field_pos: list[int],
    notes: set[str],
    quest_traits: frozenset[int] | None = None,
    field_buffs: tuple = (),
) -> AttackSetup:
    """主力的宝具、ATK 与常驻 Buff（职阶技能、附加技能、礼装、职阶星图 / 冠位强化盘、关卡场地效果）。"""
    attacker = me.position
    np_v = variant(store, me.entity_id, "np", None, me.np_rank)
    if np_v is None:
        raise ValueError("没有宝具资料")
    np_facts = _facts(store, me.entity_id, "np", np_v.id)
    dmg = next((f for f in np_facts if f.func_type in DAMAGE_FUNCS or f.func_type in UNSUPPORTED_DAMAGE), None)
    if dmg is None:
        raise ValueError("这个宝具不造成伤害")
    traits = fighter_traits(store, me)
    atk, atk_note = attacker_atk(store, me)
    setup = AttackSetup(me, atk, atk_note, np_v, dmg, np_v.td_card, sum(np_v.td_distribution) or 100)
    if dmg.func_type in UNSUPPORTED_DAMAGE:
        notes.add("这个宝具的伤害按数量 / 条件变化，暂按基础倍率计算")

    # 1. 主力的职阶技能、附加技能、礼装（常驻效果）
    for v in (x for x in store.variants.values() if x.entity_id == me.entity_id and x.source == "passive"):
        setup.buffs += _buffs_from(
            _facts(store, me.entity_id, "passive", v.id, quest_traits),
            {"level": 1},
            attacker,
            attacker,
            field_pos,
            traits,
            f"{_name(store, me.entity_id)}：职阶技能「{v.name_cn or v.name}」",
            None,
            notes,
        )
    for idx, lv in enumerate(me.append_levels):
        if lv > 0:
            av = next(
                (
                    x
                    for x in store.variants.values()
                    if x.entity_id == me.entity_id and x.source == "append" and x.num == 100 + idx
                ),
                None,
            )
            if av:
                setup.buffs += _buffs_from(
                    _facts(store, me.entity_id, "append", av.id, quest_traits),
                    {"level": lv},
                    attacker,
                    attacker,
                    field_pos,
                    traits,
                    f"附加技能 {idx + 1}（{lv}级）",
                    None,
                    notes,
                )
    if me.ce_id:
        for ce_v in ce_variants(store, me.ce_id, me.ce_limit_break):
            setup.buffs += _buffs_from(
                _facts(store, me.ce_id, "equip", ce_v.id, quest_traits),
                {"level": 1},
                attacker,
                attacker,
                field_pos,
                traits,
                f"礼装「{_name(store, me.ce_id)}」",
                None,
                notes,
            )
    if quest_traits:
        for b in event_bonus_buffs(store, me.entity_id, quest_traits):
            setup.buffs.append(b)
            notes.add("含活动特攻")
    # 4. 职阶星图 / 冠位强化盘、关卡场地效果（R6.8）
    from server.calc.boards import board_buff_entries, field_buff_entries

    for entries, extra in (board_buff_entries(store, me, traits), field_buff_entries(field_buffs, traits)):
        setup.buffs += entries
        notes.update(extra)
    return setup


def event_bonus_applies(b, quest_traits: frozenset[int], now: int | None = None) -> bool:
    """活动加成是否生效：限定关卡特性的看关卡是否带该特性；未限定关卡的只在活动期间生效。"""
    if b.quest_traits:
        return bool(set(b.quest_traits) & quest_traits)
    ts = int(time.time()) if now is None else now
    return b.started_at <= ts <= b.ended_at


DEFAULT_BOND_RANK = 10  # 按羁绊分档的活动加成（如终章「流星之绊」）默认按羁绊 10 级取最高档


def pick_bond_tiers(bonuses, bond_rank: int = DEFAULT_BOND_RANK) -> list:
    """同一活动同一槽位按羁绊等级互斥分档：只保留满足羁绊条件的最高档；不分档的原样保留。"""
    tiered: dict[tuple[int, int], object] = {}
    out = []
    for b in bonuses:
        if not getattr(b, "friendship_rank", 0):
            out.append(b)
            continue
        if b.friendship_rank > bond_rank:
            continue
        key = (b.event_id, b.slot)
        if key not in tiered or b.friendship_rank > tiered[key].friendship_rank:
            tiered[key] = b
    return out + list(tiered.values())


def event_bonus_buffs(store: FactStore, entity_id: int, quest_traits: frozenset[int]) -> list[BuffEntry]:
    """活动特攻（从者活动加成）：关卡特性匹配时作为常驻 Buff 计入（R6.3f，ADR-039）。
    按羁绊分档的加成只取最高一档（默认羁绊 10 级）。"""
    out = []
    applicable = [
        b
        for b in store.event_bonuses(entity_id)
        if b.func_type != "gainNp" and b.buff_type and event_bonus_applies(b, quest_traits)
    ]
    for b in pick_bond_tiers(applicable):
        out.append(
            BuffEntry(
                f"{_name(store, entity_id)}：活动特攻「{b.name}」"
                + (f"（按羁绊 {DEFAULT_BOND_RANK} 级）" if getattr(b, "friendship_rank", 0) else ""),
                b.buff_type,
                b.value,
                False,
                (),
                b.ck_op,
            )
        )
    return out


def prepare_attack(
    store: FactStore,
    team: list[Fighter],
    *,
    attacker: int = 0,
    overcharge: int = 1,
    skills_used: list[SkillUse] | None = None,
    mystic_code_id: int | None = None,
    mystic_code_level: int = 10,
    mystic_skills_used: tuple[int, ...] = (),
    quest_traits: frozenset[int] | None = None,
    field_buffs: tuple = (),
) -> AttackSetup:
    """skills_used 为 None 时：前排全部技能都放，可选单体给主力。"""
    by_pos = {m.position: m for m in team}
    me = by_pos[attacker]
    if attacker not in FRONT:
        raise ValueError("主力需要在前排")
    notes: set[str] = set()
    field_pos = [p for p in FRONT if p in by_pos]
    setup = static_setup(store, me, field_pos, notes, quest_traits, field_buffs)
    np_v, dmg = setup.np_variant, setup.damage_fact
    np_facts = _facts(store, me.entity_id, "np", np_v.id, quest_traits)
    traits = fighter_traits(store, me)
    np_kw = {"np_level": me.np_level, "overcharge": overcharge}

    # 2. 技能
    plan = skills_used
    if plan is None:
        plan = [SkillUse(p, n) for p in field_pos for n in (1, 2, 3)]
    for use in plan:
        m = by_pos.get(use.actor)
        if m is None:
            continue
        sv = variant(store, m.entity_id, "active", use.skill, m.skill_ranks[use.skill - 1])
        if sv is None:
            continue
        lv = m.skill_levels[use.skill - 1]
        setup.buffs += _buffs_from(
            _facts(store, m.entity_id, "active", sv.id, quest_traits),
            {"level": lv},
            use.actor,
            attacker,
            field_pos,
            traits,
            f"{_name(store, m.entity_id)}：技能{use.skill}「{sv.name_cn or sv.name}」",
            use.target,
            notes,
        )

    # 3. 魔术礼装
    mc = store.mystic_code(mystic_code_id) if mystic_code_id else None
    mc_boost = master_skill_boost(setup.buffs)
    for idx in mystic_skills_used:
        if mc is None or not 0 <= idx < len(mc.skills):
            continue
        sk = mc.skills[idx]
        for target_raw, buff_type, values, ck_self, ck_op in sk.buffs:
            if not values or not buff_type:
                continue
            spec = target_spec(target_raw)
            value = values[min(max(mystic_code_level, 1), len(values)) - 1]
            if spec.side == "ally":
                value = value * (1000 + mc_boost) // 1000
            label = f"御主技能{idx + 1}「{sk.name_cn or sk.name}」"
            if spec.side == "enemy":
                setup.buffs.append(BuffEntry(label, buff_type, value, True, ck_self, ck_op, spec.scope != "single"))
            elif spec.side == "ally" and spec.scope in ("all", "single", "self"):
                setup.buffs.append(BuffEntry(label, buff_type, value, False, ck_self, ck_op))

    # 4. 宝具中伤害之前的效果（按 OC / 宝具等级取值）
    for f in np_facts:
        if f is dmg:
            break
        setup.buffs += _buffs_from(
            [f],
            np_kw,
            attacker,
            attacker,
            field_pos,
            traits,
            f"{_name(store, me.entity_id)}：宝具（伤害前）",
            None,
            notes,
        )
    setup.notes = sorted(notes)
    return setup


def master_skill_boost(buffs) -> int:
    """自身「御主技能效果提升」（冠位强化盘）合计，‰。"""
    return sum(b.value for b in buffs if b.buff_type == "masterSkillValueUp" and not b.enemy_side)


# ── 计算 ────────────────────────────────────────────────────


def _cap(action: str) -> int | None:
    rates = buff_actions().get(action, {}).get("maxRate")
    base = buff_actions().get(action, {}).get("baseParam", 1000)
    return rates[0] - base if rates and rates[0] > 0 else None


def damage_input(
    store: FactStore, setup: AttackSetup, enemy: EnemyTarget, *, targeted: bool, random: int, overcharge: int = 1
) -> tuple[DamageInput, list[str], list[str]]:
    """归集到乘区，返回 (伤害输入, 生效的 Buff 说明, 未生效说明)。"""
    me = setup.attacker
    detail = store.detail(me.entity_id)
    my_traits = fighter_traits(store, me) | {CARD_TRAITS.get(setup.np_card, 0), NP_CARD_TRAIT}
    if "attackEnemyAll" in setup.np_variant.td_effect_flags:
        my_traits |= {AOE_NP_TRAIT}
    actions = buff_actions()
    sums: dict[str, int] = {}
    applied, skipped = [], []
    for b in setup.buffs:
        if b.enemy_side and not (b.enemy_scope_all or targeted):
            continue
        holder_traits = enemy.traits if b.enemy_side else my_traits
        other_traits = my_traits if b.enemy_side else enemy.traits
        if b.ck_self and not _match(b.ck_self, holder_traits):
            skipped.append(f"{b.label}（条件不满足）")
            continue
        if b.ck_op and not _match(b.ck_op, other_traits):
            only_aoe = b.enemy_side and AOE_NP_TRAIT in b.ck_op
            skipped.append(f"{b.label}（{'只对全体宝具生效，本宝具是单体' if only_aoe else '对方特性不符'}）")
            continue
        used = False
        for bucket, action, side in NP_BUCKETS:
            if (side == "enemy") != b.enemy_side:
                continue
            spec = actions.get(action, {})
            pierce = action == "defence" and setup.damage_fact.func_type == "damageNpPierce"
            if b.buff_type in spec.get("plusTypes", []) and not pierce:
                sums[action] = sums.get(action, 0) + b.value
                used = True
            elif b.buff_type in spec.get("minusTypes", []):
                sums[action] = sums.get(action, 0) - b.value
                used = True
            if used:
                applied.append(
                    f"{b.label}：{_bucket_label(bucket)} {'−' if b.buff_type in spec.get('minusTypes', []) else '+'}{_fmt(b.value, bucket)}"
                )
                break
    fields: dict[str, int] = {}
    for bucket, action, _side in NP_BUCKETS:
        if action not in sums:
            continue
        value = sums[action]
        cap = _cap(action)
        if cap is not None and value > cap:
            applied.append(f"{_bucket_label(bucket)}合计 {_fmt(value, bucket)} 超过上限，按 {_fmt(cap, bucket)} 计算")
            value = cap
        fields[bucket] = fields.get(bucket, 0) + value
    dmg = setup.damage_fact
    kw = {"np_level": me.np_level, "overcharge": overcharge}
    rate = dmg.value_at(**kw) or 0
    special = 1000
    corr = dmg.field_at("Correction", **kw)
    target_trait = dmg.field_at("Target", **kw)
    if dmg.func_type == "damageNpIndividual" and corr and target_trait and target_trait in enemy.traits:
        special = corr
    elif dmg.func_type == "damageNpStateIndividualFix" and corr:
        skipped.append("宝具对特定状态的特攻：按敌人未处于该状态计算")
    inp = DamageInput(
        attack=setup.atk,
        class_attack_rate=store.class_attack_rate(store.entities[me.entity_id].class_name) or 1000,
        class_advantage=class_advantage(store, store.entities[me.entity_id].class_name, enemy),
        attribute_advantage=store.attribute_relation(detail.attribute if detail else "", enemy.attribute) or 1000,
        is_np=True,
        np_rate=rate,
        np_special_rate=special,
        card_type=int(setup.np_card or 2),
        total_hits=setup.hits,
        random=random,
        **{k: v for k, v in fields.items() if k in DamageInput.__dataclass_fields__},
    )
    return inp, applied, skipped


def class_advantage(store: FactStore, attacker_class: str, enemy: EnemyTarget) -> int:
    """职阶相性（‰）；关卡场地效果改写了敌方被攻击相性时以改写值为准（如终章「異聞編纂」）。"""
    for cls, rate in enemy.class_overrides:
        if cls == attacker_class:
            return rate
    return store.class_relation(attacker_class, enemy.class_name) or 1000


def _bucket_label(bucket: str) -> str:
    return {
        "card_up": "[A] 卡色性能",
        "card_resist": "[A] 敌方卡色耐性",
        "atk_up": "[B] 攻击力",
        "def_up": "[B] 敌方防御",
        "special_def": "[B] 特防",
        "damage_up": "[C] 特攻",
        "damage_def": "[C] 特攻耐性",
        "np_damage_up": "[C] 宝具威力",
        "special_damage_up": "[C] 特殊威力",
        "damage_add": "伤害附加",
        "damage_receive": "被伤害增减",
    }[bucket]


def _fmt(value: int, bucket: str) -> str:
    return f"{value}" if bucket in ("damage_add", "damage_receive") else f"{value / 10:g}%"


@dataclass
class EnemyDamage:
    enemy: EnemyTarget
    low: int
    avg: int
    high: int
    factors: dict
    applied: list[str]
    skipped: list[str]

    @property
    def verdict(self) -> str:
        hp = self.enemy.hp[0] if self.enemy.hp else None
        if hp is None:
            return "未知血量"
        if self.low >= hp:
            return "稳定击破"
        if self.high >= hp:
            return "看随机数（可能击破）"
        return "打不穿"


def np_damage(
    store: FactStore, setup: AttackSetup, enemies: list[EnemyTarget], *, target_index: int = 0, overcharge: int = 1
) -> list[EnemyDamage]:
    """对一波敌人：全体宝具计算每个敌人；单体宝具只计算所选目标。"""
    aoe = "attackEnemyAll" in setup.np_variant.td_effect_flags
    out = []
    for i, e in enumerate(enemies):
        if not aoe and i != target_index:
            continue
        results = {}
        for key, rnd in (("low", RANDOM_MIN), ("avg", RANDOM_AVG), ("high", RANDOM_MAX)):
            inp, applied, skipped = damage_input(
                store, setup, e, targeted=(i == target_index), random=rnd, overcharge=overcharge
            )
            results[key] = calculate_damage(inp)
        out.append(
            EnemyDamage(
                e,
                results["low"].total,
                results["avg"].total,
                results["high"].total,
                results["avg"].factors,
                applied,
                skipped,
            )
        )
    return out


def fighter_from_spec(spec: dict) -> Fighter:
    """测试 / 报告用的中文字段编队描述 → Fighter。"""
    ranks = spec.get("技能强化")
    return Fighter(
        position=spec["位置"],
        entity_id=spec["从者"],
        level=spec.get("等级"),
        atk_fou=spec.get("芙芙", 0),
        skill_ranks=tuple(ranks) if ranks else (None, None, None),
        np_level=spec.get("宝具等级", 1),
        np_rank=spec.get("宝具强化"),
        ce_id=spec.get("礼装"),
        ce_level=spec.get("礼装等级"),
    )
