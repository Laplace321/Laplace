"""效果知识库加载：Schema Mirror（knowledge/effect_schema.json，sync_chaldea.py 生成）+ 业务扩展 overlay
（config/effect_overrides.json）。AGENTS.md §6.5：所有读取 effect_schema.json 的位置必须经 overlay 合并。"""

from __future__ import annotations

import json
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
KNOWLEDGE_DIR = SERVER_DIR / "knowledge"
CONFIG_DIR = SERVER_DIR / "config"


def merge_effect_overlay(effects: list[dict]) -> list[dict]:
    """同名效果以 overlay 为准（覆盖），新效果追加到末尾；overlay 不存在时原样返回。"""
    overlay_path = CONFIG_DIR / "effect_overrides.json"
    if not overlay_path.exists():
        return effects
    overlay_effects = json.loads(overlay_path.read_text(encoding="utf-8")).get("effects", [])
    if not overlay_effects:
        return effects
    existing = {e["name"] for e in effects}
    merged = list(effects)
    for eff in overlay_effects:
        if eff["name"] in existing:
            merged = [eff if e["name"] == eff["name"] else e for e in merged]
        else:
            merged.append(eff)
    return merged


def load_effect_schema() -> dict:
    """加载 effect_schema.json（effects / traits / triggerBuffTypes），并合并业务扩展。"""
    schema_path = KNOWLEDGE_DIR / "effect_schema.json"
    if not schema_path.exists():
        print("⚠️  effect_schema.json 不存在，请先运行 sync_chaldea.py")
        return {"effects": [], "traits": {}, "triggerBuffTypes": []}
    data = json.loads(schema_path.read_text(encoding="utf-8"))
    return {
        "effects": merge_effect_overlay(data.get("effects", [])),
        "traits": data.get("traits", {}),
        "triggerBuffTypes": data.get("triggerBuffTypes", []),
    }
