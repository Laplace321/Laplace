"""内容域（原链路 B 迁入 L2）：战争、活动与兑换、卡池 UP、道具、从者素材、自由关卡掉落。

旧链路只保存名称、月份与简介（倒排索引）；这里保存可计算的原生事实：
- 活动：类型、精确起止时间、关联战争、兑换商店（消耗道具与数量、可兑换对象、限购）
- 卡池：UP 从者 / 礼装（featuredSvtIds），而不是从解锁条件猜测
- 道具：类型、用途、所属活动
- 从者素材：灵基再临、技能、附加技能、灵衣的逐级道具与 QP
- 掉落：关卡阶段明细中的统计掉率（日服导出提供样本量与期望值；国服导出没有，查询时标注）
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from server.gamedata.constants import GameConstants
from server.gamedata.quests import war_display_name

MATERIAL_KINDS = {
    "ascensionMaterials": "ascension",
    "skillMaterials": "skill",
    "appendSkillMaterials": "append",
    "costumeMaterials": "costume",
}


@dataclass(frozen=True)
class War:
    id: int
    name: str
    long_name: str
    age: str
    event_id: int


@dataclass(frozen=True)
class Event:
    id: int
    type: str
    name: str
    started_at: int
    ended_at: int
    finished_at: int
    war_ids: tuple[int, ...]
    detail: str


@dataclass(frozen=True)
class ShopEntry:
    event_id: int
    shop_id: int
    name: str
    purchase_type: str  # item / servant（含礼装）/ eventSvtJoin / costumeRelease …
    target_ids: tuple[int, ...]
    set_num: int
    cost_item_id: int | None
    cost_amount: int
    limit_num: int  # 0 = 不限


@dataclass(frozen=True)
class Gacha:
    id: int
    name: str
    type: str
    opened_at: int
    closed_at: int
    featured_svt_ids: tuple[int, ...]


@dataclass(frozen=True)
class Item:
    id: int
    name: str
    type: str
    uses: tuple[str, ...]
    background: str
    event_id: int
    detail: str
    name_cn: str | None = None


@dataclass(frozen=True)
class MaterialNeed:
    """从者某一项强化在某一级所需的道具。level 为 Atlas 原始键（灵基 0–3、技能 1–9 表示升至下一级）。"""

    entity_id: int
    kind: str  # ascension / skill / append / costume
    level: int
    item_id: int
    amount: int
    qp: int


@dataclass(frozen=True)
class Drop:
    quest_id: int
    phase: int
    object_type: str  # item / servant（种火等）
    object_id: int
    num: int  # 每份数量（如 QP 10000）
    drop_count: int
    runs: int
    drop_expected: float


@dataclass(frozen=True)
class MysticCodeSkill:
    """魔术礼装技能。index 为玩家界面上的第几个技能（0 起，即导出列表顺序）。"""

    index: int
    skill_id: int
    name: str
    order_change: bool  # 含换人（replaceMember）函数
    name_cn: str | None = None
    # 充能函数（R6.2）：(作用对象 funcTargetType, 各技能等级的 Value)；Value 单位 1/100 %
    np_charges: tuple[tuple[str, tuple[int, ...]], ...] = ()
    # 附加状态（R6.3）：(作用对象, Buff 类型, 各技能等级的 Value, ckSelfIndv, ckOpIndv)
    buffs: tuple[tuple[str, str, tuple[int, ...], tuple[int, ...], tuple[int, ...]], ...] = ()
    # 多回合模拟（R6.3e）：各技能等级冷却；与 buffs 对齐的各等级持续回合 / 次数（-1 = 不限）
    cooldown: tuple[int, ...] = ()
    buff_turns: tuple[tuple[int, ...], ...] = ()
    buff_counts: tuple[tuple[int, ...], ...] = ()


@dataclass(frozen=True)
class MysticCode:
    id: int
    name: str
    skills: tuple[MysticCodeSkill, ...]
    max_lv: int
    name_cn: str | None = None


@dataclass
class ContentIngestResult:
    wars: list[War] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    shop: list[ShopEntry] = field(default_factory=list)
    gachas: list[Gacha] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    materials: list[MaterialNeed] = field(default_factory=list)
    drops: list[Drop] = field(default_factory=list)
    mystic_codes: list[MysticCode] = field(default_factory=list)
    constants: GameConstants | None = None  # 计算用常量与关系表（R6.0）
    # 活动名称与别名（含国服库中的日服活动，ADR-040）：EventRef 与 (活动 ID, 别名, 归一化别名, 来源)
    event_refs: list = field(default_factory=list)
    event_aliases: list = field(default_factory=list)
    # 战斗外增益（R6.8）：battle_field.BoardBuff / GrandGraph / FieldBuff
    board_buffs: list = field(default_factory=list)
    grand_graphs: list = field(default_factory=list)
    field_buffs: list = field(default_factory=list)
    # 活动进度效果（终章决断战）：battle_field.ProgressBuff 与 (组名, 关卡 ID, 据点标签)
    progress_buffs: list = field(default_factory=list)
    progress_quests: list = field(default_factory=list)


def _signed_traits(items) -> tuple[int, ...]:
    from server.gamedata.ingest import trait_ids

    return trait_ids(items or ())


def _clean(text: str | None) -> str:
    return (text or "").replace("\n", " ").strip()


def ingest_content(
    *,
    wars: Iterable[dict] = (),
    events: Iterable[dict] = (),
    gachas: Iterable[dict] = (),
    items: Iterable[dict] = (),
    servants: Iterable[dict] = (),
    phase_details: Mapping[tuple[int, int], dict] | None = None,
    mystic_codes: Iterable[dict] = (),
    result: ContentIngestResult | None = None,
) -> ContentIngestResult:
    """可分批调用（传入同一个 result），以便先处理从者素材、释放从者原始数据后再加载体积较大的活动导出。"""
    result = result if result is not None else ContentIngestResult()
    for war in wars:
        result.wars.append(
            War(
                id=int(war["id"]),
                name=war_display_name(war),
                long_name=_clean(war.get("longName")),
                age=war.get("age", "") or "",
                event_id=int(war.get("eventId", 0) or 0),
            )
        )
    for ev in events:
        eid = int(ev["id"])
        result.events.append(
            Event(
                id=eid,
                type=ev.get("type", ""),
                name=_clean(ev.get("name")),
                started_at=int(ev.get("startedAt", 0)),
                ended_at=int(ev.get("endedAt", 0)),
                finished_at=int(ev.get("finishedAt", 0)),
                war_ids=tuple(int(w) for w in ev.get("warIds", [])),
                detail=_clean(ev.get("detail"))[:500],
            )
        )
        for shop in ev.get("shop", []):
            cost = shop.get("cost") or {}
            cost_item = (cost.get("item") or {}).get("id")
            result.shop.append(
                ShopEntry(
                    event_id=eid,
                    shop_id=int(shop["id"]),
                    name=_clean(shop.get("name")),
                    purchase_type=shop.get("purchaseType", ""),
                    target_ids=tuple(int(t) for t in shop.get("targetIds", [])),
                    set_num=int(shop.get("setNum", 1) or 1),
                    cost_item_id=int(cost_item) if cost_item else None,
                    cost_amount=int(cost.get("amount", 0) or 0),
                    limit_num=int(shop.get("limitNum", 0) or 0),
                )
            )
    for gacha in gachas:
        result.gachas.append(
            Gacha(
                id=int(gacha["id"]),
                name=_clean(gacha.get("name")),
                type=gacha.get("type", ""),
                opened_at=int(gacha.get("openedAt", 0)),
                closed_at=int(gacha.get("closedAt", 0)),
                featured_svt_ids=tuple(int(s) for s in gacha.get("featuredSvtIds", [])),
            )
        )
    for item in items:
        result.items.append(
            Item(
                id=int(item["id"]),
                name=_clean(item.get("name")),
                type=item.get("type", ""),
                uses=tuple(item.get("uses", [])),
                background=item.get("background", ""),
                event_id=int(item.get("eventId", 0) or 0),
                detail=_clean(item.get("detail"))[:300],
            )
        )
    for svt in servants:
        if not svt.get("collectionNo"):
            continue
        for key, kind in MATERIAL_KINDS.items():
            for level, need in (svt.get(key) or {}).items():
                for entry in need.get("items", []):
                    result.materials.append(
                        MaterialNeed(
                            entity_id=int(svt["id"]),
                            kind=kind,
                            level=int(level),
                            item_id=int(entry["item"]["id"]),
                            amount=int(entry.get("amount", 0)),
                            qp=int(need.get("qp", 0)),
                        )
                    )
    details = phase_details or {}
    for quest_id, phase in sorted(details):
        detail = details[(quest_id, phase)]
        for drop in detail.get("drops", []):
            result.drops.append(
                Drop(
                    quest_id=quest_id,
                    phase=phase,
                    object_type=drop.get("type", ""),
                    object_id=int(drop.get("objectId", 0)),
                    num=int(drop.get("num", 1) or 1),
                    drop_count=int(drop.get("dropCount", 0)),
                    runs=int(drop.get("runs", 0)),
                    drop_expected=float(drop.get("dropExpected", 0.0)),
                )
            )
    for mc in mystic_codes:
        skills = tuple(
            MysticCodeSkill(
                index=i,
                skill_id=int(sk["id"]),
                name=_clean(sk.get("name")),
                order_change=any(f.get("funcType") == "replaceMember" for f in sk.get("functions", [])),
                np_charges=tuple(
                    (
                        str(f.get("funcTargetType", "")),
                        tuple(int(sv.get("Value", 0) or 0) for sv in f.get("svals", []) if isinstance(sv, dict)),
                    )
                    for f in sk.get("functions", [])
                    if f.get("funcType") == "gainNp"
                ),
                buffs=tuple(
                    (
                        str(f.get("funcTargetType", "")),
                        str((f.get("buffs") or [{}])[0].get("type", "")),
                        tuple(int(sv.get("Value", 0) or 0) for sv in f.get("svals", []) if isinstance(sv, dict)),
                        _signed_traits((f.get("buffs") or [{}])[0].get("ckSelfIndv")),
                        _signed_traits((f.get("buffs") or [{}])[0].get("ckOpIndv")),
                    )
                    for f in sk.get("functions", [])
                    if str(f.get("funcType", "")).startswith("addState") and f.get("buffs")
                ),
                cooldown=tuple(int(x) for x in sk.get("coolDown") or []),
                buff_turns=tuple(
                    tuple(
                        int(sv.get("Turn", -1) if sv.get("Turn") is not None else -1)
                        for sv in f.get("svals", [])
                        if isinstance(sv, dict)
                    )
                    for f in sk.get("functions", [])
                    if str(f.get("funcType", "")).startswith("addState") and f.get("buffs")
                ),
                buff_counts=tuple(
                    tuple(
                        int(sv.get("Count", -1) if sv.get("Count") is not None else -1)
                        for sv in f.get("svals", [])
                        if isinstance(sv, dict)
                    )
                    for f in sk.get("functions", [])
                    if str(f.get("funcType", "")).startswith("addState") and f.get("buffs")
                ),
            )
            for i, sk in enumerate(mc.get("skills", []))
        )
        result.mystic_codes.append(
            MysticCode(
                id=int(mc["id"]), name=_clean(mc.get("name")), skills=skills, max_lv=int(mc.get("maxLv", 10) or 10)
            )
        )
    return result
