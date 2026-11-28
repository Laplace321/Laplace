"""FuncTargetType 原生语义。

旧数据层把目标压成 self/ptOne/party/partyOther 四类，并把未知 pt* 兜底成全队，
导致「全体队友（不含自身）」在卡片上变成群充。这里逐个枚举声明语义，未知枚举保持 unknown，
由效果目录统计上报，不再猜测。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Side = Literal["ally", "enemy", "field", "none", "unknown"]
Scope = Literal["self", "single", "all", "random", "none", "unknown"]


@dataclass(frozen=True)
class TargetSpec:
    """一个函数作用对象的语义。

    Attributes:
        raw: Atlas 原始 funcTargetType
        side: 作用阵营
        scope: 作用范围
        includes_self: 持有者本人能否受益（None 表示未知）
        includes_others: 其他队友能否受益（仅 ally 有意义）
        selectable: 玩家是否手动指定目标
    """

    raw: str
    side: Side
    scope: Scope
    includes_self: bool | None
    includes_others: bool | None
    selectable: bool

    @property
    def known(self) -> bool:
        return self.side != "unknown"


def _t(raw: str, side: Side, scope: Scope, me: bool | None, others: bool | None, pick: bool) -> TargetSpec:
    return TargetSpec(raw, side, scope, me, others, pick)


# 依据 Chaldea FuncTargetType 枚举与游戏内表现逐项声明。
_KNOWN_TARGETS: dict[str, TargetSpec] = {
    t.raw: t
    for t in (
        _t("self", "ally", "self", True, False, False),
        _t("commandTypeSelfTreasureDevice", "ally", "self", True, False, False),
        _t("ptOne", "ally", "single", True, True, True),
        # Chaldea：除选择的己方单体以外的己方全体（选别人时自身也受益）
        _t("ptOneOther", "ally", "all", True, True, True),
        _t("ptAnother", "ally", "single", False, True, False),
        _t("ptSelfAnotherFirst", "ally", "single", False, True, False),
        _t("ptSelfAnotherRandom", "ally", "random", False, True, False),
        _t("ptSelfAnotherLast", "ally", "single", False, True, False),
        _t("ptSelfBefore", "ally", "single", False, True, False),
        _t("ptSelfAfter", "ally", "single", False, True, False),
        _t("ptOneHpLowestValue", "ally", "single", True, True, False),
        _t("ptOneHpLowestRate", "ally", "single", True, True, False),
        _t("ptRandom", "ally", "random", True, True, False),
        _t("ptAll", "ally", "all", True, True, False),
        _t("ptFull", "ally", "all", True, True, False),
        _t("ptOther", "ally", "all", False, True, False),
        _t("ptOtherFull", "ally", "all", False, True, False),
        _t("ptOneAnotherRandom", "ally", "random", False, True, False),
        _t("enemy", "enemy", "single", False, False, True),
        _t("enemyAnother", "enemy", "single", False, False, False),
        _t("enemyRandom", "enemy", "random", False, False, False),
        _t("enemyAll", "enemy", "all", False, False, False),
        _t("enemyFull", "enemy", "all", False, False, False),
        _t("enemyOther", "enemy", "all", False, False, False),
        _t("enemyOtherFull", "enemy", "all", False, False, False),
        _t("enemyOneAnotherRandom", "enemy", "random", False, False, False),
        _t("enemyOneNoTargetNoAction", "enemy", "single", False, False, False),
        _t("fieldOther", "field", "all", None, None, False),
        _t("fieldAll", "field", "all", None, None, False),
        _t("noTarget", "none", "none", False, False, False),
    )
}


def target_spec(raw: str) -> TargetSpec:
    """返回 funcTargetType 的语义；未声明的枚举返回 unknown（不猜测阵营）。"""
    known = _KNOWN_TARGETS.get(raw)
    if known is not None:
        return known
    return TargetSpec(raw, "unknown", "unknown", None, None, False)


def is_player_visible(func_type: str, team: str, target_raw: str) -> bool:
    """玩家持有时该函数是否生效，与 Chaldea describeFunctions 玩家视角一致。

    funcTargetTeam=enemy 且目标为己方阵营时，只在敌方持有时生效（反之亦然）。
    """
    if func_type == "none":
        return False
    if team in ("playerAndEnemy", "all"):
        return True
    is_ally = target_raw.startswith("pt") or target_raw in ("self", "commandTypeSelfTreasureDevice")
    is_enemy = target_raw.startswith("enemy") and target_raw != "enemyOneNoTargetNoAction"
    enemy_only = (team == "enemy" and is_ally) or (team == "player" and is_enemy)
    return not enemy_only
