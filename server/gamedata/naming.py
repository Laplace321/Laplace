"""语义层命名规则（L3）：特性、枚举、卡色、编队限制等的中文名。

来源优先级：
1. 特性：knowledge/mappings.json（Chaldea 特性译名，去掉「buff」等前缀）→ 等于某实体 ID 时用「某某本人」→ 无法命名返回 None
2. 枚举：config/effect_semantics.json 的 naming 补充 → knowledge/enum_names.json（Chaldea 枚举中文名）
任何规则都不返回原始 ID 或英文枚举；无法命名时返回 None，由调用方说明「特殊特性」并进入审计诊断。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
_LATIN_ONLY = re.compile(r"^[\x00-\x7f]+$")


class Naming:
    def __init__(
        self,
        traits: dict[str, dict],
        enum_names: dict[str, dict[str, str]],
        overrides: dict | None = None,
        entity_name: Callable[[int], str | None] | None = None,
    ):
        self._traits = traits
        self._enums = enum_names
        self._overrides = overrides or {}
        self._entity_name = entity_name
        self._prefixes = tuple(self._overrides.get("trait_prefix_strip", []))
        self._trait_aliases: dict[str, str] = dict(self._overrides.get("trait_aliases", {}))
        self._trait_index: dict[str, int] | None = None

    @classmethod
    def load_default(cls, entity_name: Callable[[int], str | None] | None = None) -> Naming:
        mappings = KNOWLEDGE_DIR / "mappings.json"
        enum_path = KNOWLEDGE_DIR / "enum_names.json"
        sem_path = CONFIG_DIR / "effect_semantics.json"
        traits = json.loads(mappings.read_text(encoding="utf-8")).get("traits", {}) if mappings.exists() else {}
        enums = json.loads(enum_path.read_text(encoding="utf-8")) if enum_path.exists() else {}
        naming = dict(json.loads(sem_path.read_text(encoding="utf-8")).get("naming", {})) if sem_path.exists() else {}
        aliases = CONFIG_DIR / "trait_aliases.json"
        if aliases.exists():  # 特性口语别名（可运营配置，旧链路同源）
            naming.setdefault("trait_aliases", json.loads(aliases.read_text(encoding="utf-8")))
        translations = CONFIG_DIR / "translations.json"
        if translations.exists():  # 职阶中文名沿用可运营配置（旧链路同源）
            naming.setdefault("class_name", json.loads(translations.read_text(encoding="utf-8")).get("className", {}))
        return cls(traits, enums, naming, entity_name)

    def trait(self, trait_id: int) -> str | None:
        if trait_id < 0:  # 负数表示「不具有该特性」（L2 保留 Atlas 的 negative 标记）
            base = self.trait(-trait_id)
            return f"非{base}" if base else None
        entry = self._traits.get(str(trait_id)) or {}
        name = entry.get("CN")
        if name:
            for prefix in self._prefixes:
                if name.startswith(prefix) and len(name) > len(prefix):
                    name = name[len(prefix) :]
            return name
        if self._entity_name is not None:
            owner = self._entity_name(trait_id)
            if owner:
                return f"{owner}本人"
        return None  # 英文内部名（如 canBeInBattle）不作为中文名

    def traits(self, ids: tuple[int, ...] | list[int], *, fallback: str = "特殊特性") -> str:
        names = [self.trait(i) or fallback for i in ids]
        return "、".join(dict.fromkeys(names))

    def enum(self, kind: str, key: str) -> str | None:
        override = (self._overrides.get(kind) or {}).get(key)
        if override:
            return override
        name = (self._enums.get(kind) or {}).get(key)
        if name and kind not in ("buff_type", "func_type") and _LATIN_ONLY.match(name):
            return None
        return name

    def enum_keys(self, kind: str) -> list[str]:
        return list((self._enums.get(kind) or {}).keys())

    def trait_id(self, name: str) -> int | None:
        """中文特性名（含可运营别名，如「龙」→「龙」特性）→ 特性 ID；无法识别返回 None。"""
        if self._trait_index is None:
            index: dict[str, int] = {}
            for tid, langs in self._traits.items():
                if not str(tid).isdigit():
                    continue
                cn = self.trait(int(tid)) if (langs or {}).get("CN") else None
                if cn and cn not in index:
                    index[cn] = int(tid)
            self._trait_index = index
        target = self._trait_aliases.get(name, name)
        return self._trait_index.get(target)

    def card(self, code: str) -> str | None:
        return (self._overrides.get("cards") or {}).get(str(code))

    def class_name(self, key: str) -> str | None:
        # 可运营配置的键是小写（mooncancer / alterego），Atlas 为驼峰（moonCancer / alterEgo）
        table = self._overrides.get("class_name") or {}
        return table.get(key) or table.get(key.lower()) or self.enum("svt_class", key)

    def target(self, raw: str) -> str | None:
        return self.enum("func_target_type", raw)

    def trigger(self, buff_type: str) -> str | None:
        return self.enum("buff_type", buff_type)
