"""活动名称与简称（L2 构建 / L3 解析，ADR-040）。

玩家常用活动名或简称提问（「泳装四期」「FA」「万圣节2025」），而不是关卡名。别名来源：
- Atlas 活动导出：本区服名称、原名、简称（shortName）；国服库同时收录日服活动（国服玩家查询「未来」活动）
- Mooncell 活动页（活动信息模板）：国服名、Mooncell 译名、日服原名、快捷方式，以及指向该页的重定向标题（常为社区简称）
- 可运营配置 ``server/config/event_aliases.json``：手工简称（别名 → 活动 ID）

Mooncell 页按日服原名与 Atlas 活动对应。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "event_aliases.json"
_PUNCT = re.compile(r"[\s·•・･‧∙⋅\-_.,，。:：!！?？~～〜「」『』【】()（）\[\]<>《》〈〉\"'“”‘’/／&＆]+")
_REPRINT = re.compile(r"^(复刻|復刻|rerun)[:：\s]*", re.I)
_LITE = re.compile(r"(ライト版|轻量版|轻量化版|lite)", re.I)
SKIP_TYPES = {"questCampaign", "combineCampaign", "svtequipCombineCampaign", "loginBonus"}


def normalize(text: str) -> str:
    half = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in text or "")
    return _PUNCT.sub("", half).lower()


@dataclass(frozen=True)
class EventRef:
    event_id: int
    name: str  # 展示名：国服官方名 > Mooncell 国服名 / 译名 > 日服原名
    name_jp: str
    type: str
    war_ids: tuple[int, ...]
    started_jp: int


def _events(raw_dir: Path, region: str) -> list[dict]:
    path = raw_dir / region / "nice_event.json"
    if not path.exists():
        return []
    keep = ("id", "type", "name", "originalName", "shortName", "warIds", "startedAt")
    return [{k: e.get(k) for k in keep} for e in json.loads(path.read_text(encoding="utf-8"))]


def _wars(raw_dir: Path, region: str) -> list[dict]:
    path = raw_dir / region / "nice_war.json"
    if not path.exists():
        return []
    return [
        {"name": w.get("name"), "longName": w.get("longName"), "eventId": w.get("eventId")}
        for w in json.loads(path.read_text(encoding="utf-8"))
        if w.get("eventId")
    ]


def build_event_names(region: str, raw_dir: Path, mooncell_pages: dict | None = None) -> tuple[list, list]:
    """返回 (EventRef 列表, (活动 ID, 别名, 归一化别名, 来源) 列表)。"""
    jp = {e["id"]: e for e in _events(raw_dir, "JP")}
    local = {e["id"]: e for e in _events(raw_dir, region)} if region != "JP" else jp
    ids = set(jp) | set(local)
    aliases: list[tuple[int, str, str, str]] = []

    def add(eid: int, text: str | None, source: str) -> None:
        for part in (text or "").replace("\n", " ").split("  "):
            part = part.strip()
            if part and normalize(part):
                aliases.append((eid, part, normalize(part), source))
                bare = _REPRINT.sub("", part)
                if bare != part and normalize(bare):
                    aliases.append((eid, bare, normalize(bare), source))

    for eid in ids:
        for src, e in (("atlas_" + region, local.get(eid)), ("atlas_JP", jp.get(eid) if region != "JP" else None)):
            if e:
                add(eid, e.get("name"), src)
                add(eid, e.get("originalName"), src)
                add(eid, e.get("shortName"), src)
                add(eid, (e.get("name") or "").split("\n")[0], src)
    display: dict[int, str] = {eid: (local.get(eid) or {}).get("name", "").split("\n")[0] for eid in ids}
    by_jp_name: dict[str, int] = {}
    for eid, e in jp.items():
        for key in (e.get("originalName"), e.get("name")):
            if key:
                by_jp_name.setdefault(normalize(key), eid)
    for title, page in (mooncell_pages or {}).items():
        eid = by_jp_name.get(normalize(page.get("名称jp", "")))
        if eid is None:
            continue
        for key in ("名称cn", "名称ha", "快捷方式"):
            add(eid, page.get(key), "mooncell")
        add(eid, title, "mooncell")
        for r in page.get("redirects", []):
            if ":" not in r:  # 排除用户页等命名空间
                add(eid, r, "mooncell_redirect")
        if not display.get(eid) or region == "JP":
            display[eid] = display.get(eid) or (page.get("名称cn") or page.get("名称ha") or "").split("\n")[0]
        if region != "JP" and eid not in local:
            display[eid] = (page.get("名称cn") or page.get("名称ha") or display.get(eid) or "").split("\n")[0]
    for wr in _wars(raw_dir, region) + (_wars(raw_dir, "JP") if region != "JP" else []):
        if wr.get("eventId") in ids:
            add(int(wr["eventId"]), wr.get("name"), "war")
            add(int(wr["eventId"]), wr.get("longName"), "war")
    if CONFIG_PATH.exists():
        for alias, eid in json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("别名", {}).items():
            add(int(eid), alias, "manual")
    refs = []
    for eid in ids:
        e = local.get(eid) or jp.get(eid) or {}
        j = jp.get(eid) or {}
        refs.append(
            EventRef(
                eid,
                display.get(eid) or (j.get("name") or "").split("\n")[0],
                (j.get("name") or "").split("\n")[0],
                e.get("type") or "",
                tuple(int(w) for w in (e.get("warIds") or j.get("warIds") or [])),
                int(j.get("startedAt") or 0),
            )
        )
    return refs, sorted(set(aliases))


# ── 解析（L3）───────────────────────────────────────────────

QUEST_EVENT_TYPES = {"eventQuest", "warBoard"}


def _ref(store, event_id: int) -> EventRef | None:
    try:
        r = store._conn.execute("SELECT * FROM event_ref WHERE event_id=?", (event_id,)).fetchone()
    except Exception:  # 旧库无此表
        return None
    if r is None:
        return None
    return EventRef(r["event_id"], r["name"], r["name_jp"], r["type"], tuple(json.loads(r["war_ids"])), r["started_jp"])


def _candidates(store, text: str) -> list[int]:
    norm = normalize(_REPRINT.sub("", text)) if not _REPRINT.match(text or "") else normalize(text)
    if not norm:
        return []
    try:
        exact = [r[0] for r in store._conn.execute("SELECT DISTINCT event_id FROM event_alias WHERE norm=?", (norm,))]
        if exact:
            return exact
        like = f"%{norm}%"
        return [
            r[0] for r in store._conn.execute("SELECT DISTINCT event_id FROM event_alias WHERE norm LIKE ?", (like,))
        ]
    except Exception:
        return []


def farming_quests(stores: list, ref: EventRef) -> list:
    """活动的周回本（不含讨伐本），按推荐等级从高到低：第一个即「活动最终本」。stores 依次查（本服 → 日服）。"""
    from server.gamedata.quest_terms import matches

    seen: dict[int, object] = {}
    for st in stores:
        if st is None:
            continue
        for war_id in ref.war_ids:
            for (qid,) in st._conn.execute("SELECT id FROM quest WHERE war_id=?", (war_id,)):
                q = st.quest(qid)
                if q and qid not in seen and matches(q, "活动本"):
                    seen[qid] = q
    return sorted(seen.values(), key=lambda q: (_lv_key(q.recommend_lv), q.id), reverse=True)


def _lv_key(lv: str) -> tuple:
    """推荐等级排序：数字优先，后缀「★」高于「+」（100★★★ > 100★ > 100+++ > 100）。"""
    m = re.match(r"(\d+)(.*)", lv or "")
    if not m:
        return (0, 0, 0)
    suffix = m.group(2)
    return (int(m.group(1)), suffix.count("★"), suffix.count("+"))


def resolve_event(store, text: str, *, jp_store=None, now: int | None = None) -> tuple[EventRef | None, list[EventRef]]:
    """活动名 / 简称 → (活动, 其他候选)。只考虑有周回本的活动；同名的首次开放与复刻：优先本区服正在开放的，
    其次本区服最近的一次，再次日服最早的一次。仍有多个不同活动时返回 (None, 候选) 供追问。"""
    import time as _time

    ids = _candidates(store, text)
    refs = [r for r in (_ref(store, i) for i in ids) if r and r.type in QUEST_EVENT_TYPES]
    refs = [r for r in refs if farming_quests([store, jp_store], r)]
    if not refs:
        return None, []
    if len(refs) == 1:
        return refs[0], []
    keys = sorted({normalize(_LITE.sub("", _REPRINT.sub("", r.name_jp or r.name))) for r in refs}, key=len)
    same_series = all(keys[0] in k for k in keys)  # 复刻名常在原名后加副标题或「轻量版」
    if not same_series:
        return None, sorted(refs, key=lambda r: -r.started_jp)[:6]
    ts = int(_time.time()) if now is None else now
    local = []
    for r in refs:
        for war_id in r.war_ids:
            row = store._conn.execute(
                "SELECT MIN(opened_at), MAX(closed_at) FROM quest WHERE war_id=?", (war_id,)
            ).fetchone()
            if row and row[0]:
                local.append((row[0] <= ts <= row[1], row[0], r))
    if local:
        local.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return local[0][2], []
    return sorted(refs, key=lambda r: r.started_jp)[0], []
