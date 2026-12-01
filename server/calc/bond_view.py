"""羁绊计算结果的全中文投影（L4，ADR-038）：给大模型、卡片共用，不含内部 ID。"""

from __future__ import annotations

from server.calc.bond import BondError, BondMember, TeamBond, quest_event_id, runs_needed, team_bond
from server.calc.bond_solver import Box, SolverError, solve_max_bond
from server.gamedata.entity_view import entity_label, resolve_entity
from server.gamedata.model import Quest
from server.gamedata.naming import Naming
from server.gamedata.query import NotFound, QueryError, choose_candidate, find_quests
from server.gamedata.store import FactStore

POSITION_NAMES = {0: "前排1", 1: "前排2", 2: "前排3", 3: "后排1", 4: "后排2", 5: "后排3"}
GRAND_HINT = "冠位"  # 冠位戴冠战关卡：v1 未计入冠位从者与第三礼装


def resolve_bond_quest(store: FactStore, name: str) -> tuple[Quest, int, int]:
    """关卡名 → (关卡, 阶段, 基础羁绊)；取有基础羁绊数据的最后一个阶段。"""
    quests = find_quests(store, name_contains=name, limit=30)
    if not quests:
        raise NotFound(f"没有找到关卡「{name}」")
    exact = [q for q in quests if q.name == name] or quests
    with_bond = []
    for q in exact:
        rows = store._conn.execute(
            "SELECT phase, bond FROM quest_phase WHERE quest_id=? AND bond > 0 ORDER BY phase DESC LIMIT 1", (q.id,)
        ).fetchall()
        if rows:
            with_bond.append((q, rows[0][0], rows[0][1]))
    if not with_bond:
        raise QueryError(f"关卡「{exact[0].name}」没有基础羁绊数据（可能是剧情关卡或尚未同步明细）")
    distinct = {}
    for entry in with_bond:
        q = entry[0]
        distinct.setdefault(f"{q.name}（{q.war_name}）", entry)
    if len(distinct) > 1:
        choices = [(str(entry[0].id), label) for label, entry in list(distinct.items())[:10]]
        key = choose_candidate("bond_quest", name, f"「{name}」对应多个关卡", choices)
        entry = next(entry for entry in with_bond if str(entry[0].id) == key)
        return entry
    return with_bond[0]


def _quest_block(quest: Quest, phase: int, bond: int) -> dict:
    return {"名称": quest.name, "所属": quest.war_name, "阶段": phase, "基础羁绊": bond, "体力": quest.consume}


def _member_rows(store: FactStore, naming: Naming, team: TeamBond, members: list[BondMember]) -> list[dict]:
    by_pos = {m.position: m for m in members}
    rows = []
    for mb in sorted(team.members, key=lambda x: x.position):
        m = by_pos[mb.position]
        row = {
            "位置": POSITION_NAMES[mb.position],
            "从者": entity_label(store.entities[mb.entity_id], naming),
            "_id": mb.entity_id,
        }
        if m.ce_id:
            row["礼装"] = _ce_name(store, m.ce_id) + ("（满破）" if m.ce_limit_break else "（未满破）")
        steps = [f"基础 {mb.base}"]
        if mb.front_rate:
            steps.append(f"前排 +{mb.front_rate / 10:g}% → {mb.first}")
        if mb.sources:
            parts = "、".join(f"{s.label} +{s.rate / 10:g}%" for s in mb.sources if s.rate)
            if parts:
                steps.append(f"加成（{parts}）合计 +{mb.applied_rate / 10:g}% → {mb.second}")
            adds = "、".join(f"{s.label} +{s.add}" for s in mb.sources if s.add)
            if adds:
                steps.append(f"固定加值（{adds}）")
        row["单场羁绊"] = mb.bond
        row["计算"] = "；".join(steps)
        if mb.capped_level:
            row["说明"] = "已达羁绊上限，不再获得羁绊（仍提供礼装效果）"
        rows.append(row)
    for m in members:
        if m.support:
            row = {"位置": POSITION_NAMES[m.position], "从者": "助战（不获得羁绊）"}
            if m.ce_id:
                row["礼装"] = _ce_name(store, m.ce_id)
            rows.append(row)
    return sorted(rows, key=lambda r: list(POSITION_NAMES.values()).index(r["位置"]))


def _ce_name(store: FactStore, ce_id: int) -> str:
    e = store.entities.get(ce_id)
    return (e.name_cn or "未收录的礼装") if e else "未收录的礼装"


def _base_notes(quest: Quest, box: Box | None) -> list[str]:
    notes = []
    if GRAND_HINT in (quest.war_name or "") or GRAND_HINT in quest.name:
        notes.append("冠位戴冠战关卡：暂未计入冠位从者与第三礼装的加成")
    notes.append("未计入从者活动被动与活动加成")
    return notes


def servant_bond_view(
    store: FactStore,
    naming: Naming,
    *,
    servants: list[str],
    quest_name: str,
    ces: list[str] | None = None,
    current_level: int | None = None,
    target_level: int | None = None,
    teapot: bool = False,
    box: Box | None = None,
) -> dict:
    """指定从者（最多 5 名，依次放在前排 1、2 与后排）在某关卡的单场羁绊；可附所需场次。"""
    quest, phase, base = resolve_bond_quest(store, quest_name)
    if not servants:
        raise QueryError("请告诉我要计算哪位从者的羁绊")
    entities = [resolve_entity(store, name, kind="servant", naming=naming) for name in servants[:5]]
    ce_entities = [resolve_entity(store, name, kind="ce", naming=naming) for name in (ces or [])[:5]]
    positions = [0, 1, 3, 4, 5]
    members = []
    for i, ent in enumerate(entities):
        ce = ce_entities[i] if i < len(ce_entities) else None
        mlb = box.ces.get(ce.id, True) if (ce and box and box.ces is not None) else True
        level = box.bond_levels.get(ent.id) if box and box.bond_levels else None
        members.append(
            BondMember(positions[i], ent.id, ce_id=ce.id if ce else None, ce_limit_break=mlb, bond_level=level)
        )
    members.append(BondMember(2, None, support=True))
    event_id = quest_event_id(store, quest.id)
    team = team_bond(
        store, base, members, event_id=event_id, teapot=2 if teapot else 1, ce_label=lambda i: _ce_name(store, i)
    )
    view: dict = {
        "关卡": _quest_block(quest, phase, base),
        "编队假设": "指定从者依次放在前排 1、2 与后排，前排 3 为助战（不带礼装）",
        "成员": [{k: v for k, v in r.items() if k != "_id"} for r in _member_rows(store, naming, team, members)],
        "合计单场羁绊": sum(m.bond for m in team.members),
    }
    if teapot:
        view["使用茶壶后合计"] = team.total
    notes = _base_notes(quest, box) + team.notes
    if len(entities) == 1 and (target_level is not None or current_level is not None):
        ent = entities[0]
        detail = store.detail(ent.id)
        level = current_level
        if level is None and box and box.bond_levels:
            level = box.bond_levels.get(ent.id)
            if level is not None:
                notes.append("当前羁绊等级取自导入的持有数据")
        if level is None:
            raise QueryError("请告诉我这位从者现在的羁绊等级")
        goal = target_level or min(level + 1, len(detail.bond_growth))
        if goal > 10:
            notes.append("10 级以上需要先解放羁绊上限")
        runs = runs_needed(detail.bond_growth, level, goal, team.members[0].bond)
        view["升级所需"] = {
            "从": f"{runs.from_level} 级",
            "到": f"{runs.to_level} 级",
            "还需羁绊": runs.points_needed,
            "场次": runs.runs,
            "体力": runs.runs * quest.consume,
            "使用茶壶时场次": runs.runs_with_teapot,
        }
        if runs.assumed_progress:
            notes.append("未提供当前等级内的进度：按刚升到该等级计算，实际所需可能更少")
    view["说明"] = notes
    return view


def max_bond_view(
    store: FactStore,
    naming: Naming,
    *,
    quest_name: str,
    required: list[str] | None = None,
    budget: int | None = None,
    teapot: bool = False,
    box: Box | None = None,
    no_bond_ce: list[str] | None = None,
) -> dict:
    """required：必带的从者；同一个从者写两次（「双C呆」）= 自己带一名 + 借一名同样的助战。
    no_bond_ce：这些必带从者不带羁绊礼装（礼装位留给 NP 礼装等）。"""
    from collections import Counter

    quest, phase, base = resolve_bond_quest(store, quest_name)
    ids = [resolve_entity(store, name, kind="servant", naming=naming).id for name in (required or [])[:6]]
    counts = Counter(ids)
    doubled = [i for i, c in counts.items() if c > 1]
    support_id = None
    if doubled:
        if len(doubled) > 1 or counts[doubled[0]] > 2:
            raise QueryError("助战只能借一名：重复指定的从者最多一个、最多两名（自己的 + 助战）")
        support_id = doubled[0]
    req = tuple(dict.fromkeys(ids))
    no_ce = [resolve_entity(store, name, kind="servant", naming=naming).id for name in (no_bond_ce or [])]
    req = tuple(dict.fromkeys([*req, *no_ce]))
    try:
        result = solve_max_bond(
            store,
            base,
            event_id=quest_event_id(store, quest.id),
            budget=budget,
            box=box,
            required=req,
            no_ce=frozenset(no_ce),
            required_front=True,
        )
    except (SolverError, BondError) as exc:
        raise QueryError(str(exc)) from exc
    view: dict = {
        "关卡": _quest_block(quest, phase, base),
        "队伍": _member_rows(store, naming, result.team, result.members),
        "合计单场羁绊": result.total,
        "COST": f"{result.cost_used} / {result.budget}",
        "结论": "这是满足条件的最大值（已穷尽或证明其余组合不会更高）"
        if result.proven_optimal
        else "这是目前找到的最好队伍（未能证明是最大值）",
    }
    if teapot:
        view["使用茶壶后合计"] = result.total * 2
    if result.alternatives:
        view["其他方案"] = [
            {"合计单场羁绊": total, "成员": "、".join(_short(store, m) for m in members if m.entity_id)}
            for total, members in result.alternatives
        ]
    view["说明"] = _base_notes(quest, box) + [
        "每名成员的基础羁绊相同，合计最高的队伍往往是「低 COST 从者 + 多带羁绊礼装」；想练指定从者请说明「必须带谁」",
    ]
    if req:
        view["说明"].append("已按要求带上指定从者")
        view["说明"].append(
            "这套队伍只按羁绊最大安排：没有验证能否 3T 通关，指定从者按你说的顺序优先排前排；"
            "通关所需的辅助与 NP 礼装需要另行确认"
        )
    if no_ce:
        names = "、".join(_short(store, BondMember(0, i)) for i in no_ce)
        view["说明"].append(f"{names}按要求不带羁绊礼装（礼装位留给 NP 礼装等），羁绊礼装只分给其他成员")
    if support_id is not None:
        for row in view["队伍"]:
            if str(row.get("从者", "")).startswith("助战"):
                row["从者"] = f"{_short(store, BondMember(0, support_id))}（助战，不获得羁绊）"
        view["说明"].append(
            "按「双」理解为：自己带一名 + 借一名同样的从者作助战（助战不获得羁绊，助战礼装按最优的羁绊类礼装计）"
        )
    if result.substitutes:
        for row in view["队伍"]:
            svt = row.pop("_id", None)
            subs = result.substitutes.get(svt) if svt else None
            if subs:
                row["可替换为"] = "、".join(_short(store, BondMember(0, s)) for s in subs)
        view["说明"].append("「可替换为」中的从者 COST 与加成命中情况相同，换上后合计不变——同分的最优队伍不止一套")
    for row in view["队伍"]:
        row.pop("_id", None)
    return view


def _short(store: FactStore, m: BondMember) -> str:
    e = store.entities.get(m.entity_id) if m.entity_id else None
    return (e.name_cn or "未收录的从者") if e else "未收录的从者"
