"""内容域查询（L4）：活动、兑换商店、卡池 UP、道具、素材需求、掉落地点。

时间按区服本地时区换算（国服 UTC+8、日服 UTC+9）；掉落统计注明来源区服（国服借用日服统计时如实标注）。
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

from server.gamedata.content import Event, Gacha, Item
from server.gamedata.model import Entity
from server.gamedata.query import QueryError
from server.gamedata.store import FactStore

REGION_TZ = {"CN": timezone(timedelta(hours=8)), "JP": timezone(timedelta(hours=9))}
# 活动 / 卡池结束时间等于该值视为长期开放（Atlas 的「永不关闭」时间戳附近）
NEVER_CLOSES = 1893423600


def _tz(store: FactStore) -> timezone:
    return REGION_TZ.get(store.snapshot().get("region", "JP"), REGION_TZ["JP"])


def _month_range(year_month: str, tz: timezone) -> tuple[int, int]:
    try:
        start = datetime.strptime(year_month, "%Y-%m").replace(tzinfo=tz)
    except ValueError as exc:
        raise QueryError(f"月份格式应为 YYYY-MM：{year_month}") from exc
    end = (start + timedelta(days=32)).replace(day=1)
    return int(start.timestamp()), int(end.timestamp())


def _time_clause(active_at: int | None, year_month: str | None, tz: timezone, start: str, end: str):
    """active_at：该时刻正在进行；year_month：与该月有重叠。"""
    if active_at is not None:
        return f" AND {start} <= ? AND {end} > ?", [active_at, active_at]
    if year_month:
        lo, hi = _month_range(year_month, tz)
        return f" AND {start} < ? AND {end} >= ?", [hi, lo]
    return "", []


@dataclass(frozen=True)
class ShopView:
    name: str
    purchase_type: str
    targets: tuple[str, ...]
    set_num: int
    cost_item: str | None
    cost_amount: int
    limit_num: int


@dataclass(frozen=True)
class DropView:
    quest_id: int
    quest_name: str
    war_name: str
    phase: int
    ap: int
    items_per_run: float
    ap_per_item: float | None
    runs: int
    source_region: str


@dataclass(frozen=True)
class MaterialTotal:
    item_id: int
    item_name: str
    amount: int


def find_events(
    store: FactStore,
    *,
    name_contains: str | None = None,
    active_at: int | None = None,
    year_month: str | None = None,
    event_type: str | None = None,
    limit: int = 30,
) -> list[Event]:
    """按名称、时间（某时刻进行中 / 与某月重叠）、类型查活动，按开始时间倒序。"""
    sql, args = "SELECT * FROM event WHERE 1=1", []
    if name_contains:
        sql += " AND name LIKE ?"
        args.append(f"%{name_contains}%")
    if event_type:
        sql += " AND type = ?"
        args.append(event_type)
    clause, extra = _time_clause(active_at, year_month, _tz(store), "started_at", "ended_at")
    sql += clause + " ORDER BY started_at DESC LIMIT ?"
    rows = store._conn.execute(sql, [*args, *extra, limit]).fetchall()
    return [
        Event(
            r["id"],
            r["type"],
            r["name"],
            r["started_at"],
            r["ended_at"],
            r["finished_at"],
            tuple(json.loads(r["war_ids"])),
            r["detail"],
        )
        for r in rows
    ]


def _item_names(store: FactStore, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {
        r["id"]: r["name"] for r in store._conn.execute(f"SELECT id, name FROM item WHERE id IN ({marks})", tuple(ids))
    }


def _entity_name(entity: Entity | None) -> str | None:
    return (entity.name_cn or entity.name) if entity else None


def get_event_shop(store: FactStore, event_id: int) -> list[ShopView]:
    """活动兑换商店：可兑换对象、每份数量、消耗道具与数量、限购。"""
    rows = store._conn.execute("SELECT * FROM event_shop WHERE event_id=? ORDER BY shop_id", (event_id,)).fetchall()
    if not rows and store._conn.execute("SELECT 1 FROM event WHERE id=?", (event_id,)).fetchone() is None:
        raise QueryError(f"没有活动 {event_id}")
    item_ids = {r["cost_item_id"] for r in rows if r["cost_item_id"]}
    for r in rows:
        if r["purchase_type"] == "item":
            item_ids |= set(json.loads(r["target_ids"]))
    names = _item_names(store, item_ids)
    entities_by_id = store.entities
    views = []
    for r in rows:
        targets = []
        for tid in json.loads(r["target_ids"]):
            if r["purchase_type"] == "item":
                targets.append(names.get(tid, r["name"]))
            else:
                targets.append(_entity_name(entities_by_id.get(tid)) or r["name"])
        views.append(
            ShopView(
                r["name"],
                r["purchase_type"],
                tuple(targets),
                r["set_num"],
                names.get(r["cost_item_id"]),
                r["cost_amount"],
                r["limit_num"],
            )
        )
    return views


def find_gachas(
    store: FactStore,
    *,
    featured_entity_id: int | None = None,
    name_contains: str | None = None,
    active_at: int | None = None,
    year_month: str | None = None,
    limit: int = 30,
) -> list[Gacha]:
    """按 UP 对象、名称、时间查卡池，按开放时间倒序。"""
    sql, args = "SELECT * FROM gacha g WHERE 1=1", []
    if featured_entity_id is not None:
        sql += " AND EXISTS (SELECT 1 FROM gacha_featured f WHERE f.gacha_id = g.id AND f.svt_id = ?)"
        args.append(featured_entity_id)
    if name_contains:
        sql += " AND name LIKE ?"
        args.append(f"%{name_contains}%")
    clause, extra = _time_clause(active_at, year_month, _tz(store), "opened_at", "closed_at")
    sql += clause + " ORDER BY opened_at DESC LIMIT ?"
    rows = store._conn.execute(sql, [*args, *extra, limit]).fetchall()
    return [
        Gacha(r["id"], r["name"], r["type"], r["opened_at"], r["closed_at"], tuple(json.loads(r["featured_svt_ids"])))
        for r in rows
    ]


def find_items(store: FactStore, name_contains: str, *, limit: int = 20) -> list[Item]:
    rows = store._conn.execute(
        "SELECT * FROM item WHERE name LIKE ? OR name_cn LIKE ? "
        "ORDER BY CASE WHEN name = ? OR name_cn = ? THEN 0 ELSE 1 END, id LIMIT ?",
        (f"%{name_contains}%", f"%{name_contains}%", name_contains, name_contains, limit),
    ).fetchall()
    return [
        Item(
            r["id"],
            r["name"],
            r["type"],
            tuple(json.loads(r["uses"])),
            r["background"],
            r["event_id"],
            r["detail"],
            r["name_cn"],
        )
        for r in rows
    ]


def item_usage(store: FactStore, item_id: int, *, limit: int = 20) -> list[tuple[Entity, dict[str, int]]]:
    """哪些从者需要这个道具：按灵基 / 技能（×3）/ 附加技能（×3）/ 灵衣分项合计，按总量倒序。"""
    rows = store._conn.execute(
        "SELECT entity_id, kind, sum(amount) total FROM material_need WHERE item_id=? GROUP BY entity_id, kind",
        (item_id,),
    ).fetchall()
    per_entity: dict[int, dict[str, int]] = defaultdict(dict)
    for r in rows:
        multiplier = 3 if r["kind"] in ("skill", "append") else 1  # 三个技能各升一遍
        per_entity[r["entity_id"]][r["kind"]] = r["total"] * multiplier
    ranked = sorted(per_entity.items(), key=lambda kv: -sum(kv[1].values()))
    return [(store.entities[eid], kinds) for eid, kinds in ranked[:limit] if eid in store.entities]


REPEATABLE = ("repeatLast", "repeatFirst")


def drop_locations(
    store: FactStore, item_id: int, *, min_runs: int = 100, repeatable_only: bool = True, limit: int = 10
) -> list[DropView]:
    """掉落该道具的关卡，按每个道具消耗体力升序。

    默认只列可反复挑战的关卡（通关即关闭的一次性关卡不是「刷取地点」）；样本量不足 min_runs 的统计不参与。
    """
    sql = (
        "SELECT d.*, q.name, q.war_name, q.consume, q.consume_type FROM quest_drop d "
        "JOIN quest q ON q.id = d.quest_id WHERE d.object_type='item' AND d.object_id=? AND d.runs >= ?"
    )
    args: list = [item_id, min_runs]
    if repeatable_only:
        sql += f" AND q.after_clear IN ({','.join('?' * len(REPEATABLE))})"
        args += list(REPEATABLE)
    rows = store._conn.execute(sql, args).fetchall()
    views = []
    for r in rows:
        per_run = r["drop_expected"] * (r["num"] or 1)
        ap = r["consume"] if r["consume_type"] == "ap" else 0
        views.append(
            DropView(
                r["quest_id"],
                r["name"],
                r["war_name"],
                r["phase"],
                ap,
                round(per_run, 4),
                round(ap / per_run, 2) if per_run and ap else None,
                r["runs"],
                r["source_region"],
            )
        )
    views.sort(key=lambda v: (v.ap_per_item is None, v.ap_per_item or 0))
    return views[:limit]


def materials_for(
    store: FactStore,
    entity_id: int,
    *,
    ascension: bool = True,
    skill_from: int = 1,
    skill_to: int = 10,
    skill_count: int = 3,
    append_from: int | None = None,
    append_to: int = 10,
    append_count: int = 3,
) -> tuple[list[MaterialTotal], int]:
    """从者练度所需素材合计与 QP。技能等级键 k 表示从 k 级升到 k+1 级。"""
    if not (1 <= skill_from <= skill_to <= 10):
        raise QueryError("技能等级范围应为 1–10 且起点不大于终点")
    rows = store._conn.execute("SELECT * FROM material_need WHERE entity_id=?", (entity_id,)).fetchall()
    if not rows and entity_id not in store.entities:
        raise QueryError(f"没有实体 {entity_id}")
    totals: dict[int, int] = defaultdict(int)
    qp_by_step: dict[tuple[str, int], int] = {}
    for r in rows:
        kind, level = r["kind"], r["level"]
        if kind == "ascension" and ascension:
            times = 1
        elif kind == "skill" and skill_from <= level < skill_to:
            times = skill_count
        elif kind == "append" and append_from is not None and append_from <= level < append_to:
            times = append_count
        else:
            continue
        totals[r["item_id"]] += r["amount"] * times
        qp_by_step[(kind, level)] = r["qp"] * times
    names = _item_names(store, set(totals))
    result = [MaterialTotal(i, names.get(i, str(i)), n) for i, n in sorted(totals.items(), key=lambda kv: -kv[1])]
    return result, sum(qp_by_step.values())


def format_time(store: FactStore, ts: int) -> str:
    """区服本地时间；长期开放显示「长期」。"""
    if ts >= NEVER_CLOSES:
        return "长期"
    return datetime.fromtimestamp(ts, UTC).astimezone(_tz(store)).strftime("%Y-%m-%d %H:%M")
