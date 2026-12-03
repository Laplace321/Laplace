"""周回本 3T 验证的全中文投影（L4，R6.3e，ADR-039）。

默认满练最优（ADR-039）：技能 10 级、附加技能全部 10 级（含「魔力装填」开场 NP）、礼装满破满级、
芙芙 +1000、从者自然满级；主力宝具 1 宝（玩家可改）。
"""

from __future__ import annotations

from server.calc.attack import Fighter, event_bonus_applies
from server.calc.battle import BattleResult, Simulator
from server.calc.damage_view import quest_waves, resolve_battle_quest
from server.calc.np import MemberNp, NpMember, _start_np
from server.calc.np_view import POSITIONS, resolve_mystic_code
from server.gamedata.entity_view import entity_label, resolve_entity
from server.gamedata.naming import Naming
from server.gamedata.query import AmbiguousQuery, NotFound, QueryError
from server.gamedata.store import FactStore

FULL_APPENDS = (10, 10, 10, 10, 10)
DEFAULT_FOU = 1000


def start_np(store: FactStore, f: Fighter, quest_traits: frozenset[int] | None = None) -> int:
    """开场 NP（0.01% 单位）：礼装开场充能 + 附加技能 2「魔力装填」+ 活动加成的开场充能（关卡特性匹配时）。"""
    target = MemberNp(f.position, f.entity_id)
    append2 = f.append_levels[1] if len(f.append_levels) > 1 else 0
    _start_np(store, NpMember(f.position, f.entity_id, append2_level=append2, ce_id=f.ce_id), target)
    total = int(round(target.total * 100))
    if quest_traits:
        from server.calc.attack import pick_bond_tiers

        np_bonuses = [
            b
            for b in store.event_bonuses(f.entity_id)
            if b.func_type == "gainNp" and event_bonus_applies(b, quest_traits)
        ]
        for b in pick_bond_tiers(np_bonuses):
            total += b.value
    from server.calc.boards import board_start_np

    total += board_start_np(store, f)[0]  # 职阶星图 / 冠位强化盘开场充能（R6.8）
    return min(total, 30000)


def quest_field_traits(
    store: FactStore, quest_id: int, phase: int, enemy_store: FactStore | None = None
) -> frozenset[int]:
    """关卡阶段特性（活动关卡特性等）；本服缺阶段明细时用另一服同 ID 关卡。"""
    for st in (store, enemy_store):
        if st is None:
            continue
        qp = st.quest_phase(quest_id, phase)
        if qp is not None and qp.field_traits:
            return frozenset(qp.field_traits)
    return frozenset()


def build_team(
    store: FactStore,
    naming: Naming,
    servants: list[str],
    ces: list[str] | None,
    np_levels: dict[int, int] | None = None,
    fou: int | None = None,
) -> list[Fighter]:
    entities = [resolve_entity(store, name, kind="servant", naming=naming) for name in servants[:6]]
    ce_list = [resolve_entity(store, name, kind="ce", naming=naming) if name else None for name in (ces or [])[:6]]
    team = []
    for i, e in enumerate(entities):
        ce = ce_list[i] if i < len(ce_list) else None
        team.append(
            Fighter(
                position=i,
                entity_id=e.id,
                atk_fou=DEFAULT_FOU if fou is None else fou,
                np_level=(np_levels or {}).get(i, 1),
                append_levels=FULL_APPENDS,
                ce_id=ce.id if ce else None,
            )
        )
    return team


def _pct(v: int) -> str:
    return f"{v / 100:g}%"


def result_view(store: FactStore, naming: Naming, team: list[Fighter], result: BattleResult) -> dict:
    by_pos = {f.position: f for f in team}

    def name(pos: int) -> str:
        return store.entities[by_pos[pos].entity_id].name_cn or "从者"

    dup = {n for n in (name(p) for p in by_pos) if sum(1 for q in by_pos if name(q) == n) > 1}

    def _unit(pos: int) -> str:
        """同名从者（如双术阶阿尔托莉雅）按编队位置区分。"""
        return f"{name(pos)}（{POSITIONS[pos]}）" if name(pos) in dup else name(pos)

    turns = []
    for t in result.turns:
        turns.append(
            {
                "回合": t.turn,
                "技能": t.actions or ["不放技能"],
                "宝具": [
                    {
                        "从者": name(h.attacker),
                        "开宝具前NP": _pct(h.np_before),
                        "OC": h.oc,
                        "回收NP": _pct(h.refund),
                    }
                    for h in t.nps
                ],
                "敌人": [
                    {"敌人": n, "最低伤害": f"{d:,}", "血量": f"{hp:,}", "结果": "击破" if killed else "未击破"}
                    for h in t.nps
                    for n, d, hp, killed in h.damages
                ],
                "回合结束NP": {_unit(p): _pct(v) for p, v in t.np_after.items()},
                "本回合": "清场" if t.cleared else "未清场",
            }
        )
    return {
        "结论": "可以稳定 3T（按最低随机数）"
        if result.success
        else f"无法 3T：{result.reason}" + ("（搜索达到时间上限，结论可能不完整）" if result.timed_out else ""),
        "每回合": turns,
        "搜索": f"尝试了 {result.explored:,} 种技能 / 宝具组合",
    }


def farm_view(
    store: FactStore,
    naming: Naming,
    *,
    servants: list[str],
    quest: str | int,
    ces: list[str] | None = None,
    mystic_code: str | None = None,
    mystic_code_level: int = 10,
    np_level: int = 1,
    phase: int | None = None,
    fou: int | None = None,
    enemy_store: FactStore | None = None,
    time_limit: float = 8.0,
    class_board: bool = False,
    grand: str | None = None,
) -> dict:
    from server.calc.boards import apply_battle_options, quest_battle_context

    team = build_team(store, naming, servants, ces, {i: np_level for i in range(6)}, fou)
    q, ph = resolve_battle_quest(store, quest, phase, enemy_store, naming=naming)
    field, grand_trait = quest_battle_context(store, q.id, ph, enemy_store)
    team, option_notes = apply_battle_options(
        store, naming, team, class_board=class_board, grand=grand, grand_trait=grand_trait
    )
    waves_map = quest_waves(store, q.id, ph)
    borrowed = False
    if not waves_map and enemy_store is not None:
        waves_map = quest_waves(enemy_store, q.id, ph)
        borrowed = bool(waves_map)
    if not waves_map:
        raise QueryError(f"关卡「{q.name}」第 {ph} 阶段没有敌人明细")
    waves = [waves_map[w] for w in sorted(waves_map)]
    mc = resolve_mystic_code(store, mystic_code) if mystic_code else None
    traits = quest_field_traits(store, q.id, ph, enemy_store)
    sim = Simulator(
        store,
        team,
        waves,
        mystic_code=mc,
        mystic_code_level=mystic_code_level,
        start_np={f.position: start_np(store, f, traits) for f in team},
        time_limit=time_limit,
        quest_traits=traits,
        field_buffs=field,
    )
    result = sim.solve()
    view: dict = {
        "关卡": {"名称": q.name, "所属": q.war_name, "阶段": ph, "波数": len(waves)}
        | ({"敌人数据": "取自日服同一关卡（国服数据不含敌人明细）"} if borrowed else {}),
        "编队": [
            {"位置": POSITIONS[f.position], "从者": entity_label(store.entities[f.entity_id], naming)}
            | ({"礼装": store.entities[f.ce_id].name_cn or "礼装"} if f.ce_id else {})
            for f in team
        ],
        "开场NP": {store.entities[f.entity_id].name_cn or "从者": _pct(start_np(store, f, traits)) for f in team},
    }
    if mc is not None:
        view["魔术礼装"] = f"{mc.name_cn or mc.name}（等级{mystic_code_level}）"
    view |= result_view(store, naming, team, result)
    notes = [
        f"按满练计算：技能 10 级、附加技能全部 10 级（含「魔力装填」开场 NP）、礼装满破满级、芙芙 +{DEFAULT_FOU if fou is None else fou}、"
        f"从者自然满级；宝具 {np_level} 宝",
        "一回合清一面，只靠宝具；伤害与 NP 回收都按最低随机数（0.9）计算",
        "未计入：普通指令卡与暴击、条件触发或概率生效的效果、敌方被动；关卡场地效果只计入开场无条件生效的部分",
        *option_notes,
    ]
    if len(waves) != 3:
        notes.append(f"这个关卡有 {len(waves)} 波敌人")
    view["说明"] = notes + result.notes
    return view


def _shared_teams_view(
    store: FactStore,
    naming: Naming,
    q,
    required: set[int],
    limit: int,
    enemy_store: FactStore | None,
    excluded: set[int] | None = None,
    *,
    phase: int,
    constraints: list[tuple],
    players: dict | None = None,
    preferences: list | None = None,
    owned_only: bool = False,
    member_scope: str | None = None,
    reference: dict | None = None,
    bond_scope: str | None = None,
) -> dict | None:
    """该关卡的 Chaldea 共享队伍：不需要开场充能礼装的优先，其次点赞多者；逐回合操作复用分享队伍讲解。"""
    from hashlib import sha256

    from server.gamedata.chaldea_teams import SOURCE, lookup, same_quest_ids
    from server.gamedata.share_link import decode_share_link, explain_share, parse_share_team

    stores = [store, *([enemy_store] if enemy_store is not None else [])]
    teams = lookup(same_quest_ids(stores, q))
    if not teams and not (constraints or member_scope or bond_scope or owned_only or players or preferences):
        return None
    collected = bool(teams)
    others = {"JP": enemy_store} if enemy_store is not None else {}

    def team_key(team: dict) -> str:
        return sha256(team["share_data"].encode()).hexdigest()

    current_bond = bond_scope == "当前关卡"
    scope = "已展示" if member_scope == "已展示" else None if current_bond else bond_scope
    if scope:
        if not reference or (q.id, phase) != (reference.get("quest"), reference.get("phase")):
            raise QueryError("当前关卡或阶段与上一轮不同，请重新查询此关卡的共享队伍")
        keyed = {team_key(t): t for t in teams}
        ids = (reference or {}).get("shown" if scope == "已展示" else "matched")
        if ids is None or any(tid not in keyed for tid in ids):
            raise QueryError("上一次的队伍范围已失效，请重新查询此关卡的共享队伍")
        teams = [keyed[tid] for tid in ids]
    if required or excluded:
        teams = [t for t in teams if required <= set(t["members"]) and not (excluded or set()) & set(t["members"])]
    from server.calc.team_preferences import assess_team
    from server.calc.team_slots import match_team_slots
    from server.gamedata.share_link import ShareLinkError

    personalized = bool(players or preferences or owned_only)
    np_limits = [
        ("自备", sid, None, 1, None, 1, p.np_level)
        for sid, p in (players or {}).items()
        if bond_scope and p.np_level and p.ownership == "持有"
    ]
    np_limited = bool(np_limits)
    constraints = [*constraints, *np_limits]
    unknown = 0
    evidence, rankings, decoded = {}, {}, {}
    confirmed = []
    for key, team in {team_key(t): t for t in teams}.items():
        if constraints or personalized:
            try:
                data = team
                if personalized:
                    data = decode_share_link(team["share_data"])
                    decoded[key] = data
                matched, lines = match_team_slots(data, constraints, store, naming, others)
                eligible, rank, notes = (
                    assess_team(data, players or {}, preferences or [], owned_only, store, naming)
                    if personalized
                    else (True, (), [])
                )
            except (ShareLinkError, KeyError, TypeError, AttributeError):
                matched, eligible, lines, notes, rank = None, None, [], [], ()
            if matched is False or eligible is False:
                continue
            if matched is None or eligible is None:
                unknown += 1
                continue
            evidence[key] = lines + notes
            rankings[key] = rank
        confirmed.append(team)
    teams = confirmed

    def needs_np_ce(team: dict) -> bool:
        return any(
            f.func_type == "gainNp" and f.source == "equip"
            for ce in team["ce_ids"]
            for st in stores
            if ce in st.entities
            for f, _ in st.facts_of_entity(ce)
        )

    teams.sort(
        key=lambda t: (
            rankings.get(team_key(t), ()),
            needs_np_ce(t),
            -t["likes"],
            t["dislikes"],
            team_key(t) if personalized else "",
        )
    )
    ids = [team_key(t) for t in teams]
    if reference is not None and (
        not bond_scope or current_bond or member_scope or required or excluded or personalized or constraints
    ):
        reference.update({"quest": q.id, "phase": phase, "matched": ids, "shown": ids[:limit]})
    uncertainty = {"未证实队伍数": unknown} if constraints or personalized else {}
    unknown_note = f"另有 {unknown} 支记录不足，不能确认符合条件。" if unknown else ""
    if not teams:
        member_names = "、".join(
            (st.entities[sid].name_cn or "指定从者")
            for sid in sorted(required)
            if (st := next((candidate for candidate in stores if sid in candidate.entities), None))
        )
        if not collected:
            conclusion = "这个关卡当前没有收录共享队伍。"
        elif required and unknown == 0:
            conclusion = f"当前范围内没有同时满足条件并包含{member_names or '指定从者'}的共享队伍。"
        elif np_limited:
            conclusion = "当前范围内没有可确认满足自备从者和宝具等级条件的共享队伍。"
        else:
            conclusion = "当前范围内没有已证实符合条件的共享队伍。"
        return {
            "推荐编队": [],
            "匹配队伍数": 0,
            **uncertainty,
            "结论": conclusion + unknown_note,
            "说明": [],
        }
    plans = []
    for t in teams if bond_scope else teams[:limit]:
        key = team_key(t)
        data = decoded[key] if key in decoded else decode_share_link(t["share_data"])
        detail = explain_share(parse_share_team(data), store, naming, others)
        detail.pop("关卡", None)
        if evidence.get(key):
            detail["匹配依据"] = evidence[key]
        plans.append({"来源": f"{SOURCE}（编号 {t['team_no']}，👍 {t['likes']}）"} | detail)
    if bond_scope:
        comparable = [
            (tid, plan["单场羁绊"]["合计"], plan)
            for tid, plan in zip(ids, plans, strict=True)
            if "单场羁绊" in plan and not plan.get("国服尚未实装")
        ]
        top = max((score for _, score, _ in comparable), default=None)
        winners = [(tid, plan) for tid, score, plan in comparable if score == top]
        shown = winners[:1] if current_bond else winners
        reference["shown"] = [tid for tid, _ in shown]
        range_label = "当前关卡收录的" if current_bond else f"上一轮{bond_scope}范围的"
        if np_limited:
            range_label = range_label.removesuffix("的") + "中满足自备与宝具等级条件的"
        elif any(len(condition) > 5 for condition in constraints):
            range_label = range_label.removesuffix("的") + "中满足成员与宝具等级条件的"
        summary = f"比较{range_label} {len(teams)} 支共享队伍，其中 {len(comparable)} 支有可比较的羁绊。"
        if top is not None:
            summary += f"单场合计最高为 {top:,}，共 {len(winners)} 支队伍。"
            if current_bond and len(winners) > 1:
                summary += "以下展示其中 1 支。"
        else:
            summary += "暂无可确认最高单场羁绊的队伍。"
        return {
            "推荐编队": [plan for _, plan in shown],
            "匹配队伍数": len(reference["matched"]),
            **uncertainty,
            "结论": summary + unknown_note,
            "说明": ["沿用原编队与礼装，助战成员不获得羁绊；使用当前游戏数据重算。"],
        }
    return {
        "推荐编队": plans,
        "匹配队伍数": len(teams),
        **uncertainty,
        "结论": f"当前范围内有 {len(teams)} 支符合条件的 Chaldea 共享队伍"
        + ("（已按指定从者筛选）" if required else "")
        + ("（已排除不想用的从者）" if excluded else "")
        + f"，以下为其中 {len(plans)} 支"
        + ("（按你的偏好和练度依据排序）。" if personalized else "（不需要开场充能礼装的优先，其次按点赞）。")
        + unknown_note,
        "说明": [
            "共享队伍来自 Chaldea 玩家上传、经其战斗模拟器回放通关，练度与礼装以队伍原样为准",
            "职阶星图按队伍自带设定；国服未实装的从者或礼装会注明",
        ],
    }


def _precomputed_view(
    store: FactStore, q, required: set[int], limit: int, enemy_store: FactStore | None
) -> dict | None:
    from server.calc.farm_plans import is_stale, lookup

    region = store.snapshot().get("region", "CN")
    res = lookup(region, q.id, must_use=required or None, limit=limit)
    if res is None:
        return None
    notes = [f"预先计算于 {res['计算时间'][:10]}（满练、默认宝具等级、按最低随机数模拟验证）"]
    if is_stale(res["指纹"], store, enemy_store):
        notes.append("游戏数据或推荐规则在计算之后有更新，结果待重算")
    if res["状态"] == "无解":
        margin = res["最高比值"] or 0
        conclusion = "预先计算没有找到能稳定 3T 的单核编队" + (
            f"：技能全开时单发宝具最多只能打掉最难一波敌人血量的 {margin:.0%}，需要更高宝具等级或多名输出"
            if margin
            else ""
        )
    elif res["状态"] == "无敌人明细":
        conclusion = "这个关卡没有敌人明细，无法模拟"
    elif not res["编队"]:
        if required:
            return None  # 预算方案里没有包含指定从者的：交给现场计算 / 难关提示
        conclusion = "预先计算没有找到能稳定 3T 的编队"
    else:
        conclusion = f"找到 {len(res['编队'])} 套能稳定 3T 的编队（预先计算，按最低随机数）"
    return {"推荐编队": res["编队"], "结论": conclusion, "说明": notes}


def _team_servant_candidates(store, naming, name):
    try:
        return [resolve_entity(store, name, kind="servant", naming=naming)]
    except AmbiguousQuery as exc:
        return [store.entities[int(sid)] for sid, _ in exc.candidates]


def _coronation_team_quest(store, naming, quest, must_use):
    from server.gamedata.coronation import is_generic_coronation

    if not isinstance(quest, str) or not is_generic_coronation(quest) or not must_use:
        return quest
    try:
        classes = [{e.class_name for e in _team_servant_candidates(store, naming, name)} for name in must_use]
    except NotFound:
        return quest
    common = set.intersection(*classes)
    if len(common) == 1 and (class_key := next(iter(common))) in {
        "saber",
        "archer",
        "lancer",
        "rider",
        "caster",
        "assassin",
        "berserker",
    }:
        return f"冠位戴冠战{class_key}"
    return quest


def _resolve_required_servant(store, naming, name, grand_traits):
    try:
        return resolve_entity(store, name, kind="servant", naming=naming)
    except AmbiguousQuery as exc:
        if grand_traits:
            eligible = [
                sid
                for sid, _ in exc.candidates
                if (detail := store.detail(int(sid))) and grand_traits.intersection(detail.traits)
            ]
            if len(eligible) == 1:
                return store.entities[int(eligible[0])]
        raise


def farm_recommend_view(
    store: FactStore,
    naming: Naming,
    *,
    quest: str | int,
    must_use: list[str] | None = None,
    player_servants=(),
    preferences=(),
    owned_only: bool = False,
    exclude: list[str] | None = None,
    phase: int | None = None,
    enemy_store: FactStore | None = None,
    limit: int = 3,
    sources: list[str] | None = None,
    constraints: list[tuple] | None = None,
    member_scope: str | None = None,
    reference: dict | None = None,
    bond_scope: str | None = None,
) -> dict:
    """给定关卡 → 推荐编队。来源按 config/shared_team_scope.json「推荐来源」依次尝试（1.0 只用共享队伍）。"""
    from server.calc.farm_recommend import recommend
    from server.calc.team_preferences import apply_max_bond_defaults
    from server.gamedata.chaldea_teams import scope

    sources = sources if sources is not None else scope().get("推荐来源", ["共享队伍"])

    from server.gamedata.progress import resolve_progress_quest, teams_quest

    team_note = None
    if isinstance(quest, str):
        hit = resolve_progress_quest(quest)  # 「终章柱子战 Lb4」；没说哪根柱子时抛 PillarNotSpecified → 澄清
        if hit is not None:
            quest = hit[1]
    if isinstance(quest, int):
        quest, team_note = teams_quest(quest)
    from server.gamedata.coronation import KEYWORDS, _grand_traits

    lineup = list(
        dict.fromkeys(
            [
                *(must_use or []),
                *(p.servant for p in player_servants if p.ownership != "未持有"),
                *(p.servant for p in preferences if p.direction == "优先使用"),
            ]
        )
    )
    quest = _coronation_team_quest(store, naming, quest, lineup)
    q, ph = resolve_battle_quest(store, quest, phase, enemy_store, naming=naming)
    waves_map = quest_waves(store, q.id, ph)
    borrowed = False
    if not waves_map and enemy_store is not None:
        waves_map = quest_waves(enemy_store, q.id, ph)
        borrowed = bool(waves_map)
    waves = [waves_map[w] for w in sorted(waves_map)]
    traits = quest_field_traits(store, q.id, ph, enemy_store)
    from collections import Counter

    grand_traits = set()
    if any(word in q.war_name for word in KEYWORDS):
        grand_traits = set(_grand_traits(store, q) or (_grand_traits(enemy_store, q) if enemy_store else ()))
    counts = Counter(_resolve_required_servant(store, naming, n, grand_traits).id for n in must_use or [])
    required = set(counts)
    players = {_resolve_required_servant(store, naming, p.servant, grand_traits).id: p for p in player_servants}
    resolved_preferences = [
        (_resolve_required_servant(store, naming, p.servant, grand_traits).id, p) for p in preferences
    ]
    if owned_only and not any(p.ownership == "持有" for p in players.values()):
        raise AmbiguousQuery("请告诉我可以自备哪些从者，好友助战可另选。", [])
    constraints = [*(constraints or []), *(("全队", sid, None, n, None) for sid, n in counts.items() if n > 1)]
    resolved_preferences = apply_max_bond_defaults(players, resolved_preferences, required, constraints)
    # 排除：同名不同职阶的都排除（「不用梅林」不追问是哪个梅林）
    excluded: set[int] = set()
    for n in exclude or []:
        try:
            excluded.add(resolve_entity(store, n, kind="servant", naming=naming).id)
        except AmbiguousQuery as exc:
            excluded |= {int(k) for k, _ in exc.candidates if str(k).isdigit()}
    # 同一槽位的限制可蕴含更宽泛的数量上限（如「借一名」与「全队排除」冲突）。
    bounds = [
        *(constraints or []),
        *(("全队", sid, None, 1, None) for sid in required),
        *(("全队", sid, None, 0, 0) for sid in excluded),
    ]
    if any(
        cap is not None
        and minimum > cap
        and broad_source in ("全队", source)
        and (broad_sid is None or broad_sid == sid)
        and (broad_role is None or broad_role == role)
        and (not broad_np or (np and broad_np[0] <= np[0] <= np[1] <= broad_np[1]))
        for source, sid, role, minimum, _, *np in bounds
        for broad_source, broad_sid, broad_role, _, cap, *broad_np in bounds
    ):
        raise AmbiguousQuery("成员条件互相冲突，请确认要保留哪项限制", [])
    from server.gamedata.progress import quest_label

    label = quest_label(q.id)  # 国服尚无译名的终章柱子战：中文标签 + 日文原名
    header: dict = {
        "关卡": {
            "名称": f"{label[0]}（日服原名：{q.name}）" if label else (q.name or q.spot_name),
            "所属": label[1] if label else q.war_name,
            "阶段": ph,
        }
        | ({"波数": len(waves)} if waves else {})
        | ({"敌人数据": "取自日服同一关卡（国服数据不含敌人明细）"} if borrowed else {}),
    }
    if waves:
        header["敌人"] = [
            {
                "波次": f"第 {i + 1} 波",
                "敌人": [f"{e.name}（{naming.class_name(e.class_name) or e.class_name}，{e.hp[0]:,}）" for e in wave],
            }
            for i, wave in enumerate(waves)
        ]
    # 1. Chaldea 共享队伍（ADR-042）：社区真实通关的队伍优先
    shared = _shared_teams_view(
        store,
        naming,
        q,
        required,
        limit,
        enemy_store,
        excluded,
        phase=ph,
        constraints=constraints,
        reference=reference,
        players=players,
        preferences=resolved_preferences,
        owned_only=owned_only,
        member_scope=member_scope,
        bond_scope=bond_scope,
    )
    if bond_scope and shared is None:
        raise QueryError("上一次的队伍范围已失效，请重新查询此关卡的共享队伍")
    if shared is not None:
        if team_note:
            shared = shared | {"说明": [team_note, *(shared.get("说明") or [])]}
        return header | shared
    if "预算" not in sources and "现场模拟" not in sources:
        return header | {
            "推荐编队": [],
            "结论": "这个关卡暂时没有收录社区共享队伍。目前收录的是冠位戴冠战各职阶最终本，"
            "以及日服「最終物資補給作戦」起各活动的最终本（约为国服未来一年的活动）"
            + ("中包含指定从者的队伍" if required else ""),
            "说明": ["可以把你的编队或 Chaldea 分享链接发给我，我来验证能否 3T"],
        }
    # 2. 预算结果（ADR-040，1.x）：命中白名单时直接检索
    precomputed = _precomputed_view(store, q, required, limit, enemy_store) if "预算" in sources else None
    if precomputed is not None:
        return header | precomputed
    if "现场模拟" not in sources:
        return header | {"推荐编队": [], "结论": "这个关卡的配队方案尚未预算", "说明": []}
    if not waves:
        raise QueryError(f"关卡「{q.name}」第 {ph} 阶段没有敌人明细，暂时无法模拟")
    # 3. 难关不做现场计算
    from server.calc.farm_plans import is_hard_quest

    if is_hard_quest(q):
        return header | {
            "推荐编队": [],
            "结论": "这个关卡属于难关（90++ / 高难 / 冠位戴冠战），配队方案尚未预算；可以告诉我你的编队，我来验证能否 3T",
            "说明": ["难关的配队方案由离线批量计算后发布，暂未覆盖这个关卡"],
        }
    # 4. 简单关卡：限时现场计算
    stats: dict = {}
    found, tried, timed_out = recommend(
        store, waves, must_use=required or None, limit=limit, quest_traits=traits, stats=stats
    )
    view: dict = {
        "关卡": {"名称": q.name, "所属": q.war_name, "阶段": ph, "波数": len(waves)}
        | ({"敌人数据": "取自日服同一关卡（国服数据不含敌人明细）"} if borrowed else {}),
        "敌人": [
            {
                "波次": f"第 {i + 1} 波",
                "敌人": [f"{e.name}（{naming.class_name(e.class_name) or e.class_name}，{e.hp[0]:,}）" for e in wave],
            }
            for i, wave in enumerate(waves)
        ],
    }
    plans = []
    for r in found:
        team = r.candidate.team
        mc = store.mystic_code(r.mystic_code_id)
        plan = {
            "主力": entity_label(store.entities[r.candidate.attacker], naming),
            "配法": r.candidate.template,
            "编队": [
                f"{POSITIONS[f.position]}：{entity_label(store.entities[f.entity_id], naming)}"
                + (f"（宝具{f.np_level}）" if f.position == 0 and f.np_level > 1 else "")
                + (f"，礼装「{store.entities[f.ce_id].name_cn or '礼装'}」（满级）" if f.ce_id else "")
                for f in team
            ],
            "魔术礼装": (mc.name_cn or mc.name) if mc else "",
        }
        plan |= result_view(store, naming, team, r.result)
        if "含活动特攻" in r.result.notes:
            plan["活动特攻"] = "已计入"
        plans.append(plan)
    view["推荐编队"] = plans
    from server.calc.farm_recommend import HEADROOM

    if not plans and stats.get("candidates") and stats["best_margin"] * HEADROOM < 1:
        view["结论"] = (
            f"没有找到能稳定 3T 的单核编队：技能全开时单发宝具最多只能打掉最难一波敌人血量的 {stats['best_margin']:.0%}"
            "，需要更高宝具等级或多名输出"
        )
    elif not plans:
        view["结论"] = (
            "在默认练度下没有找到能稳定 3T 的单核编队"
            + ("（搜索时间用尽，可能还有未验证的组合）" if timed_out else "")
            + "；可以尝试提高主力宝具等级，或指定编队让我验证"
        )
    else:
        view["结论"] = f"找到 {len(plans)} 套能稳定 3T 的编队（按最低随机数）"
    view["说明"] = [
        "按满练计算：技能 10 级、附加技能全部 10 级、主力带羁绊礼装（满级）、芙芙 +1000；"
        "主力三星及以下按宝具 5，其余按宝具 1；辅助为常用双辅助模板",
        "一回合清一面，只靠宝具；伤害与 NP 回收都按最低随机数计算",
        "活动关卡会计入活动特攻从者的加成",
        f"共验证 {tried} 个候选主力",
    ]
    return view
