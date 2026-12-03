"""Use recorded slots to compare shared teams with the player's stated preferences."""

from server.gamedata.entity_view import entity_label
from server.gamedata.ir import MemberPreference


def apply_max_bond_defaults(players, preferences, required, constraints):
    """A max-bond fact defaults to avoiding the player's own copy."""
    normalized = list(preferences)
    for sid, player in players.items():
        if player.bond != 15 or player.ownership == "未持有":
            continue
        relevant = [
            (key, pref)
            for key, pref in normalized
            if key == sid and pref.source in ("全队", "自备") and pref.direction == "优先使用"
        ]
        # A roster fact can be cited as evidence of ownership, but not as an instruction to field it.
        unsupported = [(key, pref) for key, pref in relevant if not _explicit_use(pref.quote)]
        normalized = [entry for entry in normalized if entry not in unsupported]
        explicit = (
            len(relevant) > len(unsupported)
            or sid in required
            or any(
                source in ("全队", "自备") and member == sid and minimum > 0
                for source, member, _, minimum, _ in constraints
            )
        )
        if explicit or any(
            key == sid and pref.source in ("全队", "自备") and pref.direction == "尽量回避" for key, pref in normalized
        ):
            continue
        normalized.append(
            (sid, MemberPreference(servant=player.servant, source="自备", direction="尽量回避", quote=player.quote))
        )
    return normalized


def _explicit_use(quote: str) -> bool:
    """Keep priority only when the quoted language actually requests use."""
    return not any(
        word in quote for word in ("不用", "不带", "不想", "不要", "回避", "别用", "少用", "能不用")
    ) and any(
        word in quote
        for word in (
            "优先用",
            "优先带",
            "继续用",
            "继续带",
            "想用",
            "想带",
            "要用",
            "要带",
            "仍用",
            "仍带",
            "还是用",
            "还是带",
            "可以用",
            "可以带",
        )
    )


def match_bond_rank_np(data, players):
    """Only rank samples that use the specified owned servants within their NP limits."""
    roster = data["team"]
    members = [slot for key in ("onFieldSvts", "backupSvts") for slot in roster.get(key) or [] if slot]
    uncertain = False
    for sid, player in players.items():
        if player.np_level is None or player.ownership != "持有":
            continue
        matches = [m for m in members if m.get("svtId") == sid]
        recorded = [m.get("tdLv") for m in matches if m.get("supportType") == "none"]
        if any(type(level) is int and 1 <= level <= player.np_level for level in recorded):
            continue
        if any(type(level) is not int or not 1 <= level <= 5 for level in recorded) or any(
            m.get("supportType") not in ("none", "friend", "npc") for m in matches
        ):
            uncertain = True
        else:
            return False
    return None if uncertain else True


def assess_team(data, players, preferences, owned_only, store, naming):
    """Return eligibility, ordering factors and player-facing evidence."""
    roster = data["team"]
    members = [slot for key in ("onFieldSvts", "backupSvts") for slot in roster.get(key) or [] if slot]
    own = [m for m in members if m.get("supportType") == "none"]
    unknown = [m for m in members if m.get("supportType") not in ("none", "friend", "npc")]
    limits = owned_only or any(p.ownership == "未持有" for p in players.values())

    def allowed(member):
        player = players.get(member.get("svtId"))
        if player and player.ownership == "未持有":
            return False
        return not owned_only or (player is not None and player.ownership == "持有")

    if any(not allowed(m) for m in own):
        return False, (), []
    if limits and any(not allowed(m) for m in unknown):
        return None, (), []

    def label(sid):
        entity = store.entities.get(sid)
        return entity_label(entity, naming) if entity else "未确认从者"

    notes = []
    missing = avoided = practice = known = rare = 0
    for sid, preference in preferences:
        source = {"自备": "none", "好友助战": "friend"}.get(preference.source)
        matches = [m for m in members if m.get("svtId") == sid and (source is None or m.get("supportType") == source)]
        uncertain = source is not None and any(m.get("svtId") == sid for m in unknown)
        if preference.direction == "优先使用":
            missing += 0 if matches else 1
            phrase = "满足优先使用" if matches else "来源待核实" if uncertain else "未满足优先使用"
        else:
            avoided += 2 if matches else int(uncertain)
            phrase = "未满足回避偏好" if matches else "来源待核实" if uncertain else "满足回避偏好"
        notes.append(f"{phrase} · {preference.source}{label(sid)}")

    pending = []
    for member in own:
        sid = member.get("svtId")
        player = players.get(sid)
        if player is None or player.ownership != "持有":
            pending.append(label(sid))
            entity = store.entities.get(sid)
            rare += int(bool(entity and entity.rarity and entity.rarity >= 4))
        else:
            known += 1
        if player is None or player.np_level is None:
            continue
        level = member.get("tdLv")
        suffix = "是否能按玩家练度通关待验证"
        if type(level) is not int or not 1 <= level <= 5:
            practice += 1
            notes.append(f"{label(sid)}的样本宝具等级未记录，{suffix}")
        else:
            practice += 2 if level > player.np_level else 0
            notes.append(f"{label(sid)}样本{level}宝，玩家{player.np_level}宝，{suffix}")
    if pending:
        notes.append("需确认可自备 " + "、".join(dict.fromkeys(pending)))
    if unknown:
        notes.append("部分成员的自备或助战来源未记录")
    return True, (missing, bool(avoided or practice), avoided + practice, -known, rare), notes
