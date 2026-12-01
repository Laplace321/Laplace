"""冠位戴冠战的玩家说法（L3）：「冠位戴冠战狂阶最终本」「戴冠战剑阶」→ 该职阶的最终本（100★★★）。

- 最终本：每个职阶取除高难外等级最高的关卡（与 ADR-042 收集范围一致）；同名的限时版 / 常驻版视为同一关卡，取常驻版。
- 职阶：玩家的职阶词（「狂阶」「狂」「Berserker」）→ 职阶；关卡的职阶由「必须冠位从者出击」限制中的职阶特性判断
  （该职阶从者绝大多数带有此特性），不依赖关卡或战役的译名。
- Extra 职阶有多个关卡（如「火」「地」）：说法中带属性字时按属性筛选，否则请玩家选择。
"""

from __future__ import annotations

import re

from server.gamedata.store import FactStore

KEYWORDS = ("戴冠", "冠位")
EXTRA_WORDS = ("额外", "Extra", "extra", "EXTRA", "エクストラ")
ELEMENT_WORDS = ("火", "地", "风", "風", "水")
MATCH_RATIO = 0.8


def is_generic_coronation(text: str) -> bool:
    return bool(re.fullmatch(r"(?:冠位)?戴冠(?:战|戦)(?:最终本)?|冠位战", re.sub(r"\s+", "", text)))


def _finals(store: FactStore) -> list:
    from server.gamedata.event_names import _lv_key

    by_war: dict[int, list] = {}
    for (qid,) in store._conn.execute(
        "SELECT id FROM quest WHERE war_name LIKE ? AND phases_with_enemies != '[]' ORDER BY id", ("%冠位戴冠%",)
    ):
        q = store.quest(qid)
        by_war.setdefault(q.war_id, []).append(q)
    out = []
    for quests in by_war.values():
        top = max(_lv_key(q.recommend_lv) for q in quests)
        groups: dict[tuple, list] = {}
        for q in quests:
            if _lv_key(q.recommend_lv) == top and "★★★" in (q.recommend_lv or ""):
                groups.setdefault((q.original_name or q.name, q.recommend_lv), []).append(q)
        out += [max(same, key=lambda x: (x.closed_at or 0, x.id)) for same in groups.values()]
    return out


def _grand_traits(store: FactStore, q) -> tuple[int, ...]:
    phase = max(q.phases_with_enemies or (1,))
    try:
        rs = store.restrictions(q.id, phase)
    except Exception:  # 旧库
        return ()
    r = next((x for x in rs if x.type == "myGrandSvt"), None)
    return tuple(r.target_vals) if r else ()


def _class_in_text(store: FactStore, naming, text: str) -> str | None:
    keys = sorted({e.class_name for e in store.entities.values() if e.kind == "servant" and e.class_name})
    best: tuple[int, str] | None = None
    for key in keys:
        cls = naming.class_name(key) or ""
        base = cls.split("(")[0].split("（")[0]
        for word in {cls, base, base.rstrip("阶"), key, key.capitalize()}:
            if word and word.casefold() in text.casefold() and (best is None or len(word) > best[0]):
                best = (len(word), key)
    return best[1] if best else None


def _class_matches(store: FactStore, class_key: str, traits: tuple[int, ...]) -> bool:
    members = [e for e in store.entities.values() if e.kind == "servant" and e.class_name == class_key]
    if not members or not traits:
        return False
    hit = 0
    for e in members:
        d = store.detail(e.id)
        if d and set(d.traits) & set(traits):
            hit += 1
    return hit / len(members) >= MATCH_RATIO


def resolve_coronation(store: FactStore, naming, text: str):
    """「冠位戴冠战 + 职阶」→ 该职阶最终本；不是戴冠战说法时返回 None。多个候选时抛 AmbiguousQuery。"""
    from server.gamedata.query import choose_candidate

    if not any(k in text for k in KEYWORDS):
        return None
    finals = _finals(store)
    if not finals:
        return None
    if any(w in text for w in EXTRA_WORDS):
        hits = [q for q in finals if any(w in (q.war_name or "") for w in EXTRA_WORDS)]
    else:
        key = _class_in_text(store, naming, text)
        hits = [q for q in finals if key and _class_matches(store, key, _grand_traits(store, q))] if key else []
        if not key:
            hits = finals
    elements = [w for w in ELEMENT_WORDS if w in text.replace("冠位", "")]
    if elements and len(hits) > 1:
        narrowed = [q for q in hits if any(w in (q.name or "") for w in elements)]
        hits = narrowed or hits
    if not hits:
        return None
    if len(hits) > 1:
        labels = [f"{q.name}（{q.war_name}）" for q in hits]
        choices = [(str(q.id), label) for q, label in zip(hits, labels)]
        key = choose_candidate("coronation", text, f"「{text}」对应多个冠位戴冠战关卡", choices)
        return next(q for q in hits if str(q.id) == key)
    return hits[0]
