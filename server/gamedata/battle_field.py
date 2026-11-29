"""战斗外增益来源（R6.8）：职阶星图、冠位强化盘、冠位从者加成、关卡场地效果（如戴冠战试炼）。

数据来源（L1）：
- 职阶星图 / 冠位强化盘：Atlas ``nice_class_board.json``（id < 10000 为职阶星图，>= 10000 为冠位强化盘）。
  每个格子解锁一个技能；同一技能被多个格子提升时等级累加（``upSkillLv``），这里只保存「点满」时的数值。
  冠位强化盘的数值另随养成进度追加（职阶星图点亮格数、职阶总羁绊），「点满」按进度满额计。
- 冠位从者加成：Atlas ``nice_grand_graph.json``（冠位职阶的 ATK / HP 加成与附加特性）。
- 场地效果：关卡阶段 ``stages[].fieldAis`` → ``/nice/{区服}/ai/field/{id}``，开场对场上施放的技能
  （戴冠战「狂戦士の試練」= 对狂阶全体特殊威力提升）。带 ``raid`` 的场地 AI 随活动讨伐进度生效（如第一部
  终局特异点魔神柱战），记为有条件；「改写职阶相性」（如第二部终章「異聞編纂」）单独保存相性表。
- 活动进度效果：第二部终章决断战按「已击破柱数」对敌方施加的「空想別離」（技能编号在
  ``server/config/progress_effects.json``，数值取自技能本身）。

本模块只做解析（L2 事实），是否生效与口径（默认不满树、冠位强化盘点满）由 L5 计算层决定。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

GRAND_BOARD_MIN_ID = 10000
# 场地 AI 中视为「开场即生效」的条件：无条件、任意时刻 / 开场
_UNCONDITIONAL_ACT = {"anytime", "turnStart", "turnStartBeforeSpeech", "turnStartAfterSpeech", "turnPlayerStart"}


@dataclass(frozen=True)
class BoardBuff:
    """职阶星图 / 冠位强化盘点满后，某个技能给从者自身的 Buff。"""

    board_id: int
    grand: bool
    classes: tuple[str, ...]
    skill_id: int
    name: str
    buff_type: str
    target: str
    value: int
    ck_self: tuple[int, ...]
    ck_op: tuple[int, ...]
    functvals: tuple[int, ...]
    # 按实际点亮格子与养成进度计算（分享队伍自带星图设定时用）：(格子编号, 提升等级)、各等级基础数值、进度追加参数
    squares: tuple[tuple[int, int], ...] = ()
    level_values: tuple[int, ...] = ()
    cond_type: int = 0
    cond_max_count: int = 0
    cond_max_value: int = 0

    def value_for(self, enhanced: set[int] | None = None, stats: dict[int, int] | None = None) -> int | None:
        """按点亮的格子与养成进度（类型 → 数值，如 1 = 职阶星图点亮格数、2 = 职阶总羁绊）计算数值；
        enhanced 为 None 时按点满。没有点亮相关格子时返回 None。公式与 Chaldea 一致：
        基础 + floor(min(进度, 上限) / 上限 × 最大追加)。"""
        if enhanced is None or not self.squares or not self.level_values:
            return self.value
        level = sum(up for sid, up in self.squares if sid in enhanced)
        if level <= 0:
            return None
        value = self.level_values[min(level, len(self.level_values)) - 1]
        if self.cond_type and self.cond_max_count:
            stat = (stats or {}).get(self.cond_type, 0)
            value += min(stat, self.cond_max_count) * self.cond_max_value // self.cond_max_count
        return value


@dataclass(frozen=True)
class GrandGraph:
    base_class: str
    grand_class: str
    adjust_atk: int
    adjust_hp: int
    traits: tuple[int, ...]


@dataclass(frozen=True)
class FieldBuff:
    """关卡场地效果：开场对场上施放的 Buff。conditional=True 表示有触发条件（回合 / 状态），默认不计入。"""

    quest_id: int
    phase: int
    ai_id: int
    name: str
    buff_type: str
    target: str
    team: str
    value: int
    functvals: tuple[int, ...]
    ck_self: tuple[int, ...]
    ck_op: tuple[int, ...]
    conditional: bool
    # 改写职阶相性（overwriteClassRelation，施加在敌方）：(攻击方职阶, 防御方职阶, 倍率‰)，只取「被攻击时」一侧
    relation: tuple[tuple[str, str, int], ...] = ()


@dataclass(frozen=True)
class ProgressBuff:
    """活动进度效果：已击破 count 个据点后，开场施加在敌方的 Buff（如终章决断战「空想別離」）。"""

    group: str
    count: int
    name: str
    buff_type: str
    value: int
    ck_op: tuple[int, ...]


def _traits(items) -> tuple[int, ...]:
    from server.gamedata.ingest import trait_ids

    return trait_ids(items or ())


def _value_at(svals: list | None, level: int, *, progress_full: bool = False) -> int | None:
    """取某等级的数值。progress_full：按养成进度满额计（冠位强化盘的 CondParamRange / CondParamAdd：
    数值 = 基础 + floor(min(进度, 上限) / 上限 × 最大追加)，进度为职阶星图点亮格数或职阶总羁绊；满额即加满最大追加）。"""
    if not svals:
        return None
    sv = svals[min(max(level, 1), len(svals)) - 1]
    v = sv.get("Value")
    if v is None:
        return None
    value = int(v)
    if progress_full:
        if sv.get("CondParamRangeType") and sv.get("CondParamRangeMaxCount"):
            value += int(sv.get("CondParamRangeMaxValue") or 0)
        if sv.get("CondParamAddType") and sv.get("CondParamAddMaxValue") is not None:
            value += int(sv.get("CondParamAddMaxValue") or 0)
    return value


def _skill_buffs(skill: dict, level: int, *, progress_full: bool = False) -> Iterable[tuple[dict, dict, int]]:
    """技能中的「施加状态」函数：(函数, Buff, 数值)。"""
    for f in skill.get("functions") or []:
        if not str(f.get("funcType", "")).startswith("addState"):
            continue
        for b in f.get("buffs") or []:
            value = _value_at(f.get("svals"), level, progress_full=progress_full)
            if value is not None:
                yield f, b, value


def parse_class_boards(boards: Iterable[dict]) -> list[BoardBuff]:
    out: list[BoardBuff] = []
    for board in boards:
        bid = int(board["id"])
        classes = tuple(c.get("className", "") for c in board.get("classes") or [] if c.get("className"))
        levels: dict[int, int] = {}
        skills: dict[int, dict] = {}
        squares: dict[int, list[tuple[int, int]]] = {}
        for sq in board.get("squares") or []:
            sk = sq.get("targetSkill")
            if not sk:
                continue  # 令咒格等
            sid = int(sk["id"])
            skills[sid] = sk
            up = max(int(sq.get("upSkillLv") or 0), 1)
            levels[sid] = levels.get(sid, 0) + up
            squares.setdefault(sid, []).append((int(sq.get("id") or 0), up))
        for sid, sk in skills.items():
            for f in sk.get("functions") or []:  # 开场充能（冠位强化盘「每回合 NP」附带的开场部分、「高速咏唱」）
                if f.get("funcType") == "gainNp":
                    value = _value_at(f.get("svals"), levels[sid], progress_full=True)
                    if value:
                        out.append(
                            BoardBuff(
                                bid, bid >= GRAND_BOARD_MIN_ID, classes, sid, sk.get("name") or "", "gainNp",
                                f.get("funcTargetType") or "", value, (), (), _traits(f.get("functvals")),
                                **_progress(f, squares[sid]),
                            )
                        )  # fmt: skip
            for f, b, value in _skill_buffs(sk, levels[sid], progress_full=True):
                out.append(
                    BoardBuff(
                        bid,
                        bid >= GRAND_BOARD_MIN_ID,
                        classes,
                        sid,
                        sk.get("name") or "",
                        b.get("type") or "",
                        f.get("funcTargetType") or "",
                        value,
                        _traits(b.get("ckSelfIndv")),
                        _traits(b.get("ckOpIndv")),
                        _traits(f.get("functvals")),
                        **_progress(f, squares[sid]),
                    )
                )
    return out


def _progress(func: dict, squares: list[tuple[int, int]]) -> dict:
    svals = func.get("svals") or [{}]
    first = svals[0]
    return {
        "squares": tuple(squares),
        "level_values": tuple(int(sv.get("Value") or 0) for sv in svals),
        "cond_type": int(first.get("CondParamRangeType") or 0),
        "cond_max_count": int(first.get("CondParamRangeMaxCount") or 0),
        "cond_max_value": int(first.get("CondParamRangeMaxValue") or 0),
    }


def parse_grand_graphs(graphs: Iterable[dict]) -> list[GrandGraph]:
    out = []
    for g in graphs:
        for d in g.get("details") or []:
            out.append(
                GrandGraph(
                    d.get("baseClass") or "",
                    d.get("grandClass") or "",
                    int(d.get("adjustAtk") or 0),
                    int(d.get("adjustHp") or 0),
                    _traits(d.get("adjustIndividuality")),
                )
            )
    return out


def parse_progress_skill(group: str, count: int, skill: dict | None) -> list[ProgressBuff]:
    """活动进度技能 → 施加在敌方的 Buff（强制施加，按 1 级数值）。"""
    out = []
    for f in (skill or {}).get("functions") or []:
        if not str(f.get("funcType", "")).startswith("addState") or f.get("funcTargetType") not in (
            "enemy",
            "enemyAll",
        ):
            continue
        value = _value_at(f.get("svals"), 1)
        for b in f.get("buffs") or []:
            if value is not None and b.get("type"):
                out.append(
                    ProgressBuff(group, count, b.get("name") or skill.get("name") or "", b["type"], value,
                                 _traits(b.get("ckOpIndv")))
                )  # fmt: skip
    return out


GRAND_BOND_SKILL_KEY = "GRAND_FRIENDSHIP_EQUIP_SKILL_ID"  # NiceConstant：冠位从者羁绊礼装可替换成的技能
GRAND_BOND_NP_KEY = "GRAND_FRIENDSHIP_EQUIP_NP"  # 派生常量：该技能的开场自身充能（1/100 %）


def grand_bond_start_np(skill: dict | None) -> int | None:
    """冠位从者羁绊礼装替换技能（「冠位接续」）的开场自身充能；没有无条件自身充能时返回 None。"""
    total = 0
    for func in (skill or {}).get("functions") or []:
        if func.get("funcType") != "gainNp" or func.get("funcTargetType") != "self":
            continue
        svals = func.get("svals") or []
        if svals and isinstance(svals[0], dict):
            total += int(svals[0].get("Value") or 0)
    return total or None


def field_ai_refs(phases: Mapping[tuple[int, int], dict]) -> dict[tuple[int, int], list[tuple[int, bool]]]:
    """关卡阶段 → [(场地 AI 编号, 是否随活动讨伐进度生效)]（按波次顺序去重）。"""
    out: dict[tuple[int, int], list[tuple[int, bool]]] = {}
    for key, data in phases.items():
        refs: list[tuple[int, bool]] = []
        for st in (data or {}).get("stages") or []:
            for a in st.get("fieldAis") or []:
                if a.get("id") and int(a["id"]) not in [i for i, _ in refs]:
                    refs.append((int(a["id"]), a.get("raid") is not None))
        if refs:
            out[key] = refs
    return out


def field_ai_ids(phases: Mapping[tuple[int, int], dict]) -> dict[tuple[int, int], list[int]]:
    """关卡阶段 → 场地 AI 编号（按波次顺序去重）。"""
    return {k: [i for i, _ in v] for k, v in field_ai_refs(phases).items()}


def _class_relation(buff: dict) -> tuple[tuple[str, str, int], ...]:
    """overwriteClassRelation 的「被攻击时」相性：script.relationId.defSide[攻击方][防御方].damageRate。"""
    rel = ((buff.get("script") or {}).get("relationId") or {}).get("defSide") or {}
    out = []
    for atk, row in rel.items():
        for dfn, cell in (row or {}).items():
            if isinstance(cell, dict) and cell.get("damageRate") is not None:
                out.append((str(atk), str(dfn), int(cell["damageRate"])))
    return tuple(sorted(out))


def compact_field_ai(ai_id: int, data: dict) -> dict:
    """缓存前压缩场地 AI：只保留行动条件与施放技能的函数。"""
    acts = []
    for ai in data.get("mainAis") or []:
        act = ai.get("aiAct") or {}
        sk = act.get("skill")
        if not sk:
            continue
        acts.append(
            {
                "actNum": ai.get("actNum"),
                "cond": ai.get("cond"),
                "skillLv": act.get("skillLv") or 1,
                "skill": {
                    "id": sk.get("id"),
                    "name": sk.get("name"),
                    "functions": [
                        {
                            k: f.get(k)
                            for k in ("funcType", "funcTargetType", "funcTargetTeam", "functvals", "buffs", "svals")
                        }
                        for f in sk.get("functions") or []
                    ],
                },
            }
        )
    return {"id": ai_id, "acts": acts}


def parse_field_buffs(phase_ais: Mapping[tuple[int, int], list], field_ais: Mapping[int, dict]) -> list[FieldBuff]:
    """phase_ais 的元素为场地 AI 编号，或 (编号, 是否随讨伐进度生效)。"""
    out: list[FieldBuff] = []
    for (qid, ph), ids in phase_ais.items():
        for ref in ids:
            ai_id, raid = ref if isinstance(ref, tuple) else (ref, False)
            data = field_ais.get(ai_id)
            if not data:
                continue
            for act in data.get("acts") or []:
                conditional = (
                    raid or (act.get("cond") or "none") != "none" or act.get("actNum") not in _UNCONDITIONAL_ACT
                )
                sk = act["skill"]
                for f in sk.get("functions") or []:
                    for b in f.get("buffs") or []:
                        if b.get("type") == "overwriteClassRelation" and _class_relation(b):
                            out.append(
                                FieldBuff(
                                    qid, ph, ai_id, sk.get("name") or "", "overwriteClassRelation",
                                    f.get("funcTargetType") or "", f.get("funcTargetTeam") or "", 0,
                                    _traits(f.get("functvals")), (), (), conditional, _class_relation(b),
                                )
                            )  # fmt: skip
                for f, b, value in _skill_buffs(sk, int(act.get("skillLv") or 1)):
                    out.append(
                        FieldBuff(
                            qid,
                            ph,
                            ai_id,
                            sk.get("name") or "",
                            b.get("type") or "",
                            f.get("funcTargetType") or "",
                            f.get("funcTargetTeam") or "",
                            value,
                            _traits(f.get("functvals")),
                            _traits(b.get("ckSelfIndv")),
                            _traits(b.get("ckOpIndv")),
                            conditional,
                        )
                    )
    return out
