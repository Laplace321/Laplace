"""效果目录：一处定义效果的匹配规则、单位与中文名。

输入全部来自自动生成或可运营配置，不写效果专用代码：
- server/knowledge/effect_schema.json（Chaldea SkillEffect 镜像）+ server/config/effect_overrides.json
- server/knowledge/value_units.json（Chaldea 百分比基数表）
- Atlas NiceBuffList.ActionList（buffType → BuffAction，随快照下载）

与旧实现的关键差别：
- 未知 validate 规则在加载时报错（旧实现默认放行，变成有效数据）
- 单位由 funcType / BuffAction 推导，查询入口不再各自换算（旧实现两个入口分别 ×100 / ×10）
- 无法匹配任何函数的效果进入 diagnostics，而不是静默返回空结果
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from server.gamedata.model import FuncFact

KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
PRESET_FIELDS = frozenset({"effect", "beneficiary", "aggregate", "sources", "kind"})


class CatalogError(ValueError):
    """效果目录定义不合法（未知规则类型、缺参数、composite 循环等）。"""


class AmbiguousEffectName(KeyError):
    """一个说法对应多个效果，需要请玩家澄清（alias_resolution = clarify）。"""

    def __init__(self, name: str, candidates: list[EffectDef]):
        super().__init__(f"「{name}」可能指：" + "、".join(c.name_zh for c in candidates))
        self.name = name
        self.candidates = candidates


VALUE_KINDS = frozenset({"percent", "count", "hp", "reference", "none", "raw"})
ROLES = frozenset({"primary", "attribute", "specialization"})


Predicate = Callable[[FuncFact], bool]


def _require(rule: dict, key: str, effect: str):
    if rule.get(key) is None:
        raise CatalogError(f"效果 {effect} 的 validate 规则 {rule.get('type')} 缺少参数 {key}")
    return rule[key]


def _compile_rule(effect: str, rule: dict, trigger_types: frozenset[str]) -> Predicate:
    """把声明式 validate 规则编译成谓词。未知类型直接报错。"""
    rule_type = rule.get("type")
    if rule_type == "buff_ckSelfIndv_contains":
        trait = _require(rule, "traitValue", effect)
        return lambda f: f.buff is not None and trait in f.buff.ck_self
    if rule_type == "buff_ckOpIndv_contains":
        trait = _require(rule, "traitValue", effect)
        return lambda f: f.buff is not None and trait in f.buff.ck_op
    if rule_type == "buff_ckOpIndv_every_not_in":
        traits = frozenset(_require(rule, "traitValues", effect))
        return lambda f: f.buff is not None and all(t not in traits for t in f.buff.ck_op)
    if rule_type == "func_vals_contains":
        trait = _require(rule, "traitValue", effect)
        # Atlas 的 traitVals：subState 等函数作用的状态特性（如 3005 弱体）
        return lambda f: trait in f.trait_vals
    if rule_type == "buff_type_in_trigger_set":
        return lambda f: f.buff is not None and f.buff.type in trigger_types
    if rule_type == "buff_vals_contains":
        # Buff 自身的特性（如 3014 眩晕、3012 魅惑），用于细分同一 BuffType
        trait = _require(rule, "traitValue", effect)
        return lambda f: f.buff is not None and trait in f.buff.vals
    if rule_type == "func_target_type_in":
        allowed = frozenset(_require(rule, "targetTypes", effect))
        return lambda f: f.target.raw in allowed
    raise CatalogError(f"效果 {effect} 使用了未知的 validate 规则类型: {rule_type!r}")


@dataclass(frozen=True)
class EffectDef:
    key: str
    category: str
    name_zh: str
    aliases_zh: tuple[str, ...]
    description: str
    func_types: frozenset[str]
    buff_types: frozenset[str]
    includes: tuple[str, ...] = ()
    damage_class: str | None = None
    predicate: Predicate | None = field(default=None, compare=False, repr=False)
    # ── 语义（effect_semantics.json） ──
    role: str = "primary"
    parent: str | None = None
    value_field: str = "Value"
    value_kind: str | None = None  # None = 按单位推断
    percent_base: int | None = None  # 覆盖单位表的百分比基数
    name_template: str | None = None
    display_name: str | None = None
    display_prefix: str = ""
    display_suffix: str = ""
    native: bool = False  # 原生兜底效果（以 Chaldea 枚举译名命名）

    @property
    def composite(self) -> bool:
        return bool(self.includes)


@dataclass(frozen=True)
class ValueUnits:
    """Atlas 原始整数 → 百分数的基数（Value ÷ base）。base 为 None 表示非百分比（如暴击星颗数）。"""

    func_base: dict[str, int]
    buff_type_base: dict[str, int]
    buff_action_base: dict[str, int]
    buff_type_actions: dict[str, tuple[str, ...]]

    def percent_base(self, fact: FuncFact) -> int | None:
        if fact.buff is not None:
            base = self.buff_type_base.get(fact.buff.type)
            if base is None:
                for action in self.buff_type_actions.get(fact.buff.type, ()):
                    base = self.buff_action_base.get(action)
                    if base is not None:
                        break
            return base
        return self.func_base.get(fact.func_type)

    @classmethod
    def load(cls, value_units: dict, buff_action_list: dict) -> ValueUnits:
        type_actions: dict[str, list[str]] = defaultdict(list)
        for action, info in buff_action_list.items():
            for buff_type in [*info.get("plusTypes", []), *info.get("minusTypes", [])]:
                if action not in type_actions[buff_type]:
                    type_actions[buff_type].append(action)
        return cls(
            func_base=dict(value_units["funcTypePercentBase"]),
            buff_type_base=dict(value_units["buffTypePercentBase"]),
            buff_action_base=dict(value_units["buffActionPercentBase"]),
            buff_type_actions={k: tuple(v) for k, v in type_actions.items()},
        )


@dataclass
class EffectCatalog:
    effects: dict[str, EffectDef]
    units: ValueUnits
    diagnostics: dict[str, list[str]] = field(default_factory=dict)
    presets: dict[str, dict] = field(default_factory=dict)
    alias_resolution: dict[str, str] = field(default_factory=dict)
    _alias_owners: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _native_func: dict[str, str] = field(default_factory=dict, repr=False)
    _native_buff: dict[str, str] = field(default_factory=dict, repr=False)
    _alias_index: dict[str, str] = field(default_factory=dict, repr=False)
    _by_func: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _by_buff: dict[str, list[str]] = field(default_factory=dict, repr=False)

    # ── 构建 ──────────────────────────────────────────────

    @classmethod
    def build(
        cls,
        schema: dict,
        effects: Iterable[dict],
        units: ValueUnits,
        presets: dict[str, dict] | None = None,
        semantics: dict | None = None,
        enum_names: dict | None = None,
    ) -> EffectCatalog:
        """schema 提供 triggerBuffTypes；effects 为已合并 overlay 的效果列表；presets 为查询预设；
        semantics 为 effect_semantics.json（新增效果、语义、别名处理）；enum_names 用于原生兜底效果命名。"""
        semantics = semantics or {}
        sem = {k: v for k, v in (semantics.get("semantics") or {}).items() if not k.startswith("_")}
        effects = [*effects, *(semantics.get("effects") or [])]
        trigger_types = frozenset(schema.get("triggerBuffTypes", []))
        defs: dict[str, EffectDef] = {}
        unmatchable: list[str] = []
        for raw in effects:
            key = raw["name"]
            func_types = frozenset(raw.get("funcTypes", []))
            buff_types = frozenset(raw.get("buffTypes", []))
            includes = tuple(raw.get("includes", [])) if raw.get("composite") else ()
            # 条件触发类效果（attackAfterFunction 等）本身就是 BuffType 名
            if not includes and not func_types and not buff_types and key in trigger_types:
                buff_types = frozenset({key})
            predicate = _compile_rule(key, raw["validate"], trigger_types) if raw.get("validate") else None
            if not includes and not func_types and not buff_types:
                unmatchable.append(key)
            aliases = tuple(raw.get("aliases_zh", []))
            meta = sem.get(key, {})
            if meta.get("value_kind") and meta["value_kind"] not in VALUE_KINDS:
                raise CatalogError(f"效果 {key} 的 value_kind 不合法: {meta['value_kind']}")
            if meta.get("role", "primary") not in ROLES:
                raise CatalogError(f"效果 {key} 的 role 不合法: {meta.get('role')}")
            is_trigger = key in trigger_types
            defs[key] = EffectDef(
                key=key,
                category=raw.get("category", "others"),
                name_zh=aliases[0] if aliases else key,
                aliases_zh=aliases,
                description=raw.get("description", ""),
                func_types=func_types,
                buff_types=buff_types,
                includes=includes,
                damage_class=raw.get("damageClass"),
                predicate=predicate,
                role=meta.get("role", "primary"),
                parent=meta.get("parent"),
                value_field=meta.get("value_field", "Value"),
                value_kind=meta.get("value_kind") or ("reference" if is_trigger else None),
                percent_base=meta.get("percent_base"),
                name_template=meta.get("name_template"),
                display_name=meta.get("display_name"),
                display_prefix=meta.get("display_prefix", ""),
                display_suffix=meta.get("display_suffix", ""),
            )
        for key, meta in sem.items():
            if key not in defs:
                raise CatalogError(f"语义配置引用了不存在的效果: {key}")
            if meta.get("parent") and meta["parent"] not in defs:
                raise CatalogError(f"效果 {key} 的上级效果不存在: {meta['parent']}")
        catalog = cls(effects=defs, units=units, diagnostics={"unmatchable": sorted(unmatchable)})
        catalog._add_native(enum_names or {})
        catalog._index()
        catalog.presets = catalog._validate_presets(presets or {})
        resolution = {k: v for k, v in (semantics.get("alias_resolution") or {}).items() if not k.startswith("_")}
        if any(v != "clarify" for v in resolution.values()):
            raise CatalogError("alias_resolution 目前只支持 clarify")
        catalog.alias_resolution = {k.strip().lower(): v for k, v in resolution.items()}
        return catalog

    def _add_native(self, enum_names: dict) -> None:
        """为每个 BuffType / FuncType 注册原生兜底效果（以 Chaldea 枚举中文名命名），只在精选效果未命中时使用。"""
        for kind, prefix, table in (
            ("buff_type", "buff:", self._native_buff),
            ("func_type", "func:", self._native_func),
        ):
            for enum_key, name in (enum_names.get(kind) or {}).items():
                key = prefix + enum_key
                table[enum_key] = key
                self.effects[key] = EffectDef(
                    key=key,
                    category="native",
                    name_zh=name,
                    aliases_zh=(name,),
                    description=name,
                    func_types=frozenset({enum_key}) if kind == "func_type" else frozenset(),
                    buff_types=frozenset({enum_key}) if kind == "buff_type" else frozenset(),
                    native=True,
                )

    def _validate_presets(self, presets: dict[str, dict]) -> dict[str, dict]:
        checked: dict[str, dict] = {}
        for name, preset in presets.items():
            unknown = set(preset) - PRESET_FIELDS
            if unknown:
                raise CatalogError(f"查询预设「{name}」含不支持的字段: {sorted(unknown)}")
            if preset.get("effect") not in self.effects:
                raise CatalogError(f"查询预设「{name}」引用了不存在的效果: {preset.get('effect')}")
            checked[name.strip().lower()] = dict(preset)
        return checked

    @classmethod
    def load_default(cls, buff_action_list: dict) -> EffectCatalog:
        """从仓库知识库 + overlay 加载（overlay 经 merge_effect_overlay 合并，遵守 Schema Overlay 纪律）。"""
        from server.gamedata.effect_schema import load_effect_schema

        schema = load_effect_schema()
        value_units = json.loads((KNOWLEDGE_DIR / "value_units.json").read_text(encoding="utf-8"))
        preset_path = CONFIG_DIR / "effect_query_presets.json"
        presets = json.loads(preset_path.read_text(encoding="utf-8")).get("presets", {}) if preset_path.exists() else {}
        semantics_path = CONFIG_DIR / "effect_semantics.json"
        semantics = json.loads(semantics_path.read_text(encoding="utf-8")) if semantics_path.exists() else {}
        enum_path = KNOWLEDGE_DIR / "enum_names.json"
        enum_names = json.loads(enum_path.read_text(encoding="utf-8")) if enum_path.exists() else {}
        units = ValueUnits.load(value_units, buff_action_list)
        return cls.build(schema, schema["effects"], units, presets, semantics, enum_names)

    def _index(self) -> None:
        by_func: dict[str, list[str]] = defaultdict(list)
        by_buff: dict[str, list[str]] = defaultdict(list)
        alias: dict[str, str] = {}
        owners: dict[str, list[str]] = defaultdict(list)
        for key, eff in self.effects.items():
            alias[key.lower()] = key
            for a in eff.aliases_zh:
                alias.setdefault(a.lower(), key)
                if not eff.native and key not in owners[a.lower()]:
                    owners[a.lower()].append(key)
            if eff.native:
                continue  # 原生效果只作兜底，不参与常规匹配
            for ft in eff.func_types:
                by_func[ft].append(key)
            for bt in eff.buff_types:
                by_buff[bt].append(key)
        for key in self.effects:
            self.expand(key)  # 提前检测 composite 循环与悬空引用
        self._by_func, self._by_buff, self._alias_index = dict(by_func), dict(by_buff), alias
        self._alias_owners = {a: ks for a, ks in owners.items() if len(ks) > 1}

    # ── 查询接口 ──────────────────────────────────────────

    def resolve(self, name: str) -> EffectDef:
        """按效果键或中文别名解析效果；一词多义且声明为 clarify 时抛 AmbiguousEffectName；找不到时报错。"""
        lowered = name.strip().lower()
        if self.alias_resolution.get(lowered) == "clarify" and lowered in self._alias_owners:
            from server.gamedata.selection import selected_key

            candidates = [self.effects[k] for k in self._alias_owners[lowered]]
            key = selected_key("effect", name, [(c.key, c.name_zh) for c in candidates])
            if key is not None:
                return self.effects[key]
            raise AmbiguousEffectName(name, candidates)
        curated = self._alias_owners.get(lowered)
        key = curated[0] if curated else (self._alias_index.get(lowered) if self._alias_index else None)
        if key is None and name in self.effects:
            key = name
        if key is None:
            raise KeyError(f"效果目录中没有「{name}」")
        return self.effects[key]

    def resolve_query(self, name: str) -> tuple[EffectDef, dict]:
        """解析玩家说法：命中预设返回 (效果, 预设条件)，否则按效果键 / 别名解析且条件为空。"""
        preset = self.presets.get(name.strip().lower())
        if preset is not None:
            defaults = {k: v for k, v in preset.items() if k != "effect"}
            return self.effects[preset["effect"]], defaults
        return self.resolve(name), {}

    def expand(self, key: str, _stack: tuple[str, ...] = ()) -> frozenset[str]:
        """把 composite 展开为叶子效果键集合。"""
        if key in _stack:
            raise CatalogError(f"composite 效果循环引用: {' → '.join((*_stack, key))}")
        eff = self.effects.get(key)
        if eff is None:
            raise CatalogError(f"composite 引用了不存在的效果: {key}（来自 {_stack[-1] if _stack else '?'}）")
        if not eff.composite:
            return frozenset({key})
        leaves: set[str] = set()
        for child in eff.includes:
            leaves |= self.expand(child, (*_stack, key))
        return frozenset(leaves)

    def match(self, fact: FuncFact) -> frozenset[str]:
        """返回该函数事实命中的叶子效果键。"""
        candidates = set(self._by_func.get(fact.func_type, ()))
        if fact.buff is not None:
            candidates.update(self._by_buff.get(fact.buff.type, ()))
        matched = frozenset(k for k in candidates if (pred := self.effects[k].predicate) is None or pred(fact))
        if matched or fact.func_type == "none":
            return matched
        native = (
            self._native_buff.get(fact.buff.type) if fact.buff is not None else self._native_func.get(fact.func_type)
        )
        return frozenset({native}) if native else frozenset()

    def value_of(self, key: str, fact: FuncFact, **level) -> float | None:
        """按效果语义取数值：字段（Value / Correction …）、类型（无数值 / 引用 → None）、单位换算。"""
        eff = self.effects[key]
        if eff.value_kind in ("none", "reference"):
            return None
        raw = fact.field_at(eff.value_field, **level)
        if raw is None:
            return None
        if eff.percent_base:
            return raw / eff.percent_base
        if eff.value_kind in ("count", "hp", "raw"):
            return float(raw)
        return self.to_percent(fact, raw)

    def value_unit(self, key: str, fact: FuncFact) -> str | None:
        """数值的展示单位：percent / count / hp / raw；无数值时 None。"""
        eff = self.effects[key]
        if eff.value_kind in ("none", "reference"):
            return None
        if eff.percent_base or eff.value_kind == "percent":
            return "percent"
        if eff.value_kind in ("count", "hp", "raw"):
            return eff.value_kind
        return "percent" if self.is_percent(fact) else "raw"

    def statements(self, tags: Iterable[str]) -> list[tuple[str, tuple[str, ...]]]:
        """把一个函数的多个效果标签归并为陈述：[(承载数值的主效果键, 修饰效果键…)]。

        细分效果取代其上级（如「解除弱体」取代「解除状态」）；修饰效果（如「无视防御」「宝具特攻」）并入其主效果。
        """
        keys = {k for k in tags if k in self.effects}
        specialized_parents = {self.effects[k].parent for k in keys if self.effects[k].role == "specialization"}
        keys -= specialized_parents
        attributes = {k for k in keys if self.effects[k].role == "attribute" and self.effects[k].parent in keys}
        primaries = sorted(keys - attributes)
        return [(p, tuple(sorted(a for a in attributes if self.effects[a].parent == p))) for p in primaries]

    def to_percent(self, fact: FuncFact, raw: int | None) -> float | None:
        """原始整数 → 百分数；非百分比单位返回原值；缺值返回 None。"""
        if raw is None:
            return None
        base = self.units.percent_base(fact)
        return raw / base if base else float(raw)

    def is_percent(self, fact: FuncFact) -> bool:
        return self.units.percent_base(fact) is not None
