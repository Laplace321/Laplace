"""R5.5 查询中间语言（ADR-037）：校验、编译、执行、澄清、暂不支持、无内部术语泄露。

场景 × 缺陷：
- 正例：受益者说法 → 内部键的确定性映射；AND / OR / 排除；按数值排序；作用对象特性筛选写进依据
- 反例：一词多义时任取其一；IR 中出现内部枚举；关系型问题被静默当成普通查询；校验错误是英文
"""

from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest

from server.gamedata.catalog import EffectCatalog, ValueUnits
from server.gamedata.ingest import ingest_servants, trait_ids
from server.gamedata.ir import Query, parse_query, query_json_schema
from server.gamedata.ir_exec import BoolNode, EffectNode, QueryContext, compile_clause, run
from server.gamedata.naming import Naming
from server.gamedata.query import find_entities
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store

SCHEMA = {
    "triggerBuffTypes": [],
    "effects": [
        {"name": "gainNp", "funcTypes": ["gainNp"], "buffTypes": [], "aliases_zh": ["NP增加", "充能"]},
        {"name": "upAtk", "funcTypes": [], "buffTypes": ["upAtk"], "aliases_zh": ["攻击力提升", "产星"]},
        {"name": "upStarweight", "funcTypes": [], "buffTypes": ["upStarweight"], "aliases_zh": ["集星", "产星"]},
    ],
}
SEMANTICS = {"alias_resolution": {"产星": "clarify"}}
UNITS = {
    "funcTypePercentBase": {"gainNp": 100},
    "buffTypePercentBase": {"upAtk": 10, "upStarweight": 10},
    "buffActionPercentBase": {},
}
PRESETS = {"自充": {"effect": "gainNp", "beneficiary": "self", "aggregate": "sum", "kind": "servant"}}
ENUMS = {
    "func_target_type": {"self": "自身", "ptOther": "除自身外的己方全体", "ptAll": "己方全体", "ptOne": "己方单体"},
    "td_effect_flag": {"attackEnemyAll": "全体"},
    "gender": {"male": "男性", "female": "女性"},
    "attribute": {"earth": "地", "human": "人"},
}
TRAITS = {"1": {"CN": "男性"}, "2": {"CN": "女性"}}


def _sv(values, **extra):
    return [{"Rate": 1000, "Value": v, **extra} for v in values]


def _grow(lo, hi):
    """技能 1–10 级数值：1 级 lo、10 级 hi（中间线性，满级跳升与游戏一致）。"""
    return [lo + (hi - lo) * i // 10 for i in range(9)] + [hi]


def _f(ft, target, svals, buff=None, **extra):
    return {
        "funcId": 1,
        "funcType": ft,
        "funcTargetType": target,
        "funcTargetTeam": "playerAndEnemy",
        "buffs": [buff] if buff else [],
        "svals": svals,
        **extra,
    }


def _servant(sid, no, cls, gender, traits, skills, np_card="2"):
    return {
        "id": sid,
        "collectionNo": no,
        "type": "normal",
        "name": f"S{sid}",
        "className": cls,
        "rarity": 5,
        "atkMax": 10000,
        "hpMax": 10000,
        "cards": ["1", "1", "2", "2", "3"],
        "attribute": "earth",
        "gender": gender,
        "traits": [{"id": t} for t in traits],
        "skills": [
            {"id": sid * 10 + i, "num": i, "priority": 1, "name": f"K{i}", "functions": fns}
            for i, fns in enumerate(skills, 1)
        ],
        "noblePhantasms": [
            {
                "id": sid * 10 + 9,
                "num": 1,
                "priority": 1,
                "name": "N",
                "card": np_card,
                "effectFlags": ["attackEnemyAll"],
                "functions": [],
            }
        ],
        "classPassive": [],
        "appendPassive": [],
    }


ATK = {"id": 1, "type": "upAtk"}
# 梅芙式：其他队友加攻，仅男性
MEDB = _servant(
    1,
    99,
    "rider",
    "female",
    [2],
    [
        [_f("addStateShort", "ptOther", _sv(_grow(100, 200), Turn=3), ATK, functvals=[{"id": 1}])],
        [_f("gainNp", "self", _sv(_grow(2000, 3000)))],
    ],
)
MURAMASA = _servant(2, 302, "saber", "male", [1], [[_f("gainNp", "self", _sv(_grow(3000, 5000)))]])
SUPPORT = _servant(
    3,
    150,
    "caster",
    "female",
    [2],
    [
        [_f("addStateShort", "ptAll", _sv(_grow(100, 200), Turn=3), ATK)],
        [_f("gainNp", "ptOne", _sv(_grow(3000, 5000)))],
    ],
    np_card="1",
)
ALTER = {**MURAMASA, "id": 4, "collectionNo": 400, "className": "lancer"}  # 同名不同职阶
CN = {1: "女王梅芙", 2: "千子村正", 3: "梅林", 4: "千子村正"}
INTERNAL = re.compile(r"\b(ptOne|ptOther|ptAll|partyOther|party|self|other_ally|all_allies|gainNp|upAtk|servant)\b")


def _catalog():
    return EffectCatalog.build(SCHEMA, SCHEMA["effects"], ValueUnits.load(UNITS, {}), PRESETS, SEMANTICS, ENUMS)


def make_ir_context(tmp_path) -> QueryContext:
    """小型国服事实库 + 效果目录（也供 L6 查询链路测试复用）。"""
    data = ingest_servants([MEDB, MURAMASA, SUPPORT, ALTER], cn_names_by_id=CN)
    data.variants[:] = [replace(v, name_cn=f"技能{v.num}号") for v in data.variants]
    path = tmp_path / "cn.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}))
    store = FactStore(path)
    naming = Naming(
        TRAITS, ENUMS, {"class_name": {"saber": "剑阶", "rider": "骑阶", "caster": "术阶", "lancer": "枪阶"}}
    )
    return QueryContext({"CN": store}, _catalog(), namings={"CN": naming})


@pytest.fixture
def ctx(tmp_path):
    context = make_ir_context(tmp_path)
    yield context
    context.stores["CN"].close()


@pytest.fixture
def np_ctx(tmp_path):
    def charge(value):
        return _f("gainNp", "ptAll", _sv([100 * value] * 5))

    attack = _f("addStateShort", "ptAll", _sv([200] * 5), ATK)
    transform = _f("transformServant", "self", _sv([14] * 5, UseUserSpecifiedLimitCount=1))

    def np(n, card, scope, *functions, **extra):
        return {
            "id": n,
            "num": 1,
            "priority": 1,
            "card": card,
            "effectFlags": [scope],
            "name": f"N{n}",
            "functions": list(functions),
            **extra,
        }

    early = _servant(10, 10, "caster", "female", [2], [])
    early["noblePhantasms"] = [np(101, "1", "support", charge(5), attack)]
    dual = _servant(11, 11, "saber", "female", [2], [[charge(20)]])
    dual["noblePhantasms"] = [
        np(111, "3", "support", charge(90)),  # 已被强化替代，任何默认筛选都不得使用
        np(112, "2", "attackEnemyAll", charge(30), priority=2, strengthStatus=99, script={"tdTypeChangeIDs": [113]}),
        np(113, "1", "support", charge(15), attack, num=2),
    ]
    pure = _servant(12, 12, "saber", "male", [1], [])
    pure["noblePhantasms"] = [np(121, "2", "attackEnemyAll", charge(10))]
    base = _servant(13, 13, "caster", "female", [2], [])
    base["limits"] = [{"limitCount": 0}, {"limitCount": 3}]
    base["skills"] = [
        {
            "id": 131,
            "num": 1,
            "priority": 1,
            "functions": [transform],
            "releaseConditions": [{"condType": "svtLimit", "condTargetId": 13, "condNum": 3}],
        }
    ]
    transformed = _servant(14, 0, "caster", "female", [2], [])
    transformed["noblePhantasms"] = [np(141, "1", "attackEnemyOne", charge(50), attack)]
    data = ingest_servants(
        [early, dual, pure, base, transformed], cn_names_by_id={10: "低序号", 11: "双宝具", 12: "纯输出", 13: "可变身"}
    )
    names = {101: "辅助一", 111: "强化前", 112: "输出形态", 113: "辅助形态", 121: "输出一", 141: "变身宝具"}
    for variants in (data.variants, data.query_np_variants):
        variants[:] = [replace(v, name_cn=names.get(v.id)) for v in variants]
    path = tmp_path / "np.sqlite"
    catalog = _catalog()
    build_store(path, data, catalog, SnapshotMeta("CN", "t", "h", 1, "now", {}))
    store = FactStore(path)
    naming = Naming(
        TRAITS,
        {**ENUMS, "td_effect_flag": {**ENUMS["td_effect_flag"], "support": "辅助", "attackEnemyOne": "单体"}},
        {"class_name": {"saber": "剑阶", "caster": "术阶"}, "card": {"1": "蓝卡", "2": "红卡"}},
    )
    try:
        yield QueryContext({"CN": store}, catalog, namings={"CN": naming})
    finally:
        store.close()


def _np_list(ctx, clause, **extra):
    return run({"对象": "从者", "意图": "列表", "条件": clause, **extra}, ctx)


def test_np_attribute_match_and_named_check_look_at_same_form(np_ctx):
    out = _np_list(np_ctx, {"属性": {"宝具范围": "辅助"}}, 核对从者="双宝具", 数量=1)
    assert _names(out) == ["低序号（术阶）"] and out.body["总数"] == 2
    check = out.body["点名核对"]
    assert check["符合条件"] == "是" and "辅助形态" in check["命中的宝具"][0]
    assert "定位" not in check and "宝具" not in check
    no = _np_list(np_ctx, {"属性": {"宝具范围": "辅助", "宝具卡色": "红卡"}}, 核对从者="双宝具")
    assert no.body["总数"] == 0 and no.body["点名核对"]["符合条件"] == "否"
    assert _np_list(np_ctx, {"属性": {"宝具卡色": "绿卡"}}).body["总数"] == 0


def test_switchable_np_count_uses_available_forms_not_effects_or_old_versions(np_ctx):
    condition = {"属性": {"最少可切换宝具数": 2}}
    out = _np_list(np_ctx, condition)
    assert _names(out) == ["双宝具（剑阶）"]
    assert len(out.body["结果"][0]["命中的宝具"]) == 2
    assert "强化前" not in str(out.body)
    assert _names(_np_list(np_ctx, {"属性": {"最少可切换宝具数": 3}})) == []
    assert _names(_np_list(np_ctx, {"属性": {"最少可切换宝具数": 2, "宝具范围": "辅助"}})) == []


def test_same_np_joins_effects_by_variant_not_servant(np_ctx):
    charge = {"名称": "NP增加", "最小值": 25}
    atk = {"名称": "攻击力提升", "最小值": 20}
    same = {"同一宝具": {"效果": [charge, atk]}}
    out = _np_list(np_ctx, same)
    assert _names(out) == ["可变身（术阶）"]  # 双宝具的增伤与 25% 充能不在同一宝具上
    out = _np_list(np_ctx, {"同一宝具": {"宝具范围": "辅助", "效果": [charge, atk]}})
    assert _names(out) == []
    separate = {
        "全部满足": [
            {"同一宝具": {"宝具范围": "全体", "效果": [charge]}},
            {"同一宝具": {"宝具范围": "辅助", "效果": [atk]}},
        ]
    }
    out = _np_list(np_ctx, separate, 排序={"按": "效果数值"})
    assert _names(out) == ["双宝具（剑阶）"]
    [row] = out.body["结果"]
    assert row["数值"] == "30%"
    assert len(row["命中的宝具"]) == 2
    assert any("输出形态" in line and "NP增加 30%" in line for line in row["依据"])
    assert any("辅助形态" in line and "攻击力提升 20%" in line for line in row["依据"])
    invalid = _np_list(np_ctx, {"同一宝具": {"效果": [{**atk, "来源": ["技能"]}]}})
    assert invalid.status == "无法执行"


def test_np_only_and_mixed_effects_exclude_superseded_forms(np_ctx):
    store, catalog = np_ctx.stores["CN"], np_ctx.catalog
    assert not find_entities(store, catalog, "NP增加", sources=("np",), min_value=90)
    assert not find_entities(store, catalog, "NP增加", sources=("active", "np"), min_value=60, aggregate="sum")
    mixed = next(
        m
        for m in find_entities(store, catalog, "NP增加", sources=("active", "np"), min_value=50, aggregate="sum")
        if m.entity.id == 11
    )
    assert mixed.score == 50 and {(e.source, e.skill_id) for e in mixed.evidence} == {("np", 112), ("active", 111)}
    [active] = find_entities(store, catalog, "NP增加", sources=("active",))
    assert active.score == 20 and not active.np_matches
    [old] = find_entities(store, catalog, "NP增加", sources=("np",), min_value=90, variant="base")
    assert old.entity.id == 11


def test_transformed_np_detail_and_initial_ascension(np_ctx):
    q = {"对象": "从者", "意图": "详情", "名称": ["可变身"], "输出范围": ["宝具"]}
    [form] = run(q, np_ctx).body["宝具"]
    assert (form["名称"], form["范围"], form["形态"]) == ("变身宝具", "单体", "战斗中变身后")
    assert "第3阶段" in form["出战形态"]
    assert any(line.get("数值") == "50%" for line in form["效果"])
    assert "宝具" not in run({**q, "参数": {"灵基": 2}}, np_ctx).body
    cond = {"同一宝具": {"宝具范围": "单体", "效果": [{"名称": "NP增加", "最小值": 50}]}}
    assert _np_list(np_ctx, cond, 参数={"灵基": 2}).body["总数"] == 0
    assert _names(_np_list(np_ctx, cond, 参数={"灵基": 3})) == ["可变身（术阶）"]
    current = run({**q, "名称": ["双宝具"]}, np_ctx).body["宝具"]
    assert {f["名称"] for f in current} == {"输出形态", "辅助形态"}
    assert "强化前" not in next(f for f in current if f["名称"] == "辅助形态").get("版本", "")
    historic = run({**q, "名称": ["双宝具"], "参数": {"版本": "强化前"}}, np_ctx).body["宝具"]
    assert "强化前" in {f["名称"] for f in historic}


def _names(outcome):
    return [r["名称"] for r in outcome.body.get("结果", [])]


# ── 校验与 Schema ─────────────────────────────────────────


def test_beneficiary_words_compile_to_internal_keys(ctx):
    for word, key in (("自身", "self"), ("其他队友", "other_ally"), ("全体队友", "all_allies"), ("敌方", "enemy")):
        q = parse_query({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "NP增加", "受益者": word}}})
        node = compile_clause(q.conditions, "servant", q.params, ctx.catalog)
        assert isinstance(node, EffectNode) and node.kwargs["beneficiary"] == key


def test_ir_never_accepts_internal_enums():
    with pytest.raises(Exception):
        parse_query({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "NP增加", "受益者": "ptOne"}}})
    with pytest.raises(Exception):
        parse_query({"对象": "servant", "意图": "列表"})


def test_schema_vocabulary_and_no_internal_terms(ctx):
    store = ctx.stores["CN"]
    schema = query_json_schema(ctx.catalog, ctx.namings["CN"], {e.class_name for e in store.entities.values()})
    text = json.dumps(schema, ensure_ascii=False)
    eff_enum = schema["$defs"]["EffectCond"]["properties"]["名称"]["anyOf"][0]["enum"]
    assert {"NP增加", "自充", "攻击力提升"} <= set(eff_enum)
    assert "剑阶" in schema["$defs"]["AttrCond"]["properties"]["职阶"]["anyOf"][0]["enum"]
    assert INTERNAL.search(text) is None


def test_validation_errors_are_chinese(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "NP增加", "受益者": "队友"}}, "foo": 1}, ctx)
    assert out.status == "无法执行"
    joined = "；".join(out.body["原因"])
    assert "受益者" in joined and "其他队友" in joined and "不认识的字段" in joined
    assert not re.search(r"[A-Za-z]{4,}", joined.replace("foo", ""))


def test_cross_field_rules():
    with pytest.raises(Exception):
        Query.model_validate({"对象": "从者", "意图": "列表"})  # 列从者必须有条件
    with pytest.raises(Exception):
        Query.model_validate({"对象": "活动", "意图": "列表", "条件": {"属性": {"稀有度": 5}}})
    with pytest.raises(Exception):
        Query.model_validate({"对象": "从者", "意图": "对比", "名称": ["千子村正"]})
    with pytest.raises(Exception):
        Query.model_validate(
            {"对象": "从者", "意图": "列表", "条件": {"属性": {"稀有度": 5}}, "排序": {"按": "效果数值"}}
        )


# ── 执行 ───────────────────────────────────────────────────


def test_preset_and_threshold(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "自充", "最小值": 40}}}, ctx)
    assert out.status == "结果"
    # 村正自充 50%；梅林的单体充能可给自己（ptOne 含自身）也算 50%；梅芙 30% 不满足
    assert set(_names(out)) == {"千子村正（剑阶）", "千子村正（枪阶）", "梅林（术阶）"}
    assert out.body["结果"][0]["数值"] == "50%"


def test_and_or_not(ctx):
    both = run(
        {
            "对象": "从者",
            "意图": "列表",
            "条件": {"全部满足": [{"属性": {"性别": "女性"}}, {"效果": {"名称": "攻击力提升", "受益者": "其他队友"}}]},
        },
        ctx,
    )
    assert set(_names(both)) == {"女王梅芙（骑阶）", "梅林（术阶）"}
    either = run(
        {
            "对象": "从者",
            "意图": "计数",
            "条件": {"任一满足": [{"属性": {"职阶": "剑阶"}}, {"属性": {"职阶": "术阶"}}]},
        },
        ctx,
    )
    assert either.body["总数"] == 2
    without = run(
        {"对象": "从者", "意图": "列表", "条件": {"排除": [{"属性": {"性别": "女性"}}]}, "排序": {"按": "图鉴编号"}},
        ctx,
    )
    assert _names(without) == ["千子村正（剑阶）", "千子村正（枪阶）"]


def test_target_trait_filter_is_shown(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升", "受益者": "其他队友"}}}, ctx)
    medb = next(r for r in out.body["结果"] if r["名称"].startswith("女王梅芙"))
    assert any("仅对男性生效" in line for line in medb["依据"])
    detail = run({"对象": "从者", "意图": "详情", "名称": ["女王梅芙"], "输出范围": ["技能"]}, ctx)
    effects = [e for s in detail.body["技能"] for e in s["效果"]]
    assert any(e.get("限定") == "仅对男性生效" for e in effects)


def test_levels_change_values(ctx):
    lv1 = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "自充"}}, "参数": {"技能等级": 1}}, ctx)
    assert next(r for r in lv1.body["结果"] if r["名称"] == "千子村正（剑阶）")["数值"] == "30%"
    assert "技能1级" in lv1.body["条件"]


def test_sort_and_limit(ctx):
    out = run(
        {
            "对象": "从者",
            "意图": "列表",
            "条件": {"效果": {"名称": "NP增加"}},
            "排序": {"按": "效果数值", "方向": "升序"},
            "数量": 1,
        },
        ctx,
    )
    assert out.body["总数"] == 4 and len(out.body["结果"]) == 1 and out.body["结果"][0]["数值"] == "30%"
    assert "前1个" in out.body["说明"]


# ── 澄清 / 暂不支持 ─────────────────────────────────────────


def test_ambiguous_effect_asks(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "产星"}}}, ctx)
    assert out.status == "澄清" and set(out.body["候选"]) == {"攻击力提升", "集星"}


def test_ambiguous_entity_asks_with_class(ctx):
    out = run({"对象": "从者", "意图": "详情", "名称": ["千子村正"]}, ctx)
    assert out.status == "澄清" and set(out.body["候选"]) == {"千子村正（剑阶）", "千子村正（枪阶）"}


def test_partial_name_is_ambiguous_not_guessed(ctx):
    out = run({"对象": "从者", "意图": "详情", "名称": ["村正"]}, ctx)
    assert out.status == "澄清"


@pytest.mark.parametrize(
    "ir",
    [
        {"对象": "从者", "意图": "列表", "条件": {"效果": {"效果分组": "增伤"}}},
        {"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升", "受益者": {"从者": "千子村正"}}}},
        {"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升", "对方": {"关卡": "某关卡"}}}},
        {"对象": "从者", "意图": "推荐", "推荐": {"回合数": 3}},
    ],
)
def test_relational_questions_are_reported_unsupported(ctx, ir):
    out = run(ir, ctx)
    assert out.status == "暂不支持" and out.body["原因"]


def test_region_fallback_is_disclosed(ctx):
    out = run({"对象": "从者", "意图": "计数", "条件": {"属性": {"性别": "男性"}}, "参数": {"区服": "日服"}}, ctx)
    assert "日服数据暂不可用" in out.body["条件"]


def test_compiled_plan_is_deterministic(ctx):
    ir = {
        "对象": "从者",
        "意图": "列表",
        "条件": {"全部满足": [{"属性": {"职阶": "剑阶"}}, {"效果": {"名称": "自充", "最小值": 10}}]},
    }
    q = parse_query(ir)
    a = compile_clause(q.conditions, "servant", q.params, ctx.catalog)
    b = compile_clause(parse_query(json.dumps(ir, ensure_ascii=False)).conditions, "servant", q.params, ctx.catalog)
    assert a == b and isinstance(a, BoolNode)


def test_outputs_have_no_internal_terms(ctx):
    for ir in (
        {"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "攻击力提升"}}},
        {"对象": "从者", "意图": "详情", "名称": ["女王梅芙"]},
        {"对象": "从者", "意图": "对比", "名称": ["女王梅芙", "梅林"]},
    ):
        text = json.dumps(run(ir, ctx).to_dict(), ensure_ascii=False)
        assert INTERNAL.search(text) is None, text


# ── L2：负向特性 ─────────────────────────────────────────────


def test_negative_traits_keep_sign():
    assert trait_ids([{"id": 1}, {"id": 2, "negative": True}]) == (1, -2)
    naming = Naming(TRAITS, {}, {})
    assert naming.trait(-2) == "非女性"


# ── 真实事实库评测集（本地有库时运行） ─────────────────────────


def _real_context():
    from server.gamedata.ir_eval import default_context

    try:
        return default_context()
    except FileNotFoundError:
        return None


def test_real_eval_set_passes():
    ctx = _real_context()
    if ctx is None:
        pytest.skip("未构建本地事实库")
    from server.gamedata.ir_eval import evaluate

    try:
        failed = [(r.question, r.problems) for r in evaluate(ctx) if not r.passed]
    finally:
        for store in ctx.stores.values():
            store.close()
    assert failed == []


def test_eval_set_covers_every_status_and_kind():
    from server.gamedata.ir_eval import EVAL_FILE

    cases = json.loads(EVAL_FILE.read_text(encoding="utf-8"))
    assert len(cases) >= 60
    for case in cases:
        if "无法执行" not in case["期望"]["状态"]:
            parse_query(case["IR"])  # 除「无法执行」用例外，标准 IR 都必须通过校验
    statuses = {
        s for c in cases for s in ([c["期望"]["状态"]] if isinstance(c["期望"]["状态"], str) else c["期望"]["状态"])
    }
    kinds = {c["IR"]["对象"] for c in cases}
    assert statuses == {"结果", "澄清", "暂不支持", "无法执行"}
    assert kinds == {"从者", "礼装", "关卡", "活动", "卡池", "道具"}


# ── 评测中发现的问题（R5.6）：错误提示要能让大模型或玩家改正 ──────────────


def test_misplaced_field_names_owner(ctx):
    out = run({"对象": "从者", "意图": "计数", "条件": {"效果": {"名称": "NP增加", "版本": "强化前"}}}, ctx)
    assert out.status == "无法执行" and any("应写在「参数」中" in r for r in out.body["原因"])


def test_english_field_names_get_chinese_hint(ctx):
    out = run({"object": "从者", "intent": "列表"}, ctx)
    assert any("字段名必须使用中文" in r for r in out.body["原因"])


def test_class_written_as_trait_gets_hint(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"属性": {"特性": ["剑阶"]}}}, ctx)
    assert out.status == "无法执行" and "应写在「职阶」中" in out.body["原因"][0]


def test_unknown_effect_suggests_close_names(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "NP增加量"}}}, ctx)
    assert out.status == "无法执行" and "NP增加" in out.body["原因"][0]


def test_not_found_name_offers_real_candidates(ctx):
    out = run({"对象": "从者", "意图": "详情", "名称": ["女王梅"]}, ctx)
    assert out.status in ("澄清", "结果")  # 片段命中即可解析；否则给出相近候选
    out = run({"对象": "从者", "意图": "详情", "名称": ["梅芙女王"]}, ctx)
    assert out.status == "澄清" and "女王梅芙（骑阶）" in out.body["候选"]
    out = run({"对象": "从者", "意图": "详情", "名称": ["完全不存在的名字甲乙"]}, ctx)
    assert out.status == "无法执行"


# ── L4：结果卡片数据（2026-12-01 多从者卡片复测） ─────────────


def test_compare_returns_servant_cards_and_query_description(ctx):
    out = run({"对象": "从者", "意图": "对比", "名称": ["女王梅芙", "梅林"]}, ctx)
    assert out.status == "结果"
    assert out.body["查询"] == "对比：女王梅芙（骑阶）、梅林（术阶）"
    assert out.display["类型"] == "从者对比"
    cards = out.display["项目"]
    assert [c["名称"] for c in cards] == ["女王梅芙", "梅林"]
    assert [c["职阶"] for c in cards] == ["骑阶", "术阶"]
    assert all(c["头像"].endswith(f"f_{i}0.png") for c, i in zip(cards, (1, 3), strict=True))
    assert all(c["技能"] for c in cards)
    # 卡片只带展示所需的分组，不夹带昵称、来源等上下文字段
    assert all(set(c) <= {"名称", "职阶", "稀有度", "头像", "技能", "宝具"} for c in cards)


def test_compare_same_name_servants_stay_distinguishable(ctx):
    """反例：同名不同职阶对比时，靠职阶栏区分，而不是两张一样的卡。"""
    out = run({"对象": "从者", "意图": "对比", "名称": ["剑阶千子村正", "枪阶千子村正"]}, ctx)
    assert [(c["名称"], c["职阶"]) for c in out.display["项目"]] == [("千子村正", "剑阶"), ("千子村正", "枪阶")]


def test_list_cards_keep_class_in_its_own_field(ctx):
    out = run({"对象": "从者", "意图": "列表", "条件": {"效果": {"名称": "NP增加"}}}, ctx)
    cards = out.display["项目"]
    assert cards and all("（" not in c["名称"] for c in cards)
    assert {(c["名称"], c["职阶"]) for c in cards} >= {("千子村正", "剑阶"), ("千子村正", "枪阶")}
    # 给模型的上下文仍带职阶，避免同名从者混淆
    assert any(r["名称"] == "千子村正（剑阶）" for r in out.body["结果"])


def test_ce_compare_has_no_servant_cards(ctx):
    """反例：礼装对比不生成从者卡片。"""
    with pytest.raises(Exception):
        run({"对象": "礼装", "意图": "对比", "名称": ["女王梅芙", "梅林"]}, ctx).display["项目"]


# ── L4：职阶词 + 名字（英文职阶，2026-12-01） ─────────────────


@pytest.mark.parametrize("text", ["Saber千子村正", "千子村正saber", "SABER 千子村正", "剑阶千子村正"])
def test_english_or_chinese_class_prefix_resolves(ctx, text):
    out = run({"对象": "从者", "意图": "详情", "名称": [text]}, ctx)
    assert out.status == "结果" and out.body["基础"]["职阶"] == "剑阶"


def test_english_class_prefix_does_not_pick_other_class(ctx):
    """反例：职阶词与从者不符时不改选其他职阶的同名从者。"""
    out = run({"对象": "从者", "意图": "详情", "名称": ["Caster千子村正"]}, ctx)
    assert out.status == "澄清"
