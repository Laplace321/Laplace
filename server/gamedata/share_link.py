"""Chaldea Laplace 分享链接解析与队伍讲解（ADR-036 方案 B，R5.7）。

只解析玩家主动粘贴的 ``…/laplace/share?data=…`` 链接，本地解码，不请求 Chaldea 服务器。
数据格式（为互通而独立实现，未复制 Chaldea 源码）：``data`` = 可选前缀 ``G`` + base64url(gzip(UTF-8 JSON))；
JSON 主要字段：``quest``（关卡与阶段）、``team``（魔术礼装、前排 / 后排各 3 名从者的练度与礼装）、
``actions``（按顺序的技能与出卡记录，每次出卡结束一回合）、``delegate.replaceMemberIndexes``（换人记录）、
``isCritTeam`` 与 ``options``。

层次：本模块属 L4 工具——解码是输入适配，名称、技能、关卡全部经 L2 事实库与 L3 命名解析，输出全中文、不含内部 ID。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import zlib
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qs, urlparse

from server.gamedata.entity_view import entity_label
from server.gamedata.model import SkillVariant
from server.gamedata.naming import Naming
from server.gamedata.store import FactStore

SHARE_URL_RE = re.compile(r"https?://(?:[\w-]+\.)*chaldea\.center/laplace/share/?\?[^\s<>\"'）)]+", re.IGNORECASE)
MAX_ENCODED_CHARS = 64_000  # 链接里的数据长度上限
MAX_DECODED_BYTES = 2_000_000  # 解压后上限，防止压缩炸弹
CARD_NAMES = {1: "Arts", 2: "Buster", 3: "Quick", 4: "Extra"}
SUPPORT_TYPES = {"friend": "助战", "npc": "NPC 助战"}
SLOT_NAMES = ("前排1", "前排2", "前排3", "后排1", "后排2", "后排3")
REGION_NAMES = {"JP": "日服", "CN": "国服", "NA": "美服", "TW": "台服", "KR": "韩服"}


class ShareLinkError(ValueError):
    """链接无法解析；消息为面向玩家的中文说明。"""


# ── 解码 ────────────────────────────────────────────────────


def find_share_links(text: str) -> list[str]:
    return SHARE_URL_RE.findall(text or "")


def _b64url_decode(text: str) -> bytes:
    text = text.strip()
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ShareLinkError("链接里的队伍数据不完整或已损坏，请重新复制分享链接") from exc


def _gunzip_limited(raw: bytes) -> bytes:
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)  # gzip 头
    try:
        out = decoder.decompress(raw, MAX_DECODED_BYTES)
    except zlib.error as exc:
        raise ShareLinkError("链接里的队伍数据无法解压，请重新复制分享链接") from exc
    if decoder.unconsumed_tail:
        raise ShareLinkError("链接里的队伍数据过大，无法解析")
    return out


def decode_share_link(link: str) -> dict:
    """分享链接（或其 data 参数）→ 原始 JSON 字典。"""
    if "://" in link:
        query = parse_qs(urlparse(link).query)
        data = (query.get("data") or [None])[0]
        if data is None:
            if query.get("id"):
                raise ShareLinkError(
                    "这条链接只含队伍编号，需要 Chaldea 服务器才能读取。"
                    "请在 Chaldea 的 Laplace 中使用「复制分享链接」（含队伍数据）后再发给我"
                )
            raise ShareLinkError("链接中没有队伍数据")
    else:
        data = link
    data = data.strip()
    if not data:
        raise ShareLinkError("链接中没有队伍数据")
    if len(data) > MAX_ENCODED_CHARS:
        raise ShareLinkError("链接里的队伍数据过大，无法解析")
    payload = data[1:] if data[0] == "G" else data
    try:
        decoded = json.loads(_gunzip_limited(_b64url_decode(payload)).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ShareLinkError("链接里的队伍数据格式不正确") from exc
    if not isinstance(decoded, dict) or not isinstance(decoded.get("team"), dict):
        raise ShareLinkError("链接里没有编队信息")
    return decoded


def encode_share_data(data: dict) -> str:
    """JSON → ``G`` + base64url(gzip)（测试与回链用）。"""
    import gzip

    raw = gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 9)
    return "G" + base64.urlsafe_b64encode(raw).decode("ascii")


# ── 结构 ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ShareMember:
    slot: int
    svt_id: int
    level: int
    limit_count: int
    skill_ids: tuple[int | None, ...]
    skill_levels: tuple[int, ...]
    append_levels: tuple[int, ...]
    td_id: int | None
    td_level: int
    atk_fou: int
    ce_id: int | None
    ce_limit_break: bool
    ce_level: int
    support: str
    # 冠位戴冠战（R6.8）：冠位从者、第二 / 第三礼装、职阶星图 / 冠位强化盘点亮的格子与养成进度
    grand: bool = False
    extra_ces: tuple[tuple[int, bool], ...] = ()
    class_board_squares: frozenset[int] = frozenset()
    grand_board_squares: frozenset[int] = frozenset()
    class_stats: tuple[tuple[int, int], ...] = ()
    # 冠位从者的羁绊礼装（第二礼装）效果改为「冠位接续」（开场 NP）——Chaldea「grandBondEquipSkillChange」
    bond_ce: int | None = None
    bond_ce_swapped: bool = False


@dataclass(frozen=True)
class ShareAttack:
    slot: int
    card_type: int
    is_td: bool
    critical: bool


@dataclass(frozen=True)
class ShareAction:
    kind: str  # skill / attack / base
    slot: int | None  # 技能：前排位置（None 为御主技能）
    skill: int | None
    player_target: int
    attacks: tuple[ShareAttack, ...] = ()


@dataclass(frozen=True)
class ShareTeam:
    quest_id: int | None
    phase: int | None
    region: str | None
    mystic_code_id: int | None
    mystic_code_level: int
    members: tuple[ShareMember | None, ...]  # 6 个位置：前排 0–2、后排 3–5
    actions: tuple[ShareAction, ...]
    replace_members: tuple[tuple[int, int], ...]
    is_crit_team: bool
    options: dict = field(default_factory=dict)


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _opt_int(value) -> int | None:
    v = _int(value, -1)
    return v if v > 0 else None


def _member(slot: int, raw) -> ShareMember | None:
    if not isinstance(raw, dict) or not _opt_int(raw.get("svtId")):
        return None
    equip = raw.get("equip1") if isinstance(raw.get("equip1"), dict) else {}
    ce_id = _opt_int(equip.get("id")) or _opt_int(raw.get("ceId"))
    board = raw.get("classBoardData") if isinstance(raw.get("classBoardData"), dict) else {}
    return ShareMember(
        slot=slot,
        svt_id=_int(raw["svtId"]),
        level=_int(raw.get("lv")),
        limit_count=_int(raw.get("limitCount")),
        skill_ids=tuple(_opt_int(s) for s in (raw.get("skillIds") or [])[:3]),
        skill_levels=tuple(_int(v) for v in (raw.get("skillLvs") or [])[:3]),
        append_levels=tuple(_int(v) for v in (raw.get("appendLvs") or [])[:5]),
        td_id=_opt_int(raw.get("tdId")),
        td_level=_int(raw.get("tdLv"), 1),
        atk_fou=_int(raw.get("atkFou")),
        ce_id=ce_id,
        ce_limit_break=bool(equip.get("limitBreak", raw.get("ceLimitBreak", False))),
        ce_level=_int(equip.get("lv", raw.get("ceLv"))),
        support=str(raw.get("supportType") or "none"),
        grand=bool(raw.get("grandSvt")),
        extra_ces=tuple(
            (_int(e["id"]), bool(e.get("limitBreak")))
            for e in (raw.get("equip2"), raw.get("equip3"))
            if isinstance(e, dict) and _opt_int(e.get("id"))
        ),
        class_board_squares=frozenset(_int(x) for x in (board.get("classBoardSquares") or [])),
        grand_board_squares=frozenset(_int(x) for x in (board.get("grandClassBoardSquares") or [])),
        class_stats=tuple(
            (_int(x.get("type")), _int(x.get("typeVal")))
            for x in (board.get("classStatistics") or [])
            if isinstance(x, dict)
        ),
        bond_ce=_opt_int((raw.get("equip2") or {}).get("id")) if isinstance(raw.get("equip2"), dict) else None,
        bond_ce_swapped=bool(board.get("grandBondEquipSkillChange")),
    )


def parse_share_team(data: dict) -> ShareTeam:
    team = data.get("team") or {}
    on_field = list(team.get("onFieldSvts") or [])[:3]
    backup = list(team.get("backupSvts") or [])[:3]
    slots = (on_field + [None] * (3 - len(on_field))) + (backup + [None] * (3 - len(backup)))
    members = tuple(_member(i, raw) for i, raw in enumerate(slots))
    if not any(members):
        raise ShareLinkError("链接里的编队没有从者")
    actions = []
    for rec in data.get("actions") or []:
        if not isinstance(rec, dict):
            continue
        opts = rec.get("options") if isinstance(rec.get("options"), dict) else {}
        attacks = tuple(
            ShareAttack(
                slot=_int(a.get("svt")),
                card_type=_int(a.get("cardType")),
                is_td=bool(a.get("isTD")),
                critical=bool(a.get("critical")),
            )
            for a in (rec.get("attacks") or [])
            if isinstance(a, dict)
        )
        svt = rec.get("svt")
        actions.append(
            ShareAction(
                kind=str(rec.get("type") or "base"),
                slot=_int(svt) if svt is not None else None,
                skill=_int(rec.get("skill")) if rec.get("skill") is not None else None,
                player_target=_int(opts.get("playerTarget")),
                attacks=attacks,
            )
        )
    quest = data.get("quest") if isinstance(data.get("quest"), dict) else {}
    mc = team.get("mysticCode") if isinstance(team.get("mysticCode"), dict) else {}
    delegate = data.get("delegate") if isinstance(data.get("delegate"), dict) else {}
    swaps = tuple(
        (_int(p[0]), _int(p[1]))
        for p in (delegate.get("replaceMemberIndexes") or [])
        if isinstance(p, list | tuple) and len(p) == 2
    )
    raw_opts = data.get("options") if isinstance(data.get("options"), dict) else {}
    return ShareTeam(
        quest_id=_opt_int(quest.get("id")),
        phase=_opt_int(quest.get("phase")),
        region=str(quest.get("region")).upper() if quest.get("region") else None,
        mystic_code_id=_opt_int(mc.get("mysticCodeId")),
        mystic_code_level=_int(mc.get("level")),
        members=members,
        actions=tuple(actions),
        replace_members=swaps,
        is_crit_team=bool(data.get("isCritTeam")),
        options={
            "mighty_chain": bool(raw_opts.get("mightyChain")),
            "disable_event": bool(raw_opts.get("disableEvent")),
            "point_buffs": len(raw_opts.get("pointBuffs") or {}),
        },
    )


# ── 讲解 ────────────────────────────────────────────────────


class _Names:
    """按 ID 查名称（技能 / 宝具版本、从者、礼装），绝不输出 ID。

    本服没有的实体（日服已实装、国服未实装）依次到其他区服的事实库查；没有中文名时用日文原名。
    """

    def __init__(self, store: FactStore, naming: Naming, others: list[FactStore] | None = None):
        self.store, self.naming = store, naming
        self.stores = [store, *(others or [])]
        self.variants: dict[tuple[str, int], SkillVariant] = {}
        for st in reversed(self.stores):  # 本服优先：最后写入覆盖
            self.variants.update({(src, oid): v for (_, src, oid), v in st.variants.items()})

    def _find(self, entity_id: int | None):
        for st in self.stores:
            e = st.entities.get(entity_id) if entity_id else None
            if e is not None:
                return e
        return None

    def entity(self, entity_id: int | None, fallback: str) -> str:
        e = self._find(entity_id)
        if e is None:
            return fallback
        if e.name_cn:
            return entity_label(e, self.naming)
        return entity_label(replace(e, name_cn=e.name), self.naming)  # 无中文名：用日文原名

    def short(self, entity_id: int | None, fallback: str = "未知从者") -> str:
        e = self._find(entity_id)
        return (e.name_cn or e.name or fallback) if e else fallback

    def _all_variants(self, svt_id: int, source: str, num: int | None = None) -> list[SkillVariant]:
        for st in self.stores:
            found = [
                v
                for (eid, src, _), v in st.variants.items()
                if eid == svt_id and src == source and (num is None or v.num == num)
            ]
            if found:
                return found
        return []

    def skill(self, member: ShareMember, index: int) -> SkillVariant | None:
        sid = member.skill_ids[index] if index < len(member.skill_ids) else None
        if sid and ("active", sid) in self.variants:
            return self.variants[("active", sid)]
        candidates = self._all_variants(member.svt_id, "active", index + 1)
        return max(candidates, key=lambda v: v.priority) if candidates else None

    def td(self, member: ShareMember) -> SkillVariant | None:
        if member.td_id and ("np", member.td_id) in self.variants:
            return self.variants[("np", member.td_id)]
        candidates = self._all_variants(member.svt_id, "np")
        return max(candidates, key=lambda v: v.priority) if candidates else None


def _skill_selectable(store: FactStore, variant: SkillVariant | None) -> bool:
    if variant is None:
        return False
    return any(
        f.source == "active" and f.owner_id == variant.id and f.target.selectable
        for f, _ in store.facts_of_entity(variant.entity_id)
    )


def _member_view(m: ShareMember, names: _Names) -> dict:
    td = names.td(m)
    level = [f"Lv.{m.level}" if m.level else None, f"灵基第{m.limit_count}阶段"]
    if m.skill_levels:
        level.append("技能 " + "/".join(str(v) for v in m.skill_levels))
    level.append(f"宝具等级{m.td_level}")
    if m.atk_fou:
        level.append(f"ATK 芙芙 +{m.atk_fou}")
    view: dict = {"位置": SLOT_NAMES[m.slot], "从者": names.entity(m.svt_id, "未收录的从者")}
    view["练度"] = "，".join(x for x in level if x)
    if any(m.append_levels):
        view["附加技能"] = "/".join(str(v) for v in m.append_levels)
    if td is not None and (td.name_cn or td.name):
        view["宝具"] = td.name_cn or td.name  # 无中文名时用日文原名
    if m.ce_id:
        ce = names.short(m.ce_id, "未收录的礼装")
        view["礼装"] = f"{ce}（{'满破' if m.ce_limit_break else '未满破'}" + (
            f"，Lv.{m.ce_level}）" if m.ce_level else "）"
        )
    if m.grand:
        view["冠位从者"] = "是（冠位戴冠战中可同时装备第二、第三礼装）"
        extra = []
        for ce_id, limit_break in m.extra_ces:
            text = f"{names.short(ce_id, '未收录的礼装')}（{'满破' if limit_break else '未满破'}）"
            if ce_id == m.bond_ce and _grand_bond_active(m):
                text += "：羁绊礼装效果改为「冠位接续」（开场 NP）"
            extra.append(text)
        if extra:
            view["冠位礼装"] = extra
    if m.support in SUPPORT_TYPES:
        view["来源"] = SUPPORT_TYPES[m.support]
    return view


def explain_share(team: ShareTeam, store: FactStore, naming: Naming, other_stores: dict | None = None) -> dict:
    """分享队伍 → 全中文讲解数据（关卡、魔术礼装、编队、逐回合操作、条件与区服提示）。"""
    names = _Names(store, naming, list((other_stores or {}).values()))
    region = store.snapshot().get("region")
    view: dict = {}
    quest = store.quest(team.quest_id) if team.quest_id else None
    quest_store = store
    if quest is None and team.quest_id:
        for other in (other_stores or {}).values():
            quest = other.quest(team.quest_id)
            if quest is not None:
                quest_store = other
                break
    if quest is not None:
        view["关卡"] = {
            "名称": quest.name,
            "所属": quest.war_name,
            "阶段": team.phase or "未注明",
            "体力": quest.consume,
        }
        if quest_store is not store:
            view["关卡"]["说明"] = f"{REGION_NAMES.get(region, region)}暂无该关卡，名称取自其他区服"
    else:
        view["关卡"] = "分享数据中没有可识别的关卡" if not team.quest_id else "本地资料中找不到这个关卡"
    if team.region and team.region != region:
        view["队伍来源区服"] = REGION_NAMES.get(team.region, team.region)

    mc = store.mystic_code(team.mystic_code_id) if team.mystic_code_id else None
    if mc is not None:
        view["魔术礼装"] = f"{mc.name_cn or mc.name}（等级{team.mystic_code_level}）"
    elif team.mystic_code_id:
        view["魔术礼装"] = "未收录的魔术礼装"
    view["编队"] = [_member_view(m, names) for m in team.members if m is not None]

    view["回合"] = _turns(team, store, names, mc)
    notes = []
    if team.is_crit_team:
        notes.append("这套队伍依赖暴击，实际打法可能需要运气或重试")
    if team.options.get("mighty_chain"):
        notes.append("模拟时开启了「Mighty Chain」规则")
    if team.options.get("disable_event"):
        notes.append("模拟时关闭了活动加成")
    elif team.options.get("point_buffs"):
        notes.append("模拟时使用了活动点数加成")
    notes.append("站位按开场编队与换人记录推算；若中途有从者阵亡由后排补位，之后的站位可能不同")
    view["说明"] = notes

    first_np = _share_first_turn_np(team, store, names)
    if first_np:
        view["首回合出卡前NP"] = first_np
    bond = _share_bond(team, quest_store if quest is not None else store, names, quest)
    if bond:
        view["单场羁绊"] = bond

    missing = []
    if region == "CN" and other_stores:
        for m in team.members:
            if m is None:
                continue
            for eid in (m.svt_id, m.ce_id):
                if eid and eid not in store.entities and any(eid in s.entities for s in other_stores.values()):
                    label = names.entity(eid, "")
                    other = next(s for s in other_stores.values() if eid in s.entities)
                    missing.append(entity_label(other.entities[eid], naming) if not label else label)
    if missing:
        view["国服尚未实装"] = list(dict.fromkeys(missing))
    return view


def _turns(team: ShareTeam, store: FactStore, names: _Names, mc) -> list[dict]:
    field_slots = [0, 1, 2]  # 前排位置 → 编队槽位
    backup_slots = [3, 4, 5]
    swaps = list(team.replace_members)
    members = team.members
    turns: list[dict] = []
    ops: list[str] = []

    def tag(m: ShareMember) -> str:
        name = names.short(m.svt_id)
        twins = [o for o in members if o is not None and o.svt_id == m.svt_id]
        if len(twins) > 1:  # 同一从者带两名（常见于自己的 + 助战）：注明是哪一名
            name += "（助战）" if m.support in SUPPORT_TYPES else "（自己的）"
        return name

    def who(pos: int) -> str:
        slot = field_slots[pos] if 0 <= pos < 3 else None
        m = members[slot] if slot is not None else None
        return tag(m) if m else f"前排第{pos + 1}位"

    for act in team.actions:
        if act.kind == "skill" and act.skill is not None:
            if act.slot is None:  # 御主技能
                sk = mc.skills[act.skill] if mc and 0 <= act.skill < len(mc.skills) else None
                label = f"御主技能{act.skill + 1}" + (f"「{sk.name_cn or sk.name}」" if sk else "")
                if sk is not None and sk.order_change and swaps:
                    on_idx, back_idx = swaps.pop(0)
                    if 0 <= on_idx < 3 and 0 <= back_idx < 3:
                        out_name = who(on_idx)
                        field_slots[on_idx], backup_slots[back_idx] = backup_slots[back_idx], field_slots[on_idx]
                        label += f"：{out_name} 换下，{who(on_idx)} 上场"
                elif act.player_target in (0, 1, 2):
                    label += f"（目标：{who(act.player_target)}）"
                ops.append(label)
                continue
            if not 0 <= act.slot < 3:
                continue
            slot = field_slots[act.slot]
            m = members[slot]
            if m is None:
                continue
            variant = names.skill(m, act.skill)
            text = f"{tag(m)}：技能{act.skill + 1}"
            if variant is not None and (variant.name_cn or variant.name):
                text += f"「{variant.name_cn or variant.name}」"
            if _skill_selectable(store, variant) and act.player_target in (0, 1, 2):
                text += f"（目标：{who(act.player_target)}）"
            ops.append(text)
        elif act.kind == "attack":
            cards = []
            for a in act.attacks:
                actor = who(a.slot)
                kind = "宝具" if a.is_td else CARD_NAMES.get(a.card_type, "指令卡")
                cards.append(f"{actor} {kind}" + ("（暴击）" if a.critical else ""))
            ops.append("出卡：" + ("、".join(cards) if cards else "（未记录）"))
            turns.append({"回合": len(turns) + 1, "操作": ops})
            ops = []
    if ops:
        turns.append({"回合": len(turns) + 1, "操作": ops + ["（之后未记录出卡）"]})
    return turns


def _share_bond(team: ShareTeam, store: FactStore, names: _Names, quest) -> dict | None:
    """按分享的编队与关卡计算每名自有成员的单场羁绊（ADR-038）；关卡无基础羁绊数据时省略。"""
    from server.calc.bond import BondError, BondMember, quest_event_id, team_bond

    if quest is None or not team.quest_id:
        return None
    phase = team.phase or 0
    row = store._conn.execute(
        "SELECT bond FROM quest_phase WHERE quest_id=? AND (phase=? OR ?=0) AND bond > 0 ORDER BY phase DESC LIMIT 1",
        (team.quest_id, phase, phase),
    ).fetchone()
    if row is None:
        return None
    members = [
        BondMember(
            position=m.slot,
            entity_id=None if m.support in SUPPORT_TYPES else m.svt_id,
            support=m.support in SUPPORT_TYPES,
            ce_id=m.ce_id,
            ce_limit_break=m.ce_limit_break,
        )
        for m in team.members
        if m is not None
    ]
    try:
        result = team_bond(
            store,
            row[0],
            members,
            event_id=quest_event_id(store, team.quest_id),
            ce_label=lambda i: names.short(i, "礼装"),
        )
    except BondError:
        return None
    by_pos = {m.slot: m for m in team.members if m is not None}
    return {
        "成员": [
            {"从者": names.short(by_pos[mb.position].svt_id), "单场羁绊": mb.bond}
            for mb in sorted(result.members, key=lambda x: x.position)
        ],
        "合计": sum(mb.bond for mb in result.members),
        "说明": "按分享的编队计算（助战不获得羁绊）；未计入从者活动被动与活动加成",
    }


def _board_start_np(store: FactStore, m: ShareMember) -> tuple[tuple[str, float], ...]:
    """队伍自带的职阶星图 / 冠位强化盘设定中的开场充能（按点亮的格子与养成进度，R6.8）。"""
    e = store.entities.get(m.svt_id)
    if e is None:
        return ()
    stats = dict(m.class_stats)
    out = []
    boards = [(e.class_name, False, m.class_board_squares, "职阶星图")]
    if m.grand and m.grand_board_squares:
        g = store.grand_graph(e.class_name)
        if g is not None:
            boards.append((g.grand_class, True, m.grand_board_squares, "冠位强化盘"))
    for cls, grand, squares, label in boards:
        if not squares:
            continue
        for b in store.board_buffs(cls, grand=grand):
            if b.buff_type != "gainNp":
                continue
            value = b.value_for(set(squares), stats)
            if value:
                out.append((f"{label}「{b.name}」开场", value / 100))
    return tuple(out)


def _grand_bond_active(m: ShareMember) -> bool:
    return m.grand and m.bond_ce_swapped and m.bond_ce is not None


def _grand_extra_ces(m: ShareMember) -> tuple[tuple[int, bool], ...]:
    """冠位从者的第二 / 第三礼装；羁绊礼装改为「冠位接续」时其原效果不再生效。"""
    if not m.grand:
        return ()
    if _grand_bond_active(m):
        return tuple(ce for ce in m.extra_ces if ce[0] != m.bond_ce)
    return m.extra_ces


def _grand_bond_np(store: FactStore, m: ShareMember) -> tuple[tuple[str, float], ...]:
    """冠位从者羁绊礼装改为「冠位接续」时的开场自身充能（数值取自游戏常量引用的技能）。"""
    from server.gamedata.battle_field import GRAND_BOND_NP_KEY

    if not _grand_bond_active(m):
        return ()
    value = store.constant(GRAND_BOND_NP_KEY)
    return (("羁绊礼装改为「冠位接续」开场", value / 100),) if value else ()


def _share_first_turn_np(team: ShareTeam, store: FactStore, names: _Names) -> list[dict] | None:
    """按记录的首回合操作重放充能（R6.2），核对第一次出卡时宝具是否攒够 NP。"""
    from server.calc.np import NP_READY_PCT, NpMember, ReplayAction, replay_first_turn

    first_attack = next((i for i, a in enumerate(team.actions) if a.kind == "attack"), None)
    if first_attack is None:
        return None
    np_members = [
        NpMember(
            position=m.slot,
            entity_id=m.svt_id,
            skill_levels=tuple(m.skill_levels) or (10, 10, 10),
            append2_level=m.append_levels[1] if len(m.append_levels) > 1 else 0,
            ce_id=m.ce_id,
            ce_limit_break=m.ce_limit_break,
            support=m.support in SUPPORT_TYPES,
            extra_ces=_grand_extra_ces(m),
            extra_sources=_board_start_np(store, m) + _grand_bond_np(store, m),
            skill_ids=m.skill_ids,
        )
        for m in team.members
        if m is not None
    ]
    actions = [
        ReplayAction(a.slot, a.skill, a.player_target)
        for a in team.actions[:first_attack]
        if a.kind == "skill" and a.skill is not None
    ]
    result = replay_first_turn(
        store,
        np_members,
        actions,
        mystic_code_id=team.mystic_code_id,
        mystic_code_level=team.mystic_code_level or 10,
        swaps=list(team.replace_members),
    )
    attack = team.actions[first_attack]
    # 出卡记录中的位置是当时的前排位置；重放结果按编队位置给出，按前排顺序对应
    field_order = list(result)
    td_order = [field_order[a.slot] for a in attack.attacks if a.is_td and 0 <= a.slot < len(field_order)]
    rows = []
    for pos, mb in result.items():
        row = {"从者": names.short(mb.entity_id), "NP": f"{mb.total:g}%"}
        if pos in td_order:
            if mb.total >= NP_READY_PCT:  # 99% 即可开宝具
                row["本回合宝具"] = "够"
            elif td_order.index(pos) > 0:  # 同一回合后出的宝具：前面宝具的充能或回收可能补足（这里只核对出卡前）
                row["本回合宝具"] = "出卡前不足 99%，由同回合前面的宝具充能或回收补足"
            else:
                row["本回合宝具"] = "不足 99%，按记录的操作这一回合放不出宝具"
        rows.append(row)
    return rows
