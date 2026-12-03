"""按共享编队的原始槽位计数。职责证据只取打法中实际使用的技能／宝具。"""

from __future__ import annotations

from server.gamedata.entity_view import entity_label
from server.gamedata.share_link import ShareLinkError, decode_share_link

_SOURCES = {"none": "自备", "friend": "好友助战", "npc": "剧情助战"}
# L2 效果标签；不把治疗、生存、控制、给敌方的效果当成给队友的辅助。
_BENEFITS = {
    "gainNp": "充能",
    "regainNp": "每回合充能",
    "upAtk": "提升攻击力",
    "upArts": "提升蓝卡性能",
    "upBuster": "提升红卡性能",
    "upQuick": "提升绿卡性能",
    "upNpdamage": "提升宝具威力",
    "upCriticaldamage": "提升暴击威力",
    "upDropnp": "提升宝具回收",
    "addDamage": "增加伤害",
    "shortenSkill": "缩短技能冷却",
}


# 特殊发动条件、分支选择和叠加数值未还原，不将其视为确定证据。
_SIMPLE_FIELDS = {"Rate", "Value", "Turn", "Count", "ShowState", "HideMiss", "HideNoEffect"}


def _position(value):
    return type(value) is int and 0 <= value < 3


def _recipients(spec, actor, selected, field, slots):
    if not spec.known:
        return None
    if spec.side != "ally" or not spec.includes_others:
        return []
    allies = [slot for slot in field if slot != actor and slots[slot] is not None]
    if spec.selectable:
        if not _position(selected) or slots[field[selected]] is None:
            return None
        chosen = field[selected]
        return [slot for slot in allies if (slot != chosen if spec.raw == "ptOneOther" else slot == chosen)]
    if spec.scope == "all":
        return allies
    return None if allies else []


def _support(slots, data, stores, name):
    """原始记录保留缺失的目标（展示用解析器会默认第 1 位）。证据以原编队位为键。"""
    proof, unsure = {}, set()
    field, bench = [0, 1, 2], [3, 4, 5]
    swaps = iter((data.get("delegate") or {}).get("replaceMemberIndexes") or [])
    mc_id = (data["team"].get("mysticCode") or {}).get("mysticCodeId")
    mc = next((mc for st in stores if mc_id and (mc := st.mystic_code(mc_id))), None)
    facts = {}
    actions = data.get("actions")
    if not actions:
        return proof, set(range(6))
    for act in actions:
        kind, idx = act.get("type"), act.get("skill")
        if kind == "skill" and act.get("svt") is None:
            skill = mc.skills[idx] if mc and _position(idx) and idx < len(mc.skills) else None
            if skill and skill.order_change:
                pair = next(swaps, None)
                if not isinstance(pair, list) or len(pair) != 2 or not all(map(_position, pair)):
                    return proof, set(range(6))
                i, j = pair
                field[i], bench[j] = bench[j], field[i]
            elif not skill and any(slots[b] for b in bench):
                return proof, set(range(6))
            continue
        if kind == "skill":
            uses = [(act.get("svt"), "active")]
        elif kind == "attack":
            cards = act.get("attacks") or []
            if not cards:
                unsure.update(field)
            for card in cards:
                if type(card.get("isTD")) is not bool:
                    pos = card.get("svt")
                    unsure.update([field[pos]] if _position(pos) else field)
            uses = [(a.get("svt"), "np") for a in cards if a.get("isTD") is True]
        else:
            return proof, set(range(6))
        selected = (act.get("options") or {}).get("playerTarget")
        for pos, source in uses:
            if not _position(pos) or not (member := slots[field[pos]]):
                unsure.update(field)
                continue
            slot = field[pos]
            eid = member.get("svtId")
            ids = member.get("skillIds") or []
            oid = member.get("tdId") if source == "np" else ids[idx] if _position(idx) and idx < len(ids) else None
            if source == "np" and (data.get("delegate") or {}).get("tdTypeChanges"):
                unsure.add(slot)
                continue
            key = (eid, source, oid)
            st = next((s for s in stores if key in s.variants), None)
            if st is None:
                unsure.add(slot)
                if any(slots[b] for b in bench):  # 未知操作可能引起退场
                    return proof, set(range(6))
                continue
            if (st, eid) not in facts:
                facts[st, eid] = st.facts_of_entity(eid)
            label = "宝具" if source == "np" else f"技能{idx + 1}"
            for f, tags in facts[st, eid]:
                if f.source != source or f.owner_id != oid or not f.player_visible:
                    continue
                if (
                    f.func_type in {"moveToLastSubmember", "forceInstantDeath", "instantDeath", "lossHp"}
                    and f.target.side == "ally"
                ):
                    return proof, set(range(6))  # 不再猜测后续出手者
                benefit = next((text for tag, text in _BENEFITS.items() if tag in tags), None)
                if not benefit:
                    continue
                targets = _recipients(f.target, slot, selected, field, slots)
                if targets == []:
                    continue
                if (
                    targets is None
                    or f.trigger
                    or f.functvals
                    or f.target_groups
                    or f.quest_traits
                    or f.trait_vals
                    or f.func_type not in {"gainNp", "shortenSkill", "addState", "addStateShort"}
                    or not f.svals_raw
                    or not f.values
                    or not all(row and all(v is not None and v > 0 for v in row) for row in f.values)
                    or any(set(s) - _SIMPLE_FIELDS or s.get("Rate", 0) < 1000 for row in f.svals_raw for s in row)
                ):
                    unsure.add(slot)
                    continue
                proof.setdefault(slot, f"{label}为{name(targets[0])}{benefit}")
    return proof, unsure


def match_team_slots(team_dict, constraints, store, naming, other_stores=None) -> tuple[bool | None, list[str]]:
    """每条约束分别计算确定／可能命中数；任何确定冲突优先于未证实。"""
    if not constraints:
        return True, []
    try:
        data = team_dict if "team" in team_dict else decode_share_link(team_dict["share_data"])
        team = data["team"]
        slots = []
        for k in ("onFieldSvts", "backupSvts"):
            group = team.get(k) or []
            if not isinstance(group, list) or len(group) > 3:
                return None, []
            slots.extend((group + [None] * 3)[:3])
        if not any(slots):
            return None, []
        stores = [store, *(other_stores or {}).values()]

        def name(i):
            eid = slots[i].get("svtId")
            entity = next((e for st in stores if (e := st.entities.get(eid))), None)
            return f"第{i + 1}位" + (
                entity_label(entity, naming) if entity and entity.name_cn else entity.name if entity else "从者"
            )

        roles = None
        uncertain, evidence = False, []
        for source, eid, role, low, high, *np_range in constraints:
            certain = possible = 0
            for i, m in enumerate(slots):
                if m is None or (eid and m.get("svtId") and m["svtId"] != eid):
                    continue
                origin = _SOURCES.get(m.get("supportType"))
                if source != "全队" and origin and source != origin:
                    continue
                known = bool(m.get("svtId")) and (source == "全队" or origin is not None)
                detail = ""
                if np_range:
                    level = m.get("tdLv")
                    if type(level) is int and 1 <= level <= 5:
                        if not np_range[0] <= level <= np_range[1]:
                            continue
                        detail = f"（{level}宝）"
                    else:
                        known = False
                if role:
                    if roles is None:
                        roles = _support(slots, data, stores, name)
                    proof, unsure = roles
                    if i not in proof and i not in unsure:
                        continue
                    known = known and i in proof
                    detail += "：" + proof[i] if i in proof else ""
                possible += 1
                if known:
                    certain += 1
                    evidence.append(f"{origin or '来源未记录'}{'辅助' if role else ''}：{name(i)}{detail}")
            if possible < low or (high is not None and certain > high):
                return False, []
            uncertain |= certain < low or (high is not None and possible > high)
        return (None, []) if uncertain else (True, list(dict.fromkeys(evidence)))
    except (ShareLinkError, KeyError, TypeError, AttributeError):
        return None, []  # 无法还原的共享记录不构成反例，也不能入选。
