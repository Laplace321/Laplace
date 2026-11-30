"""游戏原生事实模型。

一条 FuncFact 对应 Atlas 原始数据中「某实体 · 某技能/宝具版本 · 第 N 个函数」，
保留原始整数和全部等级轴，不做单位换算、不选等级、不合并对象——这些交给效果目录和查询层。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from server.gamedata.targets import TargetSpec

SourceKind = Literal["active", "np", "passive", "append", "equip"]
SOURCE_KINDS: tuple[SourceKind, ...] = ("active", "np", "passive", "append", "equip")
EntityKind = Literal["servant", "ce"]
# 各实体类型的默认查询来源
DEFAULT_SOURCES: dict[str, tuple[SourceKind, ...]] = {"servant": ("active", "np", "passive"), "ce": ("equip",)}


@dataclass(frozen=True)
class Entity:
    """从者或概念礼装。subtype：从者为 Atlas type（normal/heroine），礼装为 flag（normal/svtEquipFriendShip 等）。"""

    id: int
    collection_no: int
    name: str
    name_cn: str | None
    class_name: str
    rarity: int
    kind: str = "servant"
    subtype: str = ""


@dataclass(frozen=True)
class TraitAdd:
    """条件附加特性：按灵基、关卡通关或活动期间附加（如千子村正活动期间的 2844），不属于常驻特性。"""

    traits: tuple[int, ...]
    limit_count: int  # -1 表示与灵基无关
    cond_type: str
    cond_id: int
    event_id: int
    started_at: int
    ended_at: int


@dataclass(frozen=True)
class EntityDetail:
    """实体详情（1:1 于 Entity）：基础数值、配卡、属性、常驻特性与条件特性、产星与 Hit 分布。"""

    entity_id: int
    atk_base: int
    atk_max: int
    hp_base: int
    hp_max: int
    lv_max: int
    cost: int
    cards: tuple[str, ...] = ()  # Atlas 卡色编号：1 Arts / 2 Buster / 3 Quick
    attribute: str = ""
    gender: str = ""
    traits: tuple[int, ...] = ()
    trait_adds: tuple[TraitAdd, ...] = ()
    star_gen: int = 0
    star_absorb: int = 0
    instant_death_chance: int = 0
    hits_distribution: tuple[tuple[str, tuple[int, ...]], ...] = ()  # (卡色编号, 各 hit 百分比)
    bond_growth: tuple[int, ...] = ()  # 累计羁绊点数：第 i 项为升到 i+1 级所需累计值（R6.0）
    atk_growth: tuple[int, ...] = ()  # 各等级 ATK：第 i 项为 i+1 级（R6.3，含圣杯等级与礼装等级）


@dataclass(frozen=True, order=True)
class NpFormAvailability:
    """满解锁时，从 initial 灵基可达的宝具源实体与形态（Atlas display limitCount）。"""

    initial_limit_count: int
    source_entity_id: int
    source_limit_count: int


@dataclass(frozen=True)
class SkillVariant:
    """技能 / 宝具的一个版本（强化前后各一条，独立 ID）。

    priority 越大越新；cond_* 描述解锁条件（强化关卡、等级、灵基）。
    礼装的 cond_limit_count=4 表示满破版本，0 表示未满破。
    """

    entity_id: int
    source: SourceKind
    id: int
    num: int
    priority: int
    strength_status: int
    cond_quest_id: int
    cond_quest_phase: int
    cond_lv: int
    cond_limit_count: int
    name: str
    name_cn: str | None = None
    cooldown: tuple[int, ...] = ()  # 技能各等级冷却回合
    td_card: str = ""  # 宝具卡色编号
    td_effect_flags: tuple[str, ...] = ()  # attackEnemyAll / attackEnemyOne / support
    td_distribution: tuple[int, ...] = ()  # 宝具 hit 分布
    td_np_gain: tuple[tuple[str, int], ...] = ()  # (卡色 / defence / np, NP1 时的获取率)
    td_rank: str = ""
    td_type: str = ""
    np_form_availability: tuple[NpFormAvailability, ...] = ()  # 仅规范宝具候选；旧库没有形态证据


@dataclass(frozen=True)
class BuffRef:
    id: int
    type: str
    ck_self: tuple[int, ...] = ()
    ck_op: tuple[int, ...] = ()
    vals: tuple[int, ...] = ()


@dataclass(frozen=True)
class TriggerRef:
    """条件触发：父函数的 Buff（如 commandattackAfterFunction）在满足时机时发动子技能。

    buff_type 为触发时机；skill_id 为子技能；sub_position 为子技能内的函数位置。
    子技能等级由父函数各等级的 Value2 决定，已在 values 中逐级展开。
    """

    buff_type: str
    skill_id: int
    sub_position: int
    depth: int = 1
    window_turns: tuple[tuple[int | None, ...], ...] = ()  # 触发窗口：父 Buff 各等级的持续回合（与父函数 values 同形）


@dataclass(frozen=True)
class FuncFact:
    """一个函数的原生事实。

    values 是二维数值矩阵 values[row][col]：
    - 技能：只有一行，列为技能等级 1..N
    - 宝具：行为 OC 1..5（svals..svals5），列为宝具等级 1..5
    元素为原始 sval 中的 Value，缺失为 None（与「0」区分）。
    """

    entity_id: int
    source: SourceKind
    owner_id: int
    position: int
    func_id: int
    func_type: str
    target: TargetSpec
    team: str
    player_visible: bool
    buff: BuffRef | None
    functvals: tuple[int, ...]
    trait_vals: tuple[int, ...]
    values: tuple[tuple[int | None, ...], ...]
    # 作用对象须满足「某一组全部特性」（Atlas overWriteTvalsList，如「秩序且善」「秩序的女性」）；组与组之间满足其一
    target_groups: tuple[tuple[int, ...], ...] = ()
    trigger: TriggerRef | None = None
    turns: tuple[tuple[int | None, ...], ...] = ()  # 与 values 同形：各等级持续回合（-1 = 不限）
    counts: tuple[tuple[int | None, ...], ...] = ()  # 与 values 同形：各等级生效次数（-1 = 不限）
    svals_raw: tuple[tuple[dict, ...], ...] = field(default=(), compare=False, repr=False)
    # 助战佩戴时的数值（Atlas followerVals，与 svals_raw 同形；多数函数为空，如「迦勒底午茶时光」助战 +15%）
    follower_svals: tuple[tuple[dict, ...], ...] = field(default=(), compare=False, repr=False)
    # 只在带这些关卡特性的关卡生效（Atlas funcquestTvals，如活动关卡特性）；空 = 不限关卡（R6.3f）
    quest_traits: tuple[int, ...] = ()

    def value_at(self, *, level: int = 10, np_level: int = 1, overcharge: int = 1) -> int | None:
        """按等级取原始值。技能用 level；宝具用 np_level × overcharge。越界返回 None。"""
        return self._at(self.values, level, np_level, overcharge)

    def turn_at(self, *, level: int = 10, np_level: int = 1, overcharge: int = 1) -> int | None:
        return self._at(self.turns, level, np_level, overcharge)

    def count_at(self, *, level: int = 10, np_level: int = 1, overcharge: int = 1) -> int | None:
        return self._at(self.counts, level, np_level, overcharge)

    def field_at(self, name: str = "Value", *, level: int = 10, np_level: int = 1, overcharge: int = 1) -> int | None:
        """按等级取原始数值中的任意字段（Value、Correction、Value2 …）。"""
        if name == "Value":
            return self.value_at(level=level, np_level=np_level, overcharge=overcharge)
        matrix = tuple(tuple(sv.get(name) if isinstance(sv, dict) else None for sv in row) for row in self.svals_raw)
        return self._at(matrix, level, np_level, overcharge)

    def trigger_window_at(self, *, level: int = 10, np_level: int = 1, overcharge: int = 1) -> int | None:
        """条件触发效果的生效窗口（父 Buff 持续回合）；非触发效果返回 None。"""
        return self._at(self.trigger.window_turns, level, np_level, overcharge) if self.trigger else None

    def _at(self, matrix, level: int, np_level: int, overcharge: int) -> int | None:
        if not matrix:
            return None
        if self.source == "np":
            row_idx, col_idx = overcharge - 1, np_level - 1
        else:
            row_idx, col = 0, matrix[0]
            # 被动/附加技能通常只有 1 级，取最后一级（满级）
            col_idx = min(level, len(col)) - 1
        if not (0 <= row_idx < len(matrix)):
            return None
        row = matrix[row_idx]
        if not (0 <= col_idx < len(row)):
            return None
        return row[col_idx]


# ── 关卡与敌人（R2） ─────────────────────────────────────────


@dataclass(frozen=True)
class EventBonus:
    """从者的活动加成（Atlas extraPassive 中 eventId ≠ 0 的伤害 / 充能类效果，R6.3f）。

    只在关卡特性含 quest_traits 之一的关卡生效（活动关卡）；value 为原始值（伤害类千分比，充能 1/100 %）。
    """

    entity_id: int
    skill_id: int
    name: str
    event_id: int
    func_type: str  # addStateShort / addState / gainNp
    buff_type: str  # upDamage / upNpdamage / upAtk …；充能为空
    value: int
    quest_traits: tuple[int, ...]
    ck_op: tuple[int, ...] = ()
    started_at: int = 0
    ended_at: int = 0
    # 同一槽位（extraPassive num）按羁绊等级互斥分档（如终章「流星之绊」E–EX = 羁绊 5–10），只取满足条件的最高档
    slot: int = 0
    friendship_rank: int = 0


@dataclass(frozen=True)
class Quest:
    """关卡元数据（来自 nice_war，全量导入）。"""

    id: int
    name: str
    original_name: str
    type: str
    war_id: int
    war_name: str
    spot_name: str
    recommend_lv: str
    phases: tuple[int, ...]
    phases_with_enemies: tuple[int, ...]
    opened_at: int
    closed_at: int
    consume: int = 0  # 体力（AP）或其他消耗数量
    consume_type: str = ""
    after_clear: str = ""  # repeatLast / repeatFirst 可反复挑战；close 通关后关闭（一次性）
    flags: tuple[str, ...] = ()  # Atlas 关卡标记（raid、superBoss、noBattle 等），关卡类别判定用


@dataclass(frozen=True)
class QuestRestriction:
    """编队限制，如「仅限某职阶」（individuality + targetVals 为特性 ID）、冠位从者固定出击。"""

    quest_id: int
    phase: int
    restriction_id: int
    type: str
    range_type: str
    target_vals: tuple[int, ...]
    target_vals2: tuple[int, ...]
    name: str
    notice: str


@dataclass(frozen=True)
class QuestPhase:
    """已拉取敌人明细的关卡阶段。"""

    quest_id: int
    phase: int
    field_traits: tuple[int, ...]
    stage_count: int
    bond: int = 0  # 通关基础羁绊（每名参战从者，R6.0）
    exp: int = 0  # 通关御主经验


@dataclass(frozen=True)
class Enemy:
    """关卡中的一个敌方单位。

    deck=enemy 为登场单位；deck=shift 为多段血条的后续形态，由登场单位的 shift_npc_ids 依次引用。
    skills / noble_phantasm / passives 保留原始 ID 与等级，供计算器（R6）解析。
    """

    quest_id: int
    phase: int
    wave: int
    unique_id: int
    deck: str
    deck_id: int
    npc_id: int
    svt_id: int
    name: str
    class_name: str
    attribute: str
    lv: int
    hp: int
    atk: int
    death_rate: int
    charge_turn: int
    role_type: str
    traits: tuple[int, ...]
    shift_npc_ids: tuple[int, ...]
    skills: tuple[tuple[int, int], ...]  # (skill_id, lv)
    noble_phantasm: tuple[int, int] | None  # (np_id, lv)
    passive_ids: tuple[int, ...]
    td_rate: int = 1000  # 敌人 NP 获取补正（Atlas serverMod.tdRate，千分比），NP 回收用
