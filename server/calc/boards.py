"""战斗外增益的计算口径（R6.8，ADR-042 第 5 条，Laplace 2026-11-29）。

- 职阶星图：默认**不满树**（不计入）；玩家说「满树」时按点满计算，并在结果中写明。
- 冠位强化盘：冠位从者默认**点满**；冠位从者另加冠位 ATK 加成与冠位特性。
- 关卡场地效果（如戴冠战「狂戦士の試練」）：开场无条件施放的我方 Buff 计入；有触发条件的列出但不计入。
- 冠位从者：要求冠位从者出击的关卡（冠位戴冠战），编队中第一个符合职阶的从者视为冠位从者。
"""

from __future__ import annotations

from dataclasses import replace

from server.gamedata.store import FactStore
from server.gamedata.targets import target_spec

PLAYER_TEAMS = {"player", "playerAndEnemy", ""}


def _match(required: tuple[int, ...], traits: frozenset[int]) -> bool:
    return any((t > 0 and t in traits) or (t < 0 and -t not in traits) for t in required)


def grand_info(store: FactStore, entity_id: int):
    """该从者职阶的冠位加成（GrandGraph）；不存在时返回 None。"""
    e = store.entities.get(entity_id)
    return store.grand_graph(e.class_name) if e else None


def _numeric(buff_type: str) -> bool:
    """数值类 Buff；「…Function」类的数值是触发函数编号（连锁追加效果、毅力等），不是加成数值，不计入。
    「gainNp」为开场充能（见 board_start_np），不是 Buff。"""
    return bool(buff_type) and not buff_type.endswith("Function") and buff_type != "gainNp"


def board_buff_entries(store: FactStore, f, traits: frozenset[int]) -> tuple[list, list[str]]:
    """职阶星图（满树时）与冠位强化盘（冠位从者）给自身的 Buff。返回 (BuffEntry 列表, 说明)。"""
    from server.calc.attack import BuffEntry

    e = store.entities.get(f.entity_id)
    if e is None:
        return [], []
    out: list = []
    notes: list[str] = []
    if f.class_board:
        for b in store.board_buffs(e.class_name, grand=False):
            if not _numeric(b.buff_type):
                continue
            if target_spec(b.target).scope == "self" and (not b.functvals or _match(b.functvals, traits)):
                out.append(BuffEntry(f"职阶星图（满树）「{b.name}」", b.buff_type, b.value, False, b.ck_self, b.ck_op))
        notes.append("职阶星图按满树计算")
    else:
        notes.append("职阶星图按未点（不满树）计算")
    if f.grand:
        g = grand_info(store, f.entity_id)
        if g is not None:
            for b in store.board_buffs(g.grand_class, grand=True):
                if not _numeric(b.buff_type):
                    continue
                if target_spec(b.target).scope == "self" and (not b.functvals or _match(b.functvals, traits)):
                    out.append(BuffEntry(f"冠位强化盘「{b.name}」", b.buff_type, b.value, False, b.ck_self, b.ck_op))
            notes.append(
                f"冠位强化盘按点满计算（含职阶星图全部点亮、职阶总羁绊满额的追加数值；冠位从者 ATK +{g.adjust_atk}；"
                "连锁追加效果、毅力等未计入）"
            )
    return out, notes


def board_start_np(store: FactStore, f) -> tuple[int, list[str]]:
    """职阶星图 / 冠位强化盘的开场充能（0.01% 单位）。返回 (数值, 说明)。"""
    e = store.entities.get(f.entity_id)
    if e is None:
        return 0, []
    boards = []
    if f.class_board:
        boards.append((e.class_name, False, "职阶星图"))
    if f.grand:
        g = grand_info(store, f.entity_id)
        if g is not None:
            boards.append((g.grand_class, True, "冠位强化盘"))
    total, notes = 0, []
    for cls, grand, label in boards:
        for b in store.board_buffs(cls, grand=grand):
            if b.buff_type == "gainNp" and target_spec(b.target).scope == "self":
                total += b.value
                notes.append(f"{label}「{b.name}」开场充能 {b.value / 100:g}%")
    return total, notes


def field_buff_entries(field_buffs, traits: frozenset[int]) -> tuple[list, list[str]]:
    """关卡场地效果中作用于该从者的 Buff。返回 (BuffEntry 列表, 说明)。"""
    from server.calc.attack import BuffEntry

    out: list = []
    notes: list[str] = []
    for fb in field_buffs:
        spec = target_spec(fb.target)
        if fb.team not in PLAYER_TEAMS or spec.side == "enemy":
            continue
        if fb.functvals and not _match(fb.functvals, traits):
            continue
        if fb.conditional:
            notes.append(f"关卡场地效果「{fb.name}」有触发条件，未计入")
            continue
        out.append(BuffEntry(f"关卡场地效果「{fb.name}」", fb.buff_type, fb.value, False, fb.ck_self, fb.ck_op))
    return out, notes


def quest_battle_context(
    store: FactStore, quest_id: int, phase: int, enemy_store: FactStore | None = None
) -> tuple[tuple, int | None]:
    """关卡阶段的场地效果与「必须冠位从者出击」的职阶特性；本服缺数据时用另一服同 ID 关卡。"""
    field: tuple = ()
    grand_trait: int | None = None
    for st in (store, enemy_store):
        if st is None:
            continue
        if not field:
            field = tuple(st.field_buffs(quest_id, phase))
        if grand_trait is None:
            try:
                rs = st.restrictions(quest_id, phase)
            except Exception:  # 旧库
                rs = []
            r = next((x for x in rs if x.type == "myGrandSvt" and x.target_vals), None)
            if r is not None:
                grand_trait = r.target_vals[0]
    return field, grand_trait


def _label(store: FactStore, entity_id: int, naming=None) -> str:
    e = store.entities[entity_id]
    if naming is not None:
        from server.gamedata.entity_view import entity_label

        return entity_label(e, naming)
    return e.name_cn or e.name or "从者"


def mark_grand(store: FactStore, team: list, grand_trait: int | None, naming=None) -> tuple[list, str | None]:
    """要求冠位从者的关卡：编队中第一个符合职阶的从者（且该职阶已开放冠位）标为冠位从者。"""
    if grand_trait is None or any(f.grand for f in team):
        return team, None
    for i, f in enumerate(team):
        d = store.detail(f.entity_id)
        if d and grand_trait in d.traits and grand_info(store, f.entity_id) is not None:
            team = [*team[:i], replace(f, grand=True), *team[i + 1 :]]
            return team, f"{_label(store, f.entity_id, naming)}视为冠位从者（本关要求冠位从者出击）"
    return team, None


def apply_battle_options(
    store: FactStore,
    naming,
    team: list,
    *,
    class_board: bool,
    grand: str | None,
    grand_trait: int | None,
) -> tuple[list, list[str]]:
    """把「满树」「冠位从者」口径套到编队上。返回 (编队, 说明)。"""
    from server.gamedata.entity_view import resolve_entity

    notes: list[str] = []
    team = [replace(f, class_board=class_board) for f in team]
    if grand:
        target = resolve_entity(store, grand, kind="servant", naming=naming)
        hit = next((i for i, f in enumerate(team) if f.entity_id == target.id), None)
        if hit is not None and grand_info(store, target.id) is not None:
            team = [*team[:hit], replace(team[hit], grand=True), *team[hit + 1 :]]
            notes.append(f"{_label(store, target.id, naming)}按冠位从者计算")
        else:
            notes.append(f"「{grand}」不在编队中或其职阶尚未开放冠位，未按冠位从者计算")
    team, note = mark_grand(store, team, grand_trait, naming)
    if note:
        notes.append(note)
    return team, notes
