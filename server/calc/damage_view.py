"""宝具伤害与逐波击破的全中文投影（L4，R6.3b-2）。

默认养成假设（可由参数覆盖，均写进「说明」）：从者自然满级、芙芙 +1000、技能 10 级、宝具 1 宝、OC 1、
礼装满破满级；前排全部技能都放（可选单体给主力），魔术礼装除换人外的技能都放。
所有波次都按首回合放完技能后的状态计算（不模拟持续回合与冷却）。
"""

from __future__ import annotations

from dataclasses import replace

from server.calc.attack import (
    AOE_NP_TRAIT,
    BuffEntry,
    EnemyDamage,
    EnemyTarget,
    Fighter,
    np_damage,
    prepare_attack,
)
from server.calc.boards import apply_battle_options, quest_battle_context
from server.calc.np_view import POSITIONS, resolve_mystic_code
from server.gamedata.entity_view import _reverse, entity_label, resolve_entity
from server.gamedata.model import Enemy, Quest
from server.gamedata.naming import Naming
from server.gamedata.query import NotFound, QueryError, choose_candidate, find_quests
from server.gamedata.store import FactStore

DEFAULT_FOU = 1000
NEUTRAL = EnemyTarget("无克制关系的敌人", "", "", frozenset())


def resolve_battle_quest(
    store: FactStore, name: str | int, phase: int | None = None, fallback: FactStore | None = None, naming=None
) -> tuple[Quest, int]:
    """关卡名或关卡 ID → (关卡, 阶段)；取有敌人明细的最后一个阶段（或指定阶段）。

    按 ID 时本服没有该关卡（日服已实装、国服未开放）则用 fallback（日服库）的关卡信息。
    """
    if isinstance(name, str):
        from server.gamedata.progress import resolve_progress_quest

        hit = resolve_progress_quest(name)  # 「终章柱子战 Lb4」等；没说哪根柱子时抛 PillarNotSpecified
        if hit is not None:
            name = hit[1]
    if isinstance(name, int):
        q = store.quest(name) or (fallback.quest(name) if fallback else None)
        if q is None:
            raise NotFound(f"没有找到关卡 {name}")
        phases = q.phases_with_enemies or (
            fallback.quest(name).phases_with_enemies if fallback and fallback.quest(name) else ()
        )
        if not phases:
            raise QueryError(f"关卡「{q.name or q.spot_name}」没有敌人明细（数据源未收录）")
        return q, phase or max(phases)
    from server.gamedata.coronation import is_generic_coronation, resolve_coronation

    generic_coronation = naming is not None and is_generic_coronation(name)
    quests = [] if generic_coronation else find_quests(store, name_contains=name, limit=30)
    if generic_coronation:
        cq = resolve_coronation(fallback or store, naming, name)
        if cq is not None:
            quests = [cq]
    elif not quests and naming is not None:
        cq = resolve_coronation(store, naming, name)  # 「冠位戴冠战狂阶最终本」等说法
        if cq is None and fallback is not None:  # 本服尚未开放的职阶（如国服术阶）用日服同一关卡
            cq = resolve_coronation(fallback, naming, name)
        if cq is not None:
            quests = [cq]
    if not quests:
        raise NotFound(f"没有找到关卡「{name}」")
    exact = [q for q in quests if q.name == name] or quests
    usable = [q for q in exact if q.phases_with_enemies and (phase is None or phase in q.phases_with_enemies)]
    if not usable:
        raise QueryError(f"关卡「{exact[0].name}」没有敌人明细（可能是剧情关卡或尚未同步）")
    distinct = {}
    for q in usable:
        q = q
        distinct.setdefault(f"{q.name}（{q.war_name}）", q)
    if len(distinct) > 1:
        choices = [(str(q.id), label) for label, q in list(distinct.items())[:10]]
        key = choose_candidate("battle_quest", name, f"「{name}」对应多个关卡", choices)
        q = next(q for q in usable if str(q.id) == key)
        return q, phase or max(q.phases_with_enemies)
    q = usable[0]
    return q, phase or max(q.phases_with_enemies)


def quest_waves(store: FactStore, quest_id: int, phase: int, field: tuple = ()) -> dict[int, list[EnemyTarget]]:
    """逐波的登场敌人；多段血条按 shift 顺序展开为 hp 元组。field：关卡场地效果（改写职阶相性）。"""
    rows = store.enemies(quest_id, phase)
    shifts: dict[int, Enemy] = {e.npc_id: e for e in rows if e.deck == "shift"}
    relations = [r for fb in field if fb.relation and not fb.conditional for r in fb.relation]
    waves: dict[int, list[EnemyTarget]] = {}
    for e in rows:
        if e.deck != "enemy":
            continue
        bars = [e.hp] + [shifts[n].hp for n in e.shift_npc_ids if n in shifts]
        overrides = tuple((atk, rate) for atk, dfn, rate in relations if dfn == e.class_name)
        waves.setdefault(e.wave, []).append(
            EnemyTarget(e.name, e.class_name, e.attribute, frozenset(e.traits), tuple(bars), e.td_rate, overrides)
        )
    return dict(sorted(waves.items()))


def _progress_store(store: FactStore, enemy_store: FactStore | None, quest_id: int):
    """关卡所属的活动进度组：(组名, 据点标签, 有进度数据的事实库)；不属于时为 None。"""
    for st in (store, enemy_store):
        if st is None:
            continue
        g = st.progress_group(quest_id)
        if g is not None and st.progress_buffs(g[0], 1):
            return g[0], g[1], st
    return None


def progress_entries(st: FactStore, group: str, count: int) -> list[BuffEntry]:
    """已击破 count 个据点时敌方开场被施加的 Buff（作用于全体敌人）。"""
    return [
        BuffEntry(
            f"已击破 {count} 柱「空想别离」"
            + ("中的对全体宝具防御力下降" if AOE_NP_TRAIT in b.ck_op else "中的特殊耐性下降"),
            b.buff_type,
            b.value,
            True,
            (),
            b.ck_op,
            True,
        )
        for b in st.progress_buffs(group, count)
    ]


def _setup_for(store, enemy_store, naming, team, quest_id, phase, attack_kw, class_board, grand):
    """按关卡（特性、场地效果、冠位从者）准备主力的攻击设置。"""
    from server.calc.farm_view import quest_field_traits

    traits = quest_field_traits(store, quest_id, phase, enemy_store)
    field, grand_trait = quest_battle_context(store, quest_id, phase, enemy_store)
    team, _notes = apply_battle_options(
        store, naming, team, class_board=class_board, grand=grand, grand_trait=grand_trait
    )
    try:
        return prepare_attack(store, team, quest_traits=traits, field_buffs=field, **attack_kw)
    except ValueError as exc:
        raise QueryError(str(exc)) from exc


def _quest_battle(store, enemy_store, setup, q, ph, aoe, overcharge, extra=()):
    """一个关卡阶段的逐波结果：(逐波行, 敌人数据说明, 首个生效 Buff 列表, 未计入集合, 每波结果)。"""
    field = ()
    for st in (store, enemy_store):
        if st is not None and not field:
            field = tuple(st.field_buffs(q.id, ph))
    waves = quest_waves(store, q.id, ph, field)
    source_note = None
    if not waves and enemy_store is not None:
        waves = quest_waves(enemy_store, q.id, ph, field)
        if waves:
            source_note = "取自日服同一关卡（国服数据不含敌人明细）"
    if not waves:
        raise QueryError(f"关卡「{q.name}」第 {ph} 阶段没有敌人明细")
    s = replace(setup, buffs=list(setup.buffs) + list(extra)) if extra else setup
    rows, applied, skipped, results_all = [], [], set(), []
    for wave, enemies in waves.items():
        target = 0 if aoe else max(range(len(enemies)), key=lambda i: enemies[i].hp[0] if enemies[i].hp else 0)
        results = np_damage(store, s, enemies, target_index=target, overcharge=overcharge)
        for r in results:
            applied = applied or r.applied
            skipped.update(r.skipped)
        results_all.append(results)
        cleared = all(r.verdict == "稳定击破" and len(r.enemy.hp) <= 1 for r in results) and aoe
        rows.append((wave, results, cleared))
    relation_note = [f"关卡场地效果「{fb.name}」改写了职阶相性" for fb in field if fb.relation and not fb.conditional]
    return rows, source_note, applied, skipped, relation_note


def _pct(v: int) -> str:
    return f"{v:,}"


def _enemy_row(naming: Naming, r: EnemyDamage) -> dict:
    e = r.enemy
    row = {
        "敌人": e.name,
        "职阶": naming.class_name(e.class_name) or e.class_name if e.class_name else "—",
        "血量": " → ".join(f"{h:,}" for h in e.hp) if e.hp else "未知",
        "伤害": f"{r.low:,} ~ {r.high:,}（平均 {r.avg:,}）",
        "结论": r.verdict,
    }
    if len(e.hp) > 1:
        row["说明"] = f"共 {len(e.hp)} 段血条，表中结论只针对第一段"
    return row


def np_damage_view(
    store: FactStore,
    naming: Naming,
    *,
    servants: list[str],
    ces: list[str] | None = None,
    attacker: str | None = None,
    quest: str | None = None,
    phase: int | None = None,
    enemy_class: str | None = None,
    mystic_code: str | None = None,
    mystic_code_level: int = 10,
    np_level: int = 1,
    overcharge: int = 1,
    fou: int | None = None,
    level: int | None = None,
    skill_level: int = 10,
    enemy_store: FactStore | None = None,
    class_board: bool = False,
    grand: str | None = None,
    defeated: int | None = None,
) -> dict:
    """enemy_store：本服没有敌人明细时改读的事实库（国服导出无敌人明细，关卡 ID 与日服一致）。
    class_board：职阶星图满树（默认不满树）；grand：指定冠位从者（冠位戴冠战自动判断）。
    defeated：活动进度关卡（终章决断战）已击破的据点数；不填时对比 0 / 4 / 7 柱三种情况。
    说「终章柱子战」但没说哪根柱子时，对全部柱子逐一计算。"""
    entities = [resolve_entity(store, name, kind="servant", naming=naming) for name in servants[:6]]
    ce_list = [resolve_entity(store, name, kind="ce", naming=naming) if name else None for name in (ces or [])[:6]]
    attacker_pos = 0
    if attacker:
        target = resolve_entity(store, attacker, kind="servant", naming=naming)
        hits = [i for i, e in enumerate(entities[:3]) if e.id == target.id]
        if not hits:
            raise NotFound(f"主力「{attacker}」需要在前排（编队前 3 名）")
        attacker_pos = hits[0]
    fou_value = DEFAULT_FOU if fou is None else fou
    team = []
    for i, e in enumerate(entities):
        ce = ce_list[i] if i < len(ce_list) else None
        main = i == attacker_pos
        team.append(
            Fighter(
                position=i,
                entity_id=e.id,
                level=level if main else None,
                atk_fou=fou_value if main else 0,
                skill_levels=(skill_level,) * 3,
                np_level=np_level if main else 1,
                ce_id=ce.id if ce else None,
            )
        )
    mc = resolve_mystic_code(store, mystic_code) if mystic_code else None
    mc_skills = tuple(sk.index for sk in mc.skills if not sk.order_change) if mc else ()
    from server.gamedata.progress import PillarNotSpecified

    all_pillars = None
    try:
        quest_info = resolve_battle_quest(store, quest, phase, enemy_store, naming=naming) if quest else None
    except PillarNotSpecified as exc:
        quest_info, all_pillars = None, exc
    traits = None
    field: tuple = ()
    grand_trait = None
    if quest_info is not None:
        from server.calc.farm_view import quest_field_traits

        traits = quest_field_traits(store, quest_info[0].id, quest_info[1], enemy_store)
        field, grand_trait = quest_battle_context(store, quest_info[0].id, quest_info[1], enemy_store)
    base_team = list(team)
    team, option_notes = apply_battle_options(
        store, naming, team, class_board=class_board, grand=grand, grand_trait=grand_trait
    )
    attack_kw = {
        "attacker": attacker_pos,
        "overcharge": overcharge,
        "mystic_code_id": mc.id if mc else None,
        "mystic_code_level": mystic_code_level,
        "mystic_skills_used": mc_skills,
    }
    try:
        setup = prepare_attack(store, team, quest_traits=traits, field_buffs=field, **attack_kw)
    except ValueError as exc:
        raise QueryError(str(exc)) from exc

    me = store.entities[team[attacker_pos].entity_id]
    view: dict = {
        "编队": [
            {"位置": POSITIONS[m.position], "从者": entity_label(store.entities[m.entity_id], naming)}
            | ({"礼装": store.entities[m.ce_id].name_cn or "礼装"} if m.ce_id else {})
            for m in team
        ],
        "主力": entity_label(me, naming),
        "宝具": f"{setup.np_variant.name_cn or setup.np_variant.name}（{naming.card(setup.np_card) or '宝具'}，"
        f"{'全体' if 'attackEnemyAll' in setup.np_variant.td_effect_flags else '单体'}，宝具{np_level}、OC{overcharge}）",
        "攻击力": f"{setup.atk:,}（{setup.atk_note}）",
    }
    if mc is not None:
        view["魔术礼装"] = f"{mc.name_cn or mc.name}（等级{mystic_code_level}）"

    aoe = "attackEnemyAll" in setup.np_variant.td_effect_flags
    first_applied: list[str] = []
    skipped: set[str] = set()
    progress_notes: list[str] = []
    if all_pillars is not None:
        rows = []
        for qid, label in all_pillars.candidates:
            q = store.quest(qid) or (enemy_store.quest(qid) if enemy_store else None)
            if q is None or not q.phases_with_enemies:
                continue
            row = {"关卡": label}
            pg = _progress_store(store, enemy_store, q.id)
            counts = [defeated] if defeated is not None else ([0, 4, 7] if pg else [None])
            qph = max(q.phases_with_enemies)
            qsetup = _setup_for(store, enemy_store, naming, base_team, q.id, qph, attack_kw, class_board, grand)
            for n in counts:
                extra = progress_entries(pg[2], pg[0], n) if pg and n else []
                waves, _src, applied, sk, _rel = _quest_battle(
                    store, enemy_store, qsetup, q, qph, aoe, overcharge, extra
                )
                skipped.update(sk)
                first_applied = first_applied or applied
                boss = max((r for _w, rs, _c in waves for r in rs), key=lambda r: r.enemy.hp[0] if r.enemy.hp else 0)
                key = f"已击破 {n} 柱" if n is not None else "结果"
                row[key] = f"{boss.verdict}（{boss.low:,} ~ {boss.high:,}，血量 {boss.enemy.hp[0]:,}）"
            row["敌人"] = _enemy_row(naming, boss)["敌人"] + f"（{_enemy_row(naming, boss)['职阶']}）"
            rows.append(row)
        view["关卡"] = f"{all_pillars.group}（未指定哪根柱子，逐一计算）"
        pg0 = next(
            (p for p in (_progress_store(store, enemy_store, qid) for qid, _ in all_pillars.candidates) if p), None
        )
        if pg0 is not None:
            for n in [defeated] if defeated is not None else [4, 7]:
                eff = [
                    f"{b.label.split('「空想别离」')[-1].lstrip('中的')} {b.value / 10:g}%"
                    for b in progress_entries(pg0[2], pg0[0], n)
                ]
                if n:
                    progress_notes.append(
                        f"已击破 {n} 柱时计入「空想别离」："
                        + "、".join(eff)
                        + ("（对全体宝具的部分只在宝具为全体时生效）" if not aoe else "")
                    )
        view["各柱结果"] = rows
        progress_notes.append("敌人数据取自日服同一关卡（国服尚未开放时）")
        group = all_pillars.group
    elif quest:
        q, ph = quest_info
        view["关卡"] = {"名称": q.name, "所属": q.war_name, "阶段": ph}
        from server.gamedata.progress import quest_label

        label = quest_label(q.id)
        if label is not None:  # 国服尚无译名的终章柱子战：中文标签 + 日文原名
            view["关卡"]["名称"], view["关卡"]["所属"] = f"{label[0]}（日服原名：{q.name}）", label[1]
        pg = _progress_store(store, enemy_store, q.id)
        group = pg[0] if pg else None
        main_n = (defeated if defeated is not None else 0) if pg else None
        if pg:
            view["关卡"]["据点"] = pg[1]
            view["关卡"]["已击破柱数"] = main_n if defeated is not None else "未指定（按 0 柱计算，并对比 4 / 7 柱）"
        extra = progress_entries(pg[2], pg[0], main_n) if pg and main_n else []
        waves, src, first_applied, skipped, rel = _quest_battle(
            store, enemy_store, setup, q, ph, aoe, overcharge, extra
        )
        if src:
            view["关卡"]["敌人数据"] = src
        progress_notes += rel
        view["逐波结果"] = [
            {
                "波次": f"第 {wave} 波",
                "敌人": [_enemy_row(naming, r) for r in results],
                "本波": "一发宝具稳定清场"
                if cleared
                else ("单体宝具只计算血量最高的敌人" if not aoe else "不能保证一发清场"),
            }
            for wave, results, cleared in waves
        ]
        if pg and defeated is None:
            compare = []
            for n in (0, 4, 7):
                w, *_ = _quest_battle(
                    store, enemy_store, setup, q, ph, aoe, overcharge, progress_entries(pg[2], pg[0], n)
                )
                boss = max((r for _w, rs, _c in w for r in rs), key=lambda r: r.enemy.hp[0] if r.enemy.hp else 0)
                compare.append({"已击破": f"{n} 柱", "伤害": f"{boss.low:,} ~ {boss.high:,}", "结论": boss.verdict})
            view["击破进度对比"] = compare
    else:
        group = None
        enemy = NEUTRAL
        if enemy_class:
            key = _reverse(naming.class_name, enemy_class, {e.class_name for e in store.entities.values()})
            if key is None:
                raise NotFound(f"没有找到职阶「{enemy_class}」")
            enemy = EnemyTarget(f"{enemy_class}敌人（无特性、属性无克制）", key, "", frozenset())
        r = np_damage(store, setup, [enemy], overcharge=overcharge)[0]
        first_applied = r.applied
        skipped.update(r.skipped)
        view["对象"] = enemy.name
        view["伤害"] = f"{r.low:,} ~ {r.high:,}（平均 {r.avg:,}）"
    if group:
        from server.gamedata import progress

        n = defeated if defeated is not None else 0
        progress_notes.append(
            f"每击破一根柱子，其余决断战敌人开场被施加「空想别离」（特殊耐性下降，3 柱起另有对全体宝具防御力下降）；"
            f"来源：{progress.source(group)}"
        )
        progress_notes += progress.rule_notes(group, n)
        if n < 4:
            progress_notes.append(
                "敌方机关（如开场吸取 NP、防御类 BUFF）未计入伤害；" + "；".join(progress.pending_rules(group, n))
            )
        progress_notes.append("追忆战（常驻复刻，难度 ζ→α 固定）不受击破进度影响")
    view["计入的增益"] = first_applied or ["无"]
    if skipped:
        view["未计入"] = sorted(skipped)
    notes = [
        f"主力按{f' {level} 级' if level else '自然满级'}、芙芙 +{fou_value}、技能 {skill_level} 级计算；礼装满破满级",
        "前排全部技能都已放出，可选单体效果给主力" + ("；魔术礼装除换人外的技能都已使用" if mc else "；未指定魔术礼装"),
        "伤害区间来自随机数 0.9 ~ 1.099；「稳定击破」指最低伤害也能打穿",
    ]
    if quest:
        notes.append("每一波都按首回合放完技能后的状态计算，未考虑技能持续回合、冷却和 NP 是否够开宝具")
        notes.append("未计入敌方被动与敌人的减伤状态；关卡场地效果只计入开场无条件生效的部分")
    notes += progress_notes + option_notes + setup.notes
    view["说明"] = notes
    return view
