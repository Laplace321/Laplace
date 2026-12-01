"""L4 工具：实体解析、实体详情投影（get_entity）、属性筛选（filter_entities）、跨区服实装（region_presence）。

输出是给大模型、卡片、计算器共用的唯一投影：
- 全中文键与值（AGENTS.md §9），不含任何内部 ID、英文枚举或英文技能名
- 默认满级（技能 Lv.10、宝具 NP1 / OC1、强化后、满破 / 满灵基）并在「条件」中写明（ADR-035）
- 效果按 L3 归并为陈述：修饰属性并入主效果、细分取代上级、特性按命名规则成文
L4 只做投影，不修正下层语义（AGENTS.md §17）：发现错误应回到 L2 / L3 修复。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from server.gamedata.catalog import EffectCatalog
from server.gamedata.model import Entity, EntityDetail, FuncFact, SkillVariant
from server.gamedata.naming import Naming
from server.gamedata.query import (
    NotFound,
    QueryError,
    VariantMode,
    _selected_variants,
    select_np_variants,
)
from server.gamedata.store import FactStore, normalize_alias

CARD_LETTER = {"1": "A", "2": "B", "3": "Q", "4": "E"}
STRENGTHENED = 99  # Atlas strengthStatus：强化后版本


# ── 实体解析 ─────────────────────────────────────────────────


def entity_label(entity: Entity, naming: Naming | None = None) -> str:
    """带区分信息的中文标签：从者附职阶（同名从者不同职阶时必须可区分），礼装注明类型。"""
    name = entity.name_cn or entity.name or "暂无中文名"
    if entity.kind == "ce":
        return f"{name}（概念礼装）"
    cls = naming.class_name(entity.class_name) if naming else None
    return f"{name}（{cls or '从者'}）"


def resolve_entity(
    store: FactStore, query: str | int, *, kind: str | None = None, naming: Naming | None = None
) -> Entity:
    """按 ID、图鉴编号（需 kind）、中文名、原名或社区昵称解析实体；多个候选抛 AmbiguousQuery。"""
    entities = [e for e in store.entities.values() if kind is None or e.kind == kind]
    if isinstance(query, int) or str(query).isdigit():
        number = int(query)
        hits = [e for e in entities if e.id == number] or [e for e in entities if e.collection_no == number]
    else:
        text = str(query).strip()
        key = normalize_alias(text)  # 全半角、括号、空格不影响匹配：「BB 迪拜」「贞德Alter」「坂田金时(狂阶)」
        labelled = [e for e in entities if normalize_alias(entity_label(e, naming)) == key]
        if labelled:  # 澄清候选的完整标签（如「女王梅芙（骑阶）」）可直接回传
            return _single(labelled, query, naming)
        hits = [e for e in entities if key in (normalize_alias(e.name_cn or ""), normalize_alias(e.name or ""))]
        if not hits:
            # 昵称与名称片段都算候选：「梅芙」既是诺克娜蕾的昵称，也是两位「女王梅芙」名字的一部分，须追问而非任取其一
            by_alias = [e for e in store.entities_by_alias(text) if kind is None or e.kind == kind]
            partial = [e for e in entities if len(key) >= 2 and key in normalize_alias(e.name_cn or "")]
            hits = list({e.id: e for e in [*by_alias, *partial]}.values())
        if not hits and naming is not None:
            hits = _by_class_phrase(store, text, entities, naming, kind)
        if not hits:
            raise NotFound(f"没有找到「{query}」", _suggest(store, text, entities, naming))
    return _single(hits, query, naming)


def _by_class_phrase(
    store: FactStore, text: str, entities: list[Entity], naming: Naming, kind: str | None
) -> list[Entity]:
    """「术阶斯卡蒂」「斯卡蒂术阶」「术斯卡蒂」「Ruler贞德」：职阶词 + 名字 → 该职阶下按名字解析的候选。

    职阶词含中文名与英文原始键；英文按归一后的文本匹配（大小写、空格不敏感，「Moon Cancer」同「mooncancer」）。
    """
    folded = normalize_alias(text)
    for key in sorted({e.class_name for e in entities if e.class_name}):
        cls = naming.class_name(key)
        if not cls:
            continue
        base = cls.split("(")[0].split("（")[0]
        words = [(w, text) for w in dict.fromkeys((cls, base, base.rstrip("阶"))) if w]
        words.append((normalize_alias(key), folded))
        for word, source in words:
            if len(source) <= len(word):
                continue
            head, tail = source.lower().startswith(word), source.lower().endswith(word)
            rest = source[len(word) :] if head else source[: -len(word)] if tail else None
            rest = rest.strip("·（）() ") if rest else None
            if not rest or len(rest) < 2:
                continue
            same_class = [e for e in entities if e.class_name == key]
            rkey = normalize_alias(rest)
            hits = [e for e in same_class if rkey in (normalize_alias(e.name_cn or ""), normalize_alias(e.name or ""))]
            if not hits:
                alias_ids = {e.id for e in store.entities_by_alias(rest)}
                hits = [e for e in same_class if e.id in alias_ids or rkey in normalize_alias(e.name_cn or "")]
            if hits:
                return hits
    return []


def _suggest(store: FactStore, text: str, entities: list[Entity], naming: Naming | None, limit: int = 5) -> list[str]:
    """相近的真实名称（中文名或昵称，按相似度），用于「没有找到」时请玩家确认。"""
    import difflib

    allowed = {e.id: e for e in entities}
    names: dict[str, int] = {}
    for e in entities:
        if e.name_cn:
            names.setdefault(e.name_cn, e.id)
    for alias, entity_id in store._conn.execute("SELECT alias, entity_id FROM entity_alias"):
        if entity_id in allowed:
            names.setdefault(alias, entity_id)
    chars = set(text)
    scored = sorted(
        ((difflib.SequenceMatcher(None, text, n).ratio() + len(chars & set(n)) / max(len(chars), 1), n) for n in names),
        reverse=True,
    )
    labels: list[str] = []
    for score, name in scored:
        if score < 0.8:
            break
        label = entity_label(allowed[names[name]], naming)
        if label not in labels:
            labels.append(label)
        if len(labels) >= limit:
            break
    return labels


def _single(hits: list[Entity], query: str | int, naming: Naming | None) -> Entity:
    if not hits:
        raise QueryError(f"没有找到「{query}」")
    if len(hits) > 1:
        from server.gamedata.query import choose_candidate

        candidates = [(str(e.id), entity_label(e, naming)) for e in hits[:10]]
        key = choose_candidate(f"entity:{hits[0].kind}", str(query), f"「{query}」对应多个对象", candidates)
        return next(e for e in hits if str(e.id) == key)
    return hits[0]


def _kind_label(entity: Entity) -> str:
    return "概念礼装" if entity.kind == "ce" else "从者"


# ── 数值与效果陈述 ───────────────────────────────────────────


def _fmt(value: float | None, unit: str | None) -> str | None:
    if value is None:
        return None
    text = f"{value:g}"
    return {"percent": f"{text}%", "count": f"{text}个", "hp": text, "raw": text}.get(unit or "raw", text)


def _render_name(catalog: EffectCatalog, naming: Naming, key: str, fact: FuncFact) -> str:
    eff = catalog.effects[key]
    if eff.name_template:
        name = eff.name_template
        if "{trait_vals}" in name:
            name = name.replace("{trait_vals}", naming.traits(fact.trait_vals) if fact.trait_vals else "")
        if "{ck_op}" in name:
            ck = fact.buff.ck_op if fact.buff else ()
            name = name.replace("{ck_op}", naming.traits(ck) if ck else "特定对象")
        if "{ck_self}" in name:
            ck = fact.buff.ck_self if fact.buff else ()
            name = name.replace("{ck_self}", naming.traits(ck) if ck else "")
        return name if name.strip() else (eff.display_name or eff.name_zh)
    return eff.display_name or eff.name_zh


def _range_text(catalog: EffectCatalog, key: str, fact: FuncFact) -> str | None:
    """成长说明：技能 Lv.1→Lv.10；宝具 NP1→NP5 与 OC1→OC5（数值有变化时才给出）。"""
    unit = catalog.value_unit(key, fact)
    if fact.source == "np":
        parts = []
        lo, hi = catalog.value_of(key, fact, np_level=1), catalog.value_of(key, fact, np_level=5)
        if lo is not None and hi is not None and lo != hi:
            parts.append(f"宝具等级1 {_fmt(lo, unit)} → 宝具等级5 {_fmt(hi, unit)}")
        lo, hi = catalog.value_of(key, fact, overcharge=1), catalog.value_of(key, fact, overcharge=5)
        if lo is not None and hi is not None and lo != hi:
            parts.append(f"充能100% {_fmt(lo, unit)} → 充能500% {_fmt(hi, unit)}")
        return "；".join(parts) or None
    if fact.source == "active":
        lo, hi = catalog.value_of(key, fact, level=1), catalog.value_of(key, fact, level=10)
        if lo is not None and hi is not None and lo != hi:
            return f"1级 {_fmt(lo, unit)} → 10级 {_fmt(hi, unit)}"
    return None


def target_filter_text(naming: Naming, functvals: tuple[int, ...]) -> str:
    """作用对象特性筛选的中文：多个特性满足其一即可（如 [女性, 其他性别]），用「或」连接。"""
    return "或".join(dict.fromkeys(naming.trait(t) or "特殊特性" for t in functvals))


def _plain_trait(name: str | None) -> str:
    """「属性:秩序」「性别:女性」→「秩序」「女性」（组合条件里前缀只会让句子难读）。"""
    return (name or "特殊特性").split(":", 1)[-1]


def target_condition_text(naming: Naming, functvals: tuple[int, ...], groups: tuple[tuple[int, ...], ...]) -> str:
    """作用对象条件的中文：functvals 满足其一用「或」；groups 内须同时具有用「且」（如「秩序且善」），组间用「或」。"""
    parts = []
    if functvals:
        parts.append(target_filter_text(naming, functvals))
    for g in groups:
        parts.append("且".join(dict.fromkeys(_plain_trait(naming.trait(t)) for t in g)))
    return "或".join(dict.fromkeys(parts))


def describe_fact(
    catalog: EffectCatalog,
    naming: Naming,
    fact: FuncFact,
    tags: frozenset[str],
    *,
    level: int,
    np_level: int,
    overcharge: int,
) -> list[dict]:
    """把一个函数事实渲染为若干条中文效果陈述。"""
    if not fact.player_visible or not tags:
        return []
    lv = {"level": level, "np_level": np_level, "overcharge": overcharge}
    lines = []
    for primary, attrs in catalog.statements(tags):
        if catalog.effects[primary].value_kind == "reference":
            # 触发时机不是效果：其子技能效果已单独成行并带「触发」说明（ADR-035）
            continue
        name = _render_name(catalog, naming, primary, fact)
        prefix = "".join(catalog.effects[a].display_prefix for a in attrs if catalog.effects[a].display_prefix)
        extras = []
        for attr in attrs:
            value = catalog.value_of(attr, fact, **lv)
            if value is None:
                continue
            target_trait = fact.field_at("Target", **lv)
            subject = naming.trait(target_trait) if target_trait else None
            label = f"对{subject}特攻" if subject else catalog.effects[attr].name_zh
            extras.append(f"{label} {_fmt(value, catalog.value_unit(attr, fact))}")
        line: dict = {"效果": prefix + name}
        value = catalog.value_of(primary, fact, **lv)
        if value is not None:
            line["数值"] = _fmt(value, catalog.value_unit(primary, fact))
        growth = _range_text(catalog, primary, fact)
        if growth:
            line["成长"] = growth
        if extras:
            line["附加"] = "；".join(extras)
        line["对象"] = naming.target(fact.target.raw) or "特定对象"
        if fact.functvals or fact.target_groups:  # 作用对象的特性筛选（如「仅男性队友」）不能丢（ADR-037 第七节）
            line["限定"] = f"仅对{target_condition_text(naming, fact.functvals, fact.target_groups)}生效"
        if fact.func_type == "servantFriendshipUp":  # 羁绊类：固定加点没有「RateCount」，数值单独取
            add = fact.field_at("AddCount", **lv)
            if add and "数值" not in line:
                line["数值"] = f"+{add} 点"
            elif "数值" in line:
                line["数值"] = "+" + line["数值"]
        rate = fact.field_at("Rate", **lv)
        if rate is not None and 0 < rate < 1000:
            line["成功率"] = f"{rate / 10:g}%"
        turns, count = fact.turn_at(**lv), fact.count_at(**lv)
        if turns and turns > 0:
            line["持续"] = f"{turns}回合"
        if count and count > 0:
            line["次数"] = f"{count}次"
        if fact.trigger:
            timing = naming.trigger(fact.trigger.buff_type) or "满足条件时发动"
            window = fact.trigger_window_at(**lv)
            line["触发"] = f"{timing}（{window}回合内）" if window and window > 0 else timing
        lines.append(line)
    return lines


# ── 实体详情 ────────────────────────────────────────────────


def _skill_name(v: SkillVariant) -> str:
    return v.name_cn or v.name or "暂无中文名"


def _version_note(v: SkillVariant, siblings: list[SkillVariant]) -> str | None:
    others = [s for s in siblings if s.id != v.id]
    if v.source == "equip":  # 礼装的版本差异是满破，不是技能强化
        if not others:
            return None
        return "满破版本；另有未满破版本" if v.cond_limit_count >= 4 else "未满破版本；另有满破版本"
    if v.strength_status == STRENGTHENED or v.cond_quest_id:
        note = "强化后（需完成强化关卡）"
    else:
        note = None
    if others and any(s.priority < v.priority for s in others):
        note = (note or "当前版本") + "；另有强化前版本"
    return note


def _traits_block(naming: Naming, detail: EntityDetail | None) -> dict:
    if detail is None:
        return {}
    named = [n for n in (naming.trait(t) for t in detail.traits) if n]
    block: dict = {"常驻特性": list(dict.fromkeys(named))}
    hidden = len(detail.traits) - len(named)
    if hidden:
        block["其他特性"] = f"另有{hidden}个未收录中文名的内部特性"
    conditional = []
    for add in detail.trait_adds:
        names = [n for n in (naming.trait(t) for t in add.traits) if n]
        if add.event_id:
            when = "特定活动期间"
        elif add.limit_count >= 0:
            when = f"灵基第{add.limit_count}阶段时"
        else:
            when = "满足条件时"
        if add.cond_type == "questClear":
            when += "，通关指定关卡后"
        conditional.append({"特性": "、".join(names) or "特殊特性", "条件": when})
    if conditional:
        block["条件特性"] = conditional
    return block


def get_entity(
    store: FactStore,
    catalog: EffectCatalog,
    naming: Naming,
    query: str | int,
    *,
    kind: str | None = None,
    level: int = 10,
    np_level: int = 1,
    overcharge: int = 1,
    variant: VariantMode = "latest",
    limit_count: int | None = None,
    sections: tuple[str, ...] = ("基础", "技能", "宝具", "职阶技能", "附加技能"),
) -> dict:
    """实体详情投影。默认满级并在「条件」中写明；sections 可只取部分以控制篇幅。"""
    if not (1 <= level <= 10 and 1 <= np_level <= 5 and 1 <= overcharge <= 5):
        raise QueryError("等级参数越界：技能 1–10，宝具等级与 OC 1–5")
    entity = resolve_entity(store, query, kind=kind, naming=naming)
    detail = store.detail(entity.id)
    snap = store.snapshot()
    allowed = _selected_variants(store, variant, limit_count)
    variants = [
        v for key, v in store.variants.items() if v.entity_id == entity.id and v.source != "np" and key in allowed
    ]
    np_forms = (
        select_np_variants(store, entity.id, variant, limit_count, historical_keys=allowed)
        if "宝具" in sections
        else ()
    )
    playable_np_ids = {v.id for v in select_np_variants(store, entity.id)} if np_forms else set()
    variants.extend(np_forms)
    all_variants: dict[tuple[str, int], list[SkillVariant]] = defaultdict(list)
    for v in store.variants.values():
        if v.entity_id == entity.id:
            all_variants[(v.source, v.num)].append(v)
    facts_by_owner: dict[tuple[str, int], list[tuple[FuncFact, frozenset[str]]]] = defaultdict(list)
    for fact, tags in store.facts_of_entity(entity.id):
        if variant != "latest" or fact.source != "np":
            facts_by_owner[(fact.source, fact.owner_id)].append((fact, tags))
    if np_forms and variant == "latest":
        for fact, tags in store.query_np_facts(entity.id):
            facts_by_owner[(fact.source, fact.owner_id)].append((fact, tags))
    lv = {"level": level, "np_level": np_level, "overcharge": overcharge}

    def effects_of(v: SkillVariant) -> list[dict]:
        lines: list[dict] = []
        for fact, tags in facts_by_owner.get((v.source, v.id), []):
            lines.extend(describe_fact(catalog, naming, fact, tags, **lv))
        return lines

    view: dict = {"名称": entity.name_cn or entity.name or "暂无中文名", "类型": _kind_label(entity)}
    nicknames = store.aliases(entity.id)
    if nicknames:
        view["昵称"] = nicknames[:10]
    if "基础" in sections:
        base: dict = {"稀有度": f"{entity.rarity}星", "图鉴编号": entity.collection_no}
        if entity.kind == "servant":
            base["职阶"] = naming.class_name(entity.class_name) or "特殊职阶"
        if detail is not None:
            base["满级ATK"], base["满级HP"] = detail.atk_max, detail.hp_max
            if entity.kind == "servant":
                base["配卡"] = "".join(CARD_LETTER.get(c, "") for c in detail.cards)
                base["属性"] = naming.enum("attribute", detail.attribute) or "未知"
                base["性别"] = naming.enum("gender", detail.gender) or "未知"
                base["产星率"] = f"{detail.star_gen / 10:g}%"
                base["被即死率"] = f"{detail.instant_death_chance / 10:g}%"
                base.update(_traits_block(naming, detail))
        view["基础"] = base
    groups = {
        "技能": "active",
        "宝具": "np",
        "职阶技能": "passive",
        "附加技能": "append",
        "礼装效果": "equip",
    }
    for title, source in groups.items():
        if title not in sections and not (title == "礼装效果" and entity.kind == "ce"):
            continue
        selected = sorted((v for v in variants if v.source == source), key=lambda v: (v.num, -v.priority))
        if not selected:
            continue
        blocks = []
        for v in selected:
            block: dict = {"名称": _skill_name(v)}
            if source == "active":
                block["槽位"] = v.num
                if v.cooldown:
                    block["冷却"] = f"{v.cooldown[min(level, len(v.cooldown)) - 1]}回合"
            if source == "np":
                block["卡色"] = naming.card(v.td_card) or "未知"
                flags = [naming.enum("td_effect_flag", f) for f in v.td_effect_flags]
                block["范围"] = "、".join(f for f in flags if f) or "未知"
                if v.td_rank:
                    block["等级"] = v.td_rank
            siblings = all_variants[(v.source, v.num)]
            if source == "np":
                if variant == "latest" and is_transformed_np(store, v):
                    block["形态"] = "战斗中变身后"
                    siblings = []
                else:
                    # 同一槽位的其他可用形态不是强化前宝具，不能按优先级贴标签。
                    siblings = (
                        [s for s in siblings if s.id not in playable_np_ids]
                        if v.strength_status == STRENGTHENED
                        else []
                    )
                availability = np_availability_label(v)
                if availability:
                    block["出战形态"] = availability
            note = _version_note(v, siblings)
            if note:
                block["版本"] = note
            if source == "equip":
                block["满破"] = "是" if v.cond_limit_count >= 4 else "否"
            block["效果"] = effects_of(v)
            blocks.append(block)
        view[title] = blocks
    view["条件"] = {
        "技能等级": f"{level}级",
        "宝具": f"宝具等级{np_level}，充能{overcharge * 100}%",
        "版本": {"latest": "强化后版本", "base": "强化前版本", "all": "全部版本"}[variant],
        "灵基 / 满破": "满灵基 / 满破" if limit_count is None else f"不超过第{limit_count}阶段",
    }
    view["来源"] = {
        "数据": f"Atlas Academy {'国服' if snap.get('region') == 'CN' else '日服'}数据（版本 {snap.get('data_ver')}）",
        "中文名": "优先国服官方译名，其次 Mooncell 社区译名（CC BY-NC-SA 4.0）",
    }
    return view


# ── 属性筛选 ────────────────────────────────────────────────


NP_TARGET_WORDS = {"全体": "attackEnemyAll", "光炮": "attackEnemyAll", "单体": "attackEnemyOne", "辅助": "support"}
CARD_WORDS = {"蓝卡": "1", "arts": "1", "红卡": "2", "buster": "2", "绿卡": "3", "quick": "3"}


def np_attributes_match(form: SkillVariant, np_card: str | None, np_target: str | None) -> bool:
    card = CARD_WORDS.get((np_card or "").lower(), np_card)
    target = NP_TARGET_WORDS.get(np_target or "", np_target)
    return (not card or form.td_card == card) and (not target or target in form.td_effect_flags)


def is_transformed_np(store: FactStore, form: SkillVariant) -> bool:
    if form.np_form_availability:
        return all(a.source_entity_id != form.entity_id for a in form.np_form_availability)
    return (form.entity_id, form.source, form.id) not in store.variants


def np_availability_label(form: SkillVariant) -> str | None:
    stages = {a.initial_limit_count for a in form.np_form_availability}
    if not stages or {0, 1, 2, 3, 4} <= stages:
        return None
    normal = "、".join(str(i) for i in sorted(stages) if i <= 4)
    parts = [f"以灵基第{normal}阶段出战"] if normal else []
    if any(i > 4 for i in stages):
        parts.append("以对应灵衣出战")
    return "或".join(parts) or None


def np_form_label(form: SkillVariant, naming: Naming, *, transformed: bool) -> str:
    card = naming.card(form.td_card) or ""
    scope = "、".join(label for f in form.td_effect_flags if (label := naming.enum("td_effect_flag", f)))
    name = _skill_name(form)
    if transformed:
        name += "（变身后）"
    return "｜".join(part for part in (name, card + scope, np_availability_label(form)) if part)


def filter_entities(
    store: FactStore,
    naming: Naming,
    *,
    kind: Literal["servant", "ce"] = "servant",
    class_name: str | None = None,
    rarity: int | None = None,
    np_card: str | None = None,
    np_target: str | None = None,
    attribute: str | None = None,
    gender: str | None = None,
    traits: tuple[str | int, ...] = (),
    variant: VariantMode = "latest",
    limit_count: int | None = None,
    limit: int = 50,
) -> list[Entity]:
    """按属性筛选实体（Q3）。参数接受中文（剑阶 / 蓝卡 / 全体 / 天 / 女性 / 龙）或原始键。"""
    trait_ids = {_trait_id(naming, t) for t in traits}
    if None in trait_ids:
        missing = [t for t in traits if _trait_id(naming, t) is None]
        raise QueryError(f"不认识的特性：{'、'.join(map(str, missing))}")
    class_key = _reverse(naming.class_name, class_name, {e.class_name for e in store.entities.values()})
    attr_key = _reverse(lambda k: naming.enum("attribute", k), attribute, naming.enum_keys("attribute"))
    gender_key = _reverse(lambda k: naming.enum("gender", k), gender, naming.enum_keys("gender"))
    historical_keys = (
        _selected_variants(store, variant, limit_count) if (np_card or np_target) and variant != "latest" else None
    )
    result = []
    for e in sorted(store.entities.values(), key=lambda x: x.collection_no):
        if e.kind != kind or (rarity is not None and e.rarity != rarity):
            continue
        if class_key and e.class_name != class_key:
            continue
        detail = store.detail(e.id) if (attr_key or gender_key or trait_ids) else None
        if attr_key and (detail is None or detail.attribute != attr_key):
            continue
        if gender_key and (detail is None or detail.gender != gender_key):
            continue
        if trait_ids and (detail is None or not trait_ids <= set(detail.traits)):
            continue
        if (np_card or np_target) and not any(
            np_attributes_match(v, np_card, np_target)
            for v in select_np_variants(store, e.id, variant, limit_count, historical_keys=historical_keys)
        ):
            continue
        result.append(e)
        if len(result) >= limit:
            break
    return result


def _reverse(name_of, wanted: str | None, keys) -> str | None:
    """中文名或原始键 → 原始键；职阶等允许省略「阶」字（剑 / 剑阶）。"""
    if not wanted:
        return None
    for key in keys:
        name = name_of(key) or ""
        # 原始键大小写不敏感：玩家可能写英文职阶名（Ruler / pretender）
        if wanted.lower() == key.lower() or wanted == name or (name and name.rstrip("阶") == wanted.rstrip("阶")):
            return key
    raise QueryError(f"不认识的取值：{wanted}")


def _trait_id(naming: Naming, value: str | int) -> int | None:
    if isinstance(value, int) or str(value).isdigit():
        return int(value)
    return naming.trait_id(str(value))


# ── 跨区服 ─────────────────────────────────────────────────


def region_presence(stores: dict[str, FactStore], entity: Entity) -> dict[str, bool]:
    """按游戏 ID 判断各区服是否已实装（国服晚于日服，日服新内容在国服库中不存在）。"""
    return {region: entity.id in store.entities for region, store in stores.items()}
