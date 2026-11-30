"""Atlas 宝具可用性：满解锁时按灵基/灵衣挑选基础宝具，再沿战斗切换边收集候选。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from server.gamedata.model import NpFormAvailability

_VALUE_AXES = ("svals", "svals2", "svals3", "svals4", "svals5")


def _bindings(svt_id: int, ability: dict, key: str) -> Iterable[dict]:
    # 同一个宝具 ID 可以有多个绑定（例如玛修不同灵衣），不能只看顶层摘要。
    rows = ability.get(key) or ()
    return (r for r in rows if r.get("svtId") == svt_id) if rows else (ability,)


def _conditions(row: dict, svt_id: int, form: int, ascension: int) -> bool:
    # condGroup 内同时满足；不同组满足其一。开放进度（关卡/等级）按满解锁处理。
    groups: dict[int, bool] = {}
    for cond in row.get("releaseConditions") or ():
        kind = cond.get("condType")
        if kind == "equipWithTargetCostume":
            matches = cond.get("condTargetId") == svt_id and cond.get("condNum") == form
        elif kind == "svtLimit":
            matches = cond.get("condTargetId") == svt_id and cond.get("condNum", 0) <= ascension
        else:
            # 未知条件不能当成放行分支，尤其是并列条件组。
            matches = kind == "questClear"
        group = cond.get("condGroup", 0)
        groups[group] = groups.get(group, True) and matches
    return not groups or any(groups.values())


def _forms(svt: dict) -> set[int]:
    svt_id = svt["id"]
    forms = {row["limitCount"] for row in svt.get("limits") or ()} or {0, 1, 2, 3, 4}
    # Atlas 的 limits 只列普通灵基；从本从者的宝具绑定读取额外 display limitCount。
    for np in svt.get("noblePhantasms") or ():
        for row in _bindings(svt_id, np, "npSvts"):
            forms.update(
                c["condNum"]
                for c in row.get("releaseConditions") or ()
                if c.get("condType") == "equipWithTargetCostume" and c.get("condTargetId") == svt_id
            )
    return forms


def _slot_winners(rows: Iterable[tuple[dict, dict]]) -> list[dict]:
    winners: dict[int, tuple[tuple[int, int], dict]] = {}
    for ability, row in rows:
        slot = row.get("num", 1)
        order = (row.get("priority", 0), ability["id"])
        if slot not in winners or order > winners[slot][0]:
            winners[slot] = (order, ability)
    return [w[1] for w in winners.values()]


def _nps(svt: dict, form: int, ascension: int) -> Iterator[dict]:
    svt_id = svt["id"]
    eligible = [
        (np, row)
        for np in svt.get("noblePhantasms") or ()
        for row in _bindings(svt_id, np, "npSvts")
        # 不可施放的空函数记录不是装备候选（例如伊织的剧情占位、变身后的海德）。
        if np.get("functions") and _conditions(row, svt_id, form, ascension)
    ]
    by_id = {np["id"]: np for np, _ in eligible}
    # num=1 是装备中的宝具；其它 num 是显式引用的切换支路，不是并列的装备槽。
    # 强化替换基础宝具后，走的是新版的 switch 表（例如 EMIYA 的 200197，不是 200198）。
    todo = _slot_winners((np, row) for np, row in eligible if row.get("num", 1) == 1)
    seen: set[int] = set()
    while todo:
        np = todo.pop()
        np_id = np["id"]
        if np_id in seen:
            continue
        seen.add(np_id)
        yield np
        script = np.get("script") or {}
        excluded = set(script.get("excludeTdChangeTypes") or ())
        links = {td_id for index, td_id in enumerate(script.get("tdTypeChangeIDs") or (), 1) if index not in excluded}
        links.update(r["noblePhantasmId"] for r in script.get("tdChangeByBattlePoint") or ())
        todo.extend(by_id[td_id] for td_id in links if td_id in by_id)


def _skills(svt: dict, form: int, ascension: int) -> Iterator[dict]:
    svt_id = svt["id"]
    yield from _slot_winners(
        (sk, row)
        for sk in svt.get("skills") or ()
        for row in _bindings(svt_id, sk, "skillSvts")
        if row.get("condLimitCount", 0) <= ascension and _conditions(row, svt_id, form, ascension)
    )
    yield from svt.get("classPassive") or ()
    yield from (row["skill"] for row in svt.get("appendPassive") or () if row.get("skill"))


def _transforms(
    ability: dict,
    triggers: dict[int, dict],
    trigger_types: frozenset[str],
    levels: set[int] | None = None,
    ancestry: frozenset[tuple[int, int]] = frozenset(),
) -> Iterator[dict]:
    for f in ability.get("functions") or ():
        # 只读取自身的战斗变身，不把敌人/队友或 svtChange（剧情外观替换）变成候选。
        vals = [
            v
            for axis in _VALUE_AXES
            for level, v in enumerate(f.get(axis) or (), 1)
            if (levels is None or level in levels) and v.get("Rate", 1000) > 0
        ]
        if f.get("funcType") == "transformServant" and f.get("funcTargetType") == "self":
            yield from (v for v in vals if v.get("Value"))
        if f.get("funcTargetType") == "self" and any(b.get("type") in trigger_types for b in f.get("buffs") or ()):
            for ref in {(v.get("Value"), v.get("Value2") or 1) for v in vals} - ancestry:
                child_id, level = ref
                if child_id in triggers:
                    yield from _transforms(triggers[child_id], triggers, trigger_types, {level}, ancestry | {ref})


def reachable_nps(
    root: dict, servants: dict[int, dict], triggers: dict[int, dict], trigger_types: frozenset[str]
) -> dict[int, tuple[dict, set[NpFormAvailability]]]:
    """返回 NP ID → (原始 NP, 形态证据)。仅从可玩根的状态开始遍历。"""
    root_id = root["id"]
    todo = [(form, root_id, form) for form in sorted(_forms(root), reverse=True)]
    seen: set[tuple[int, int, int]] = set()
    out: dict[int, tuple[dict, set[NpFormAvailability]]] = {}
    while todo:
        initial, svt_id, form = state = todo.pop()
        if state in seen:
            continue
        seen.add(state)
        svt = servants[svt_id]
        # 变身能切换形态，但不会提高或降低出战时的突破进度；灵衣按满突破。
        ascension = min(initial, 4)
        nps = list(_nps(svt, form, ascension))
        for np in nps:
            _, availability = out.setdefault(np["id"], (np, set()))
            availability.add(NpFormAvailability(initial, svt_id, form))
        for ability in (*nps, *_skills(svt, form, ascension)):
            for v in _transforms(ability, triggers, trigger_types):
                target = v["Value"]
                if target not in servants:
                    continue
                target_form = form if v.get("UseUserSpecifiedLimitCount") == 1 else v.get("SetLimitCount", form)
                todo.append((initial, target, target_form))
    return out
