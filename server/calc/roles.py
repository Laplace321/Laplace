"""从者在配队中的角色（L5，R6.5，ADR-040）：打手画像与按卡色的辅助评分。

数据驱动，不手写名单：
- 打手：最新宝具造成伤害；记录卡色与全体 / 单体
- 辅助：主动技能中给队友（他人或全队、可选单体）的效果，按卡色累计评分：
  充能 ×1.5 + 卡色性能 + 攻击力 + 宝具威力 + 伤害提升 + NP 获取提升 ×0.5 + 减冷却（每回合 ×10）；只给自己的效果不计
同一从者可以既是打手又是辅助（两者都试）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

from server.calc.attack import DAMAGE_FUNCS, UNSUPPORTED_DAMAGE, Fighter, _facts, buff_actions, variant
from server.calc.battle import compile_skill
from server.gamedata.store import FactStore

CARDS = ("1", "2", "3")  # Arts / Buster / Quick
CARD_TRAIT = {4001: "1", 4002: "2", 4003: "3"}
SUPPORT_MIN_SCORE = 40.0


@dataclass
class Profile:
    entity_id: int
    np_card: str | None = None
    aoe: bool = False
    deals_damage: bool = False
    support: dict[str, float] = field(default_factory=dict)  # 卡色 → 辅助评分

    @property
    def is_attacker(self) -> bool:
        return self.deals_damage

    def support_score(self, card: str) -> float:
        return self.support.get(card, 0.0)


# 宝具输出相关的 Buff 规则项与权重（每 1% 计 1 分；NP 获取提升折半）
SUPPORT_ACTIONS = {"commandNpAtk": 1.0, "atk": 1.0, "npdamage": 1.0, "damage": 1.0, "dropNp": 0.5}


def _support_weight(buff_type: str, ck_op: tuple[int, ...]) -> float:
    for action, weight in SUPPORT_ACTIONS.items():
        if buff_type in buff_actions().get(action, {}).get("plusTypes", []):
            if action == "damage" and ck_op:
                return 0.0  # 特攻类只对特定敌人有效，不计入通用辅助评分
            return weight
    return 0.0


def profile(store: FactStore, entity_id: int) -> Profile:
    p = Profile(entity_id)
    np_v = variant(store, entity_id, "np", None, None)
    if np_v is not None:
        p.np_card = np_v.td_card
        p.aoe = "attackEnemyAll" in np_v.td_effect_flags
        p.deals_damage = any(
            f.func_type in DAMAGE_FUNCS or f.func_type in UNSUPPORTED_DAMAGE
            for f in _facts(store, entity_id, "np", np_v.id)
        )
    fighter = Fighter(0, entity_id)
    score = {c: 0.0 for c in CARDS}
    for num in (1, 2, 3):
        sk = compile_skill(store, fighter, num, set())
        if sk is None:
            continue
        for e in sk.effects:
            s = e.spec
            if s.side != "ally" or s.scope == "self" or (s.scope == "all" and s.includes_others is False):
                continue
            if e.kind == "np":
                gain = e.value / 100 * 1.5
                for c in CARDS:
                    score[c] += gain
            elif e.kind == "cd":
                for c in CARDS:
                    score[c] += e.value * 10
            elif e.kind == "buff":
                weight = _support_weight(e.buff_type, e.ck_op)
                if not weight:
                    continue
                cards = [CARD_TRAIT[t] for t in e.ck_self if t in CARD_TRAIT] or list(CARDS)
                for c in cards:
                    score[c] += e.value / 10 * weight
    p.support = {c: round(v, 1) for c, v in score.items() if v > 0}
    return p


@lru_cache(maxsize=4)
def _profiles(store_key: str, store: FactStore) -> dict[int, Profile]:
    return {e.id: profile(store, e.id) for e in store.entities.values() if e.kind == "servant"}


def profiles(store: FactStore) -> dict[int, Profile]:
    """全部从者画像（按事实库缓存；首次约数秒）。"""
    return _profiles(str(store.path), store)


def support_pool(store: FactStore, card: str, *, top: int = 10, exclude: set[int] | None = None) -> list[int]:
    """某卡色评分最高的辅助。"""
    ranked = sorted(
        (p for p in profiles(store).values() if p.support_score(card) >= SUPPORT_MIN_SCORE),
        key=lambda p: -p.support_score(card),
    )
    return [p.entity_id for p in ranked if not exclude or p.entity_id not in exclude][:top]
