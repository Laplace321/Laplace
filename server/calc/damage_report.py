"""伤害公式核对报告（R6.3）：python -m server.calc.damage_report > docs/audits/2026-11-29-damage-verification.md

报告只读取：本项目的公式实现、Chaldea 测试样本（tests/fixtures/damage_golden_chaldea.json）、
本地事实库中的游戏数据（职阶补正、克制表、Buff 规则表）。可随时重新生成。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from server.calc.damage import DamageInput, calculate_damage

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "damage_golden_chaldea.json"
DB = ROOT / "server" / "data" / "gamedata_JP.sqlite"
ACTIONS = ROOT / "server" / "data" / "raw" / "JP" / "NiceBuffList.ActionList.json"
INTEGRATION = ROOT / "tests" / "fixtures" / "damage_integration_chaldea.json"
CARD_NAMES = {"1": "蓝卡（Arts）", "2": "红卡（Buster）", "3": "绿卡（Quick）"}
CLASSES = (
    "saber",
    "archer",
    "lancer",
    "rider",
    "caster",
    "assassin",
    "berserker",
    "shielder",
    "ruler",
    "avenger",
    "alterEgo",
    "moonCancer",
    "foreigner",
    "pretender",
    "beast",
)
CLASS_CN = {
    "saber": "剑",
    "archer": "弓",
    "lancer": "枪",
    "rider": "骑",
    "caster": "术",
    "assassin": "杀",
    "berserker": "狂",
    "shielder": "盾",
    "ruler": "裁",
    "avenger": "仇",
    "alterEgo": "他",
    "moonCancer": "月",
    "foreigner": "降",
    "pretender": "伪",
    "beast": "兽",
}
ATTRS = ("human", "sky", "earth", "star", "beast")
ATTR_CN = {"human": "人", "sky": "天", "earth": "地", "star": "星", "beast": "兽"}
BUCKETS = [
    ("A 卡色", "卡色性能提升 − 敌方卡色耐性", "commandAtk / commandNpAtk（upCommandall、upCommandatk）", "commandAtk"),
    (
        "B 攻防",
        "攻击力提升 − 敌方防御力提升 − 特防",
        "atk（upAtk）、defence（upDefence / downDefence）、specialdefence",
        "atk",
    ),
    (
        "C 威力（卡）",
        "特攻状态 − 特攻耐性 + 暴击威力 × 暴击补正",
        "damage（upDamage，限定敌方特性）、criticalDamage",
        "damage",
    ),
    (
        "C 威力（宝具）",
        "特攻状态 − 特攻耐性 + 宝具威力提升 + 特殊威力",
        "damage、npdamage（upNpdamage）、damageSpecial（upDamageSpecial，当前数据无实例）",
        "npdamage",
    ),
    ("D 宝具特攻", "宝具自带特攻倍率（独立乘区）", "宝具函数的 Correction（如杨贵妃 150%–250%）", None),
    (
        "固定值",
        "伤害附加 / 被伤害减免（乘完后加减）",
        "givenDamage（addDamage / subDamage）、receiveDamage",
        "givenDamage",
    ),
]
CHANGED_KEYS = {
    "card_up": "卡色性能",
    "card_resist": "卡色耐性",
    "atk_up": "攻击力",
    "def_up": "敌方防御",
    "special_def": "特防",
    "damage_up": "特攻",
    "damage_def": "特攻耐性",
    "np_damage_up": "宝具威力",
    "critical_damage_up": "暴击威力",
    "special_damage_up": "特殊威力",
    "damage_add": "伤害附加",
    "damage_receive": "被伤害增减",
}


def _pct(v: float) -> str:
    return f"{v * 100:g}%" if v != int(v) else f"{v:g}"


def main(out=sys.stdout) -> int:
    from server.gamedata.store import FactStore

    st = FactStore(DB)
    actions = json.loads(ACTIONS.read_text(encoding="utf-8")) if ACTIONS.exists() else {}
    cases = json.loads(GOLDEN.read_text(encoding="utf-8"))
    w = out.write
    w("# 伤害公式核对报告（R6.3）\n\n")
    w(
        "> 由 `python -m server.calc.damage_report` 生成；对照样本来自 Chaldea 测试 `test/app/battle/utils/battle_utils_test.dart`（只取输入与期望值，未复制实现代码）；"
        "游戏数据取自本地事实库（Atlas 日服导出）。\n\n"
    )

    w("## 一、公式与乘区（我的理解）\n\n")
    w(
        "```\n宝具  = ATK × 0.23 × 宝具倍率 × [A] 卡色补正 × (1 + 卡色性能 − 卡色耐性) × 职阶攻击补正 × 职阶克制 × 属性克制\n"
        "        × [B] (1 + 攻击力 − 防御力 − 特防) × [C] (1 + 特攻 − 特攻耐性 + 宝具威力 + 特殊威力) × [D] 宝具特攻倍率 × 随机数 × Hit合计/100\n"
        "        ± 伤害附加 / 被伤害减免\n"
        "指令卡 = ATK × 0.23 × [A] (卡色补正 × 卡位 × (1 + 卡色性能 − 卡色耐性) + 首卡加成) × 职阶攻击补正 × 职阶克制 × 属性克制\n"
        "        × [B] × 暴击(1 + 暴击补正) × [C] (1 + 特攻 − 特攻耐性 + 暴击威力 × 暴击补正) × Extra 补正 × 随机数 × Hit合计/100\n"
        "        ± 伤害附加 / 被伤害减免 + 红链加成（ATK × 0.2，仅红卡）\n```\n\n"
    )
    w(
        "| 乘区 | 内容（同区相加） | 游戏 Buff 规则表（BuffAction）中的来源 | 数据中的上限（maxRate，‰，含基数 1000） |\n|---|---|---|---|\n"
    )
    for name, content, source, key in BUCKETS:
        cap = actions.get(key, {}).get("maxRate") if key else None
        w(f"| {name} | {content} | {source} | {cap[0] if cap else '—'} |\n")
    w(
        "\n常数：卡色补正 Arts 1.0 / Buster 1.5 / Quick 0.8 / Extra 1.0；卡位 ×1.0 / 1.2 / 1.4（宝具不受影响）；首卡 Buster 或 Mighty Chain +0.5；"
        "暴击补正 1.0（×2）；Extra ×2.0，同色链后 ×3.5；红链加成 ATK × 0.2（仅红卡，Extra 不吃）；随机数 0.9–1.099。\n\n"
    )

    w("## 二、职阶与属性（游戏数据）\n\n### 职阶攻击补正\n\n")
    w("| " + " | ".join(CLASS_CN[c] for c in CLASSES) + " |\n|" + "---|" * len(CLASSES) + "\n| ")
    w(" | ".join(f"{(st.class_attack_rate(c) or 0) / 1000:g}" for c in CLASSES) + " |\n\n")
    w(
        "### 职阶克制（行 = 攻击方，列 = 防守方）\n\n| 攻 \\ 守 | "
        + " | ".join(CLASS_CN[c] for c in CLASSES)
        + " |\n|---|"
        + "---|" * len(CLASSES)
        + "\n"
    )
    for a in CLASSES:
        row = []
        for d in CLASSES:
            r = st.class_relation(a, d)
            row.append("—" if r is None else (f"**{r / 1000:g}**" if r != 1000 else "1"))
        w(f"| {CLASS_CN[a]} | " + " | ".join(row) + " |\n")
    w(
        "\n### 属性克制（行 = 攻击方，列 = 防守方）\n\n| 攻 \\ 守 | "
        + " | ".join(ATTR_CN[x] for x in ATTRS)
        + " |\n|---|"
        + "---|" * len(ATTRS)
        + "\n"
    )
    for a in ATTRS:
        row = [st.attribute_relation(a, d) for d in ATTRS]
        w(
            f"| {ATTR_CN[a]} | "
            + " | ".join("—" if r is None else (f"**{r / 1000:g}**" if r != 1000 else "1") for r in row)
            + " |\n"
        )
    w("\n读法：天打地 1.1、地打人 1.1、人打天 1.1（天克地、地克人、人克天），星与兽互克。\n\n")

    w("## 三、逐条核对（47 条 Chaldea 样本）\n\n")
    passed = 0
    group = None
    for c in cases:
        p = DamageInput(**c["参数"])
        r = calculate_damage(p)
        ok = r.total == c["期望"]
        passed += ok
        if c["分组"] != group:
            group = c["分组"]
            w(
                f"\n### {group}\n\n| 样本 | 改动 | A | 职阶×克制×属性 | B | C | D | 其他 | 结果 | Chaldea | |\n|---|---|---|---|---|---|---|---|---|---|---|\n"
            )
        f = r.factors
        changed = "、".join(
            f"{label} {c['参数'][k] / 10:+g}%"
            if k not in ("damage_add", "damage_receive")
            else f"{label} {c['参数'][k]:+d}"
            for k, label in CHANGED_KEYS.items()
            if c["参数"].get(k)
        )
        cls = f"{f['职阶攻击补正']:g}×{f['职阶克制']:g}×{f['属性克制']:g}"
        d = f.get("D 宝具特攻")
        other = [f"随机 {f['随机数']:g}"]
        if "暴击" in f and f["暴击"] != 1:
            other.append("暴击 ×2")
        if "Extra 补正" in f:
            other.append(f"Extra ×{f['Extra 补正']:g}")
        if "红链加成" in f:
            other.append(f"红链 +{f['红链加成']:g}")
        w(
            f"| {c['名称']} | {changed or '—'} | {f['A 卡色补正']:.4g} | {cls} | {f['B 攻防']:.4g} | {f['C 威力']:.4g} | "
            f"{(f'{d:g}' if d else '—')} | {'；'.join(other)} | {r.total:,} | {c['期望']:,} | {'✓' if ok else '✗'} |\n"
        )
    w(f"\n**合计：{passed} / {len(cases)} 一致。**\n\n")

    w("## 四、核对中的发现\n\n")
    w(
        "1. **参数基数不统一（我曾换算错）**：Chaldea 样本中攻击 / 卡色 / 防御类加成带 1000 基数（1700 = +70%），"
        "特攻 / 宝具威力 / 暴击威力不带基数（950 = +95%）。证据：同一文件中「特攻 200 + 宝具威力 200」与「特攻 400」同为 17,559（+40%）；"
        "弗拉德三世只有按 +95% 才得到 954,401（按 −5% 得 464,964，按 +950% 得 5,139,082，按宝具威力上限 +400% 得 2,447,182）。"
        "本项目统一使用「净值千分比、不带基数」（500 = +50%）。\n"
    )
    w(
        "2. **游戏以单精度浮点逐项相乘**：用双精度计算时，杨贵妃 NP5 OC4 得 85,618（精确值 85,443.001875 + 175），Chaldea 为 85,617；"
        "弗拉德三世差 1。改为单精度逐项相乘后，经对 10 个主要因子的全部排列检验，找到使 47 条全部一致的顺序，并据此实现："
        "ATK → 宝具倍率 → A → 职阶攻击补正 → 职阶克制 → 属性克制 → 随机数 → 0.23 → D → B → C → 暴击 → Extra → Hit 合计。"
        "（B / C / D 之间有多种顺序都一致；职阶克制的位置样本无法约束，放在职阶攻击补正之后。）\n"
    )
    w("3. **职阶克制方向**：数据为「攻击方 → 防守方」，枪打弓 2.0、枪打剑 0.5（剑克枪、枪克弓、弓克剑）。\n")
    w(
        "4. **狂阶攻击系数为 1.5**（打剑、弓、狂、裁定者等；打盾 1.0、打降临者 0.5）：与我原先的先验（2.0）不同，"
        "Laplace 于 2026-11-29 确认数据正确。\n"
    )
    w(
        "5. **特殊威力（damageSpecial）并入 C 区**：Laplace 确认「除宝具自带特攻为 D 区外，威力提升类均为 C 区」；"
        "日服全部导出与关卡敌人数据中无任何技能使用该 Buff，合并不影响现有结果。\n\n"
    )

    integ_ok = _integration_section(st, w)

    w("## 六、尚未覆盖\n\n")
    w(
        "- **各乘区上限**：已按规则表截断（单测用重复技能触发卡色性能上限 +400%），但联动样本未触及上限，尚无游戏内期望值对照。\n"
    )
    w(
        "- **宝具特殊形式**：按敌人特性特攻（damageNpIndividual）、按状态特攻（damageNpStateIndividualFix，杨贵妃）只验证了倍率本身，"
        "特性 / 状态是否命中由 Buff 归集阶段判断；按数量叠加（damageNpIndividualSum）等尚未实现。\n"
    )
    w("- **NP 回收与产星**：Chaldea 另有 NP 获取的样本（含单精度测试），在伤害之后实现。\n")
    st.close()
    return 0 if passed == len(cases) and integ_ok else 1


def _num(v) -> str:
    return f"{v:,.4f}".rstrip("0").rstrip(".") if isinstance(v, float) else f"{v:,}"


def _integration_section(st, w) -> bool:
    from server.calc.attack import EnemyTarget, SkillUse, fighter_from_spec, np_damage, prepare_attack

    cases = json.loads(INTEGRATION.read_text(encoding="utf-8"))
    enemy = EnemyTarget("天属性术阶", "caster", "sky", frozenset())
    w("## 五、编队 Buff 归集核对（R6.3b）\n\n")
    w(
        "> 样本来自 Chaldea `test/app/battle/battle_test.dart` 的整场模拟（只取编队、技能使用与期望值）。"
        "敌人为天属性术阶、无特性；Chaldea 固定随机数 0.9，对照本项目的最低值。"
        "下表逐条列出每个 Buff 来自哪个技能、落入哪个乘区，以及因条件不满足而未计入的项目。\n\n"
    )
    ok_all = True
    for i, c in enumerate(cases, 1):
        team = [fighter_from_spec(s) for s in c["编队"]]
        setup = prepare_attack(st, team, skills_used=[SkillUse(a, n) for a, n in c["技能"]])
        r = np_damage(st, setup, [enemy])[0]
        ok = r.low == c["期望"]
        ok_all &= ok
        w(f"### 5.{i} {c['名称']}：{r.low:,} / Chaldea {c['期望']:,} {'✓' if ok else '✗'}\n\n")
        w(f"- ATK：{setup.atk_note} = **{setup.atk:,}**\n")
        w(
            f"- 宝具：{setup.np_variant.name_cn or setup.np_variant.name}，卡色 {CARD_NAMES.get(setup.np_card, setup.np_card)}，Hit 合计 {setup.hits}%\n\n"
        )
        if r.applied:
            w("| 计入的 Buff |\n|:--|\n")
            for a in r.applied:
                w(f"| {a} |\n")
            w("\n")
        else:
            w("（无计入的 Buff）\n\n")
        for s in r.skipped:
            w(f"- 未计入：{s}\n")
        for n in setup.notes:
            w(f"- 注意：{n}\n")
        w("\n| 因子 | 值 |\n|:--|--:|\n")
        for k, v in r.factors.items():
            w(f"| {k} | {_num(v)} |\n")
        w("\n")
    return ok_all


if __name__ == "__main__":
    sys.exit(main())
