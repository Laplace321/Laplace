"""数据模型全量审计：把单个案例暴露的缺陷归纳为缺陷类别，在全部事实上逐类扫描。

每项检查标注根因所在层（AGENTS.md §17）与性质：
- hard：必须为 0，出现即回归
- gap：已知缺口，计数只允许下降（棘轮基线见 tests/fixtures/gamedata_audit_baseline.json）
- review：需要人工判断的清单，不做断言

    python -m server.gamedata audit [--region JP] [--json]
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from server.gamedata.catalog import EffectCatalog
from server.gamedata.naming import Naming
from server.gamedata.store import FactStore

KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"

# 工具层输出详情所需、目前事实库应当具备的字段（表名 → 列名）
REQUIRED_DETAIL_COLUMNS = {
    "entity_detail": [
        "atk_max",
        "hp_max",
        "cards",
        "attribute",
        "traits",
        "trait_adds",
        "star_gen",
        "hits_distribution",
    ],
    "skill_variant": ["cooldown", "name_cn", "td_card", "td_np_gain", "td_distribution", "td_effect_flags"],
    "func_fact": ["turn_matrix", "count_matrix"],
}
# 不作为「效果」的函数类型：纯结构或玩家不可见的占位
NON_EFFECT_FUNC_TYPES = frozenset({"none"})


@dataclass
class Finding:
    check: str
    title: str
    layer: str
    kind: str  # hard / gap / review
    count: int
    examples: list = field(default_factory=list)


_CJK = re.compile(r"[\u4e00-\u9fff]")
_KANA = re.compile(r"[\u3040-\u30ff]")


def _has_cjk(text: str | None) -> bool:
    """含汉字且不含假名才视为中文名称。"""
    return bool(text) and bool(_CJK.search(text)) and not _KANA.search(text)


def _top(counter: Counter, n: int = 12) -> list:
    return [[list(k) if isinstance(k, tuple) else k, v] for k, v in counter.most_common(n)]


class _EmptyDetail:
    bond_growth: tuple = ()


EMPTY_DETAIL = _EmptyDetail()


def run_audit(
    store: FactStore,
    catalog: EffectCatalog,
    *,
    trait_names: dict[str, dict] | None = None,
    naming: Naming | None = None,
) -> list[Finding]:
    conn: sqlite3.Connection = store._conn  # 审计只读
    trait_names = trait_names or {}
    if naming is None:
        by_id = store.entities

        def owner(trait_id: int) -> str | None:
            entity = by_id.get(trait_id)
            return (entity.name_cn or None) if entity else None

        naming = Naming(trait_names, {}, {"trait_prefix_strip": ["buff"]}, owner)
    findings: list[Finding] = []
    facts = conn.execute(
        "SELECT f.*, group_concat(t.effect_key) AS tags FROM func_fact f "
        "LEFT JOIN effect_tag t ON t.fact_id = f.fact_id GROUP BY f.fact_id"
    ).fetchall()
    entity_kind = {e.id: e.kind for e in store.entities.values()}

    # D1 语义覆盖：玩家可见、非占位、却没有任何效果标签的函数 → 大模型和筛选都看不到（L3）
    untagged: Counter = Counter()
    for r in facts:
        if r["player_visible"] and not r["tags"] and r["func_type"] not in NON_EFFECT_FUNC_TYPES:
            untagged[(r["func_type"], r["buff_type"] or "-")] += 1
    findings.append(
        Finding("D1", "玩家可见但未被效果目录识别的函数", "L3", "gap", sum(untagged.values()), _top(untagged, 20))
    )

    # D2 同一函数的多个效果标签无法归并为一条陈述（缺少修饰 / 细分关系声明）→ 数值归属与重复表述风险（L3）
    multi: Counter = Counter()
    for r in facts:
        tags = sorted(set((r["tags"] or "").split(","))) if r["tags"] else []
        if len(tags) > 1 and len(catalog.statements(tags)) > 1:
            multi[tuple(tags)] += 1
    findings.append(
        Finding("D2", "同一函数多个效果标签未归并为一条陈述", "L3", "gap", sum(multi.values()), _top(multi, 15))
    )

    # D3 数值量级异常：百分比单位换算后超出常见范围（单位或取值字段错误的信号）（L3）
    outliers: Counter = Counter()
    examples_d3: list = []
    for r in facts:
        if not r["tags"]:
            continue
        fact_values = [v for row in json.loads(r["value_matrix"]) for v in row if isinstance(v, int)]
        if not fact_values:
            continue
        fact = _row_to_fact_cached(r)
        if not catalog.is_percent(fact):
            continue
        top_value = max(fact_values) / catalog.units.percent_base(fact)
        if top_value > 1000 or min(fact_values) < 0:
            key = (r["func_type"], r["buff_type"] or "-")
            outliers[key] += 1
            if len(examples_d3) < 8:
                examples_d3.append([r["entity_id"], r["owner_id"], key[0], key[1], top_value])
    findings.append(Finding("D3", "百分比数值超出 0–1000% 范围", "L3", "review", sum(outliers.values()), examples_d3))

    # D4 带数值却没有单位的效果：展示时只能给原始整数（L3）
    no_unit: Counter = Counter()
    for r in facts:
        if not r["tags"]:
            continue
        fact = _row_to_fact_cached(r)
        has_value = any(isinstance(v, int) and v not in (0, 1) for row in fact.values for v in row)
        if has_value and not catalog.is_percent(fact):
            for tag in r["tags"].split(","):
                if catalog.effects.get(tag) is not None and catalog.effects[tag].value_kind is None:
                    no_unit[(tag, r["func_type"], r["buff_type"] or "-")] += 1
    findings.append(
        Finding(
            "D4",
            "带数值、无百分比单位且未声明数值类型的效果",
            "L3",
            "review",
            len(no_unit),
            _top(no_unit, 25),
        )
    )

    # D5 ID 泄露风险：事实与关卡里引用的特性 ID 没有中文名（L1 数据缺口，L4 不得输出 ID）
    referenced: Counter = Counter()
    for r in facts:
        if not r["player_visible"]:
            continue
        for col in ("buff_ck_self", "buff_ck_op", "trait_vals", "functvals"):
            for tid in json.loads(r[col] or "[]"):
                referenced[abs(int(tid))] += 1  # 负数为「不具有该特性」，名称同正数
    for (vals,) in conn.execute("SELECT target_vals FROM quest_restriction WHERE type='individuality'"):
        for tid in json.loads(vals or "[]"):
            referenced[abs(int(tid))] += 1
    unnamed = Counter({tid: n for tid, n in referenced.items() if naming.trait(tid) is None})
    findings.append(Finding("D5", "被引用但没有中文名的特性 ID", "L1", "gap", len(unnamed), _top(unnamed, 20)))

    # D6 名称覆盖：实体与技能 / 宝具缺中文名（L1/L2）
    missing_entity = [[e.kind, e.collection_no, e.name] for e in store.entities.values() if not e.name_cn]
    findings.append(Finding("D6a", "实体缺中文名", "L2", "gap", len(missing_entity), missing_entity[:10]))
    ascii_skill = [
        [r["entity_id"], r["source"], r["id"], r["name"]]
        for r in conn.execute("SELECT * FROM skill_variant WHERE source IN ('active','np','passive','append')")
        if not _has_cjk(r["name_cn"] or r["name"])
    ]
    findings.append(
        Finding("D6b", "技能 / 宝具没有中文名（国服未实装或未关联）", "L2", "gap", len(ascii_skill), ascii_skill[:8])
    )

    # D7 详情字段缺失：get_entity 需要但事实库没有的列（L2）
    missing_cols = []
    for table, cols in REQUIRED_DETAIL_COLUMNS.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing_cols += [f"{table}.{c}" for c in cols if c not in have]
    findings.append(Finding("D7", "详情所需字段尚未入库", "L2", "gap", len(missing_cols), missing_cols))

    # D8 持续时间未提升为字段：Buff 类效果的回合 / 次数只在原始数值里（L2）
    buff_facts = sum(1 for r in facts if r["tags"] and r["buff_type"])
    have = {row[1] for row in conn.execute("PRAGMA table_info(func_fact)")}
    d8 = 0 if {"turn_matrix", "count_matrix"} <= have else buff_facts
    findings.append(Finding("D8", "Buff 回合 / 次数未作为事实字段", "L2", "gap", d8, []))

    # D9 版本歧义：同一槽位最高 priority 有多个版本（多宝具 / 形态），latest 会同时返回（L4 需说明）
    slots: dict = defaultdict(list)
    for v in store.variants.values():
        slots[(v.entity_id, v.source, v.num)].append(v)
    ambiguous = []
    for (eid, source, num), vs in slots.items():
        top = max(v.priority for v in vs)
        tops = [v for v in vs if v.priority == top]
        if len(tops) > 1 and entity_kind.get(eid) == "servant":
            ambiguous.append([eid, source, num, [v.id for v in tops]])
    findings.append(Finding("D9", "同槽位存在多个并列最新版本", "L4", "review", len(ambiguous), ambiguous[:10]))

    # D10 条件触发缺值：子技能等级超出范围导致某些等级值为空（L2）
    trig_none = sum(
        1
        for r in facts
        if r["trigger_buff_type"] and r["tags"] and any(v is None for row in json.loads(r["value_matrix"]) for v in row)
    )
    findings.append(Finding("D10", "条件触发效果存在缺失等级值", "L2", "review", trig_none, []))

    # D11 别名歧义：一个中文别名被多个效果声明（解析结果取决于加载顺序）（L3）
    alias_owner: dict[str, set] = defaultdict(set)
    for key, eff in catalog.effects.items():
        if eff.native:
            continue
        for alias in eff.aliases_zh:
            alias_owner[alias.strip().lower()].add(key)
    clashes = sorted(
        [a, sorted(k)]
        for a, k in alias_owner.items()
        if len(k) > 1 and a not in catalog.presets and a not in catalog.alias_resolution
    )
    findings.append(Finding("D11", "同一中文别名对应多个效果且未声明处理方式", "L3", "gap", len(clashes), clashes[:15]))

    # D12 昵称歧义：一个社区昵称对应多个实体（需澄清而不是任选）（L4/L6）
    nick = conn.execute(
        "SELECT alias, count(DISTINCT entity_id) n FROM entity_alias GROUP BY alias HAVING n > 1 ORDER BY n DESC"
    ).fetchall()
    findings.append(Finding("D12", "同一昵称对应多个实体", "L6", "review", len(nick), [[a, n] for a, n in nick[:10]]))

    # D13 关卡：编队限制类型分布与未处理类型；有阶段结构却无敌人（L2/L4）
    rtypes = Counter(t for (t,) in conn.execute("SELECT type FROM quest_restriction"))
    unnamed_rtypes = Counter(
        {t: n for t, n in rtypes.items() if Naming.load_default().enum("restriction_type", t) is None}
    )
    findings.append(
        Finding("D13a", "编队限制类型没有中文名", "L3", "gap", len(unnamed_rtypes), _top(unnamed_rtypes, 20))
    )
    empty = conn.execute(
        "SELECT count(*) FROM quest_phase p WHERE p.stage_count > 0 AND NOT EXISTS "
        "(SELECT 1 FROM enemy e WHERE e.quest_id = p.quest_id AND e.phase = p.phase)"
    ).fetchone()[0]
    findings.append(Finding("D13b", "有阶段结构但无敌人明细的关卡阶段", "L1", "review", empty, []))

    # D16 hard：占位值被当作名称（如章节名「-」）（L2）
    placeholder = conn.execute(
        "SELECT count(*) FROM quest WHERE war_name IN ('-', '－') OR name IN ('-', '－')"
    ).fetchone()[0]
    findings.append(Finding("D16", "关卡 / 章节名称为占位值", "L2", "hard", placeholder, []))

    # D17 内容域引用的道具没有名称（素材、掉落、兑换消耗）（L2）
    missing_items = conn.execute(
        "SELECT count(DISTINCT x) FROM ("
        " SELECT item_id x FROM material_need UNION ALL"
        " SELECT object_id FROM quest_drop WHERE object_type='item' UNION ALL"
        " SELECT cost_item_id FROM event_shop WHERE cost_item_id IS NOT NULL)"
        " WHERE x NOT IN (SELECT id FROM item WHERE name != '')"
    ).fetchone()[0]
    findings.append(Finding("D17", "内容域引用但无名称的道具", "L2", "gap", missing_items, []))

    # D18 道具名非中文（日服库未关联国服名）（L2）
    non_cn_items = conn.execute(
        "SELECT count(*) FROM item WHERE coalesce(name_cn, name) GLOB '*[ぁ-んァ-ヶ]*' "
        "OR (coalesce(name_cn, name) != '' AND coalesce(name_cn, name) NOT GLOB '*[一-龥]*')"
    ).fetchone()[0]
    findings.append(Finding("D18", "道具名称不是中文", "L2", "gap", non_cn_items, []))

    # D19 掉落统计里的一次性关卡（通关即关闭），推荐刷取地点时必须排除（L4 过滤，L2 提供字段）
    one_off = conn.execute(
        "SELECT count(DISTINCT d.quest_id) FROM quest_drop d JOIN quest q ON q.id = d.quest_id "
        "WHERE q.after_clear NOT IN ('repeatLast', 'repeatFirst')"
    ).fetchone()[0]
    findings.append(Finding("D19", "掉落统计中的一次性关卡（刷取推荐需排除）", "L4", "review", one_off, []))

    # D20 hard：作用对象的手写声明与 Chaldea 官方描述矛盾（如 ptOneOther 被声明为单体）（L3）
    from server.gamedata.targets import _KNOWN_TARGETS

    enum_targets = Naming.load_default().enum
    conflicts = []
    for raw, spec in _KNOWN_TARGETS.items():
        text = enum_targets("func_target_type", raw)
        if not text:
            continue
        if "全体" in text and spec.scope != "all":
            conflicts.append([raw, text, spec.scope])
        elif "单体" in text and "全体" not in text and spec.scope not in ("single", "random"):
            conflicts.append([raw, text, spec.scope])
        elif "除自身" in text and spec.includes_self:
            conflicts.append([raw, text, "includes_self"])
        elif text == "自身" and spec.scope != "self":
            conflicts.append([raw, text, spec.scope])
    findings.append(Finding("D20", "作用对象声明与 Chaldea 描述矛盾", "L3", "hard", len(conflicts), conflicts))

    # D14 hard：作用对象未声明、效果目录无法匹配、子技能缺失新增 → 必须为 0（由构建诊断同步检查）
    stats = store.snapshot().get("built_stats", {})
    findings.append(
        Finding(
            "D14",
            "未声明的作用对象",
            "L3",
            "hard",
            sum(stats.get("unknown_targets", {}).values()),
            list(stats.get("unknown_targets", {}).items()),
        )
    )
    findings.append(
        Finding(
            "D15",
            "效果目录中无法匹配任何函数的效果",
            "L3",
            "hard",
            len(stats.get("unmatchable_effects", [])),
            stats.get("unmatchable_effects", []),
        )
    )

    # D21 hard：计算层所需的常量与关系表缺失（R6.0；缺失时计算器无法给出可信结果）（L1）
    required = {
        "羁绊倍率上限": store.constant("MAX_FRIEND_SHIP_UP_RATIO"),
        "御主 COST 上限": store.max_user_cost(),
        "职阶攻击补正": store.class_attack_rate("saber"),
        "职阶克制": store.class_relation("saber", "lancer"),
        "属性克制": store.attribute_relation("human", "sky"),
    }
    missing = [name for name, value in required.items() if value is None]
    findings.append(Finding("D21", "计算所需常量或关系表缺失", "L1", "hard", len(missing), missing))

    # D22 gap：从者缺羁绊曲线（羁绊计算无法给出所需场次）（L2）
    no_curve = [
        [e.collection_no, e.name]
        for e in store.entities.values()
        if e.kind == "servant" and e.collection_no > 0 and not (store.detail(e.id) or EMPTY_DETAIL).bond_growth
    ]
    findings.append(Finding("D22", "从者缺羁绊曲线", "L2", "gap", len(no_curve), no_curve[:10]))

    # D23 review：有敌人明细的阶段基础羁绊为 0（多为剧情 / 活动特殊关，羁绊计算会明确提示）（L1）
    zero_bond = [
        [qid, ph]
        for qid, ph in conn.execute("SELECT quest_id, phase FROM quest_phase WHERE stage_count > 0 AND bond = 0")
    ]
    findings.append(Finding("D23", "有明细的关卡阶段基础羁绊为 0", "L1", "review", len(zero_bond), zero_bond[:10]))
    return findings


_FACT_CACHE: dict[int, object] = {}


def _row_to_fact_cached(r):
    from server.gamedata.store import _row_to_fact

    fid = r["fact_id"]
    if fid not in _FACT_CACHE:
        _FACT_CACHE[fid] = _row_to_fact(r)
    return _FACT_CACHE[fid]


def load_trait_names() -> dict[str, dict]:
    path = KNOWLEDGE_DIR / "mappings.json"
    return json.loads(path.read_text(encoding="utf-8")).get("traits", {}) if path.exists() else {}


def findings_to_dict(findings: list[Finding]) -> list[dict]:
    return [asdict(f) for f in findings]
