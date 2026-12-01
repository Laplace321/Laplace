"""首回合 NP 结果的全中文投影（L4，R6.2）。"""

from __future__ import annotations

from server.calc.np import GAUGE_MAX, NP_READY_PCT, NpMember, first_turn_np
from server.gamedata.entity_view import entity_label, resolve_entity
from server.gamedata.naming import Naming
from server.gamedata.query import NotFound, choose_candidate
from server.gamedata.store import FactStore

POSITIONS = ("前排1", "前排2", "前排3", "后排1", "后排2", "后排3")


def resolve_mystic_code(store: FactStore, name: str):
    text = name.strip()
    codes = [mc for mc in store.mystic_codes() if mc is not None]
    exact = [mc for mc in codes if text in (mc.name_cn, mc.name)]
    hits = exact or [
        mc for mc in codes if text in (mc.name_cn or "") or (mc.name_cn and mc.name_cn.replace("魔术礼装·", "") == text)
    ]
    if not hits:
        raise NotFound(
            f"没有找到魔术礼装「{name}」",
            [mc.name_cn for mc in codes if mc.name_cn and set(text) & set(mc.name_cn)][:5],
        )
    if len(hits) > 1:
        choices = [(str(mc.id), mc.name_cn or mc.name) for mc in hits[:10]]
        key = choose_candidate("mystic_code", name, f"「{name}」对应多个魔术礼装", choices)
        return next(mc for mc in hits if str(mc.id) == key)
    return hits[0]


def first_turn_np_view(
    store: FactStore,
    naming: Naming,
    *,
    servants: list[str],
    ces: list[str] | None = None,
    attacker: str | None = None,
    mystic_code: str | None = None,
    mystic_code_level: int = 10,
    append2_level: int | None = None,
    skill_level: int = 10,
) -> dict:
    entities = [resolve_entity(store, name, kind="servant", naming=naming) for name in servants[:6]]
    ce_list = [resolve_entity(store, name, kind="ce", naming=naming) if name else None for name in (ces or [])[:6]]
    if attacker:
        target = resolve_entity(store, attacker, kind="servant", naming=naming)
        candidates = [i for i, e in enumerate(entities[:3]) if e.id == target.id]
        if not candidates:
            raise NotFound(f"主力「{attacker}」需要在前排（编队前 3 名）")
        attacker_pos = candidates[0]
    else:
        attacker_pos = 0
    team = []
    for i, e in enumerate(entities):
        ce = ce_list[i] if i < len(ce_list) else None
        team.append(
            NpMember(
                position=i,
                entity_id=e.id,
                skill_levels=(skill_level,) * 3,
                append2_level=(append2_level or 0) if i == attacker_pos else 0,
                ce_id=ce.id if ce else None,
            )
        )
    mc = resolve_mystic_code(store, mystic_code) if mystic_code else None
    result = first_turn_np(
        store, team, attacker=attacker_pos, mystic_code_id=mc.id if mc else None, mystic_code_level=mystic_code_level
    )
    main = result.members[attacker_pos]
    raw_total = sum(s.percent for s in main.sources)
    view: dict = {
        "编队": [
            {"位置": POSITIONS[m.position], "从者": entity_label(store.entities[m.entity_id], naming)}
            | ({"礼装": store.entities[m.ce_id].name_cn or "礼装"} if m.ce_id else {})
            for m in team
        ],
        "主力": entity_label(store.entities[main.entity_id], naming),
        "首回合出卡前NP": f"{main.total:g}%",
        "结论": "首回合可以开宝具"
        if main.total >= NP_READY_PCT
        else f"首回合还差 {NP_READY_PCT - main.total:g}% 才能开宝具",
        "充能来源": [f"{s.label} +{s.percent:g}%" for s in main.sources],
    }
    if raw_total > GAUGE_MAX:
        view["说明补充"] = f"充能合计 {raw_total:g}%，超过 NP 槽上限 {GAUGE_MAX}%"
    if mc is not None:
        view["魔术礼装"] = f"{mc.name_cn or mc.name}（等级{mystic_code_level}）"
    if result.swap is not None:
        out_pos, in_pos = result.swap
        oc = next((sk for sk in mc.skills if sk.order_change), None) if mc else None
        oc_name = f"御主技能{oc.index + 1}「{oc.name_cn or oc.name}」" if oc else "换人"
        view["换人"] = (
            f"使用{oc_name}：{store.entities[team[out_pos].entity_id].name_cn} 放完技能后换下，"
            f"{store.entities[team[in_pos].entity_id].name_cn} 上场再放技能"
        )
    others = [
        {"从者": store.entities[mb.entity_id].name_cn, "NP": f"{mb.total:g}%"}
        for p, mb in sorted(result.members.items())
        if p != attacker_pos
    ]
    if others:
        view["其他前排"] = others
    notes = [f"技能按 {skill_level} 级计算，单体充能全部给主力；礼装按满破计算"]
    notes.append(
        f"附加技能 2「魔力装填」按 {append2_level} 级计算" if append2_level else "附加技能 2「魔力装填」按未解放计算"
    )
    if mc is None:
        notes.append("未指定魔术礼装，未计入御主技能")
    notes += result.notes
    notes.append("未计入宝具充能、条件触发的充能与活动加成；首回合打完后的 NP 回收需结合伤害计算（后续阶段）")
    view["说明"] = notes
    return view
