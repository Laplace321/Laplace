"""R5.7 Chaldea 分享链接解析与讲解（ADR-036 方案 B）。

场景 × 缺陷：
- 正例：G 前缀 / 无前缀都能解码；编队、礼装、练度、逐回合操作、换人后站位、选择目标、暴击与区服提示
- 反例：只含编号的链接被当作可解析；损坏或超大数据导致异常或内存耗尽；输出出现内部 ID 或英文；
  同名从者（自己的 + 助战）无法区分；请求 Chaldea 服务器（本模块无任何网络调用）
"""

from __future__ import annotations

import base64
import gzip
import json
import re
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from server.gamedata.content import ContentIngestResult, ingest_content
from server.gamedata.ingest import ingest_servants
from server.gamedata.ir_exec import QueryContext
from server.gamedata.naming import Naming
from server.gamedata.share_link import (
    MAX_DECODED_BYTES,
    ShareLinkError,
    decode_share_link,
    encode_share_data,
    explain_share,
    find_share_links,
    parse_share_team,
)
from server.gamedata.snapshot import SnapshotMeta
from server.gamedata.store import FactStore, build_store
from tests.test_gamedata_query_ir import CN, ENUMS, MEDB, MURAMASA, SUPPORT, TRAITS, _catalog

MYSTIC_CODE = {
    "id": 20,
    "name": "魔术礼装·迦勒底战斗服",
    "maxLv": 10,
    "skills": [
        {"id": 980004, "num": 0, "name": "全体强化", "functions": [{"funcType": "addStateShort"}]},
        {"id": 980005, "num": 0, "name": "Gandr", "functions": [{"funcType": "addStateShort"}]},
        {"id": 980006, "num": 0, "name": "Order Change", "functions": [{"funcType": "replaceMember"}]},
    ],
}
LEAK = re.compile(r"\d{3,}|[A-Za-z]{4,}")
ALLOWED = {"Order", "Change", "Gandr", "Arts", "Buster", "Quick", "Extra", "Chaldea", "Laplace", "Mighty", "Chain"}
ALLOWED |= {"1000", "100"}  # 芙芙 +1000、礼装 Lv.100 是玩家可见数值，不是内部 ID


@pytest.fixture
def share_ctx(tmp_path):
    data = ingest_servants([MEDB, MURAMASA, SUPPORT], cn_names_by_id=CN)
    data.variants[:] = [
        replace(v, name_cn=f"技能{v.num}号" if v.source == "active" else "宝具名") for v in data.variants
    ]
    content = ingest_content(mystic_codes=[MYSTIC_CODE], result=ContentIngestResult())
    content.mystic_codes[:] = [
        replace(m, name_cn=m.name, skills=tuple(replace(s, name_cn=s.name) for s in m.skills))
        for m in content.mystic_codes
    ]
    path = tmp_path / "cn.sqlite"
    build_store(path, data, _catalog(), SnapshotMeta("CN", "t", "h", 1, "now", {}), None, content)
    store = FactStore(path)
    naming = Naming(TRAITS, ENUMS, {"class_name": {"saber": "剑阶", "rider": "骑阶", "caster": "术阶"}})
    yield store, naming
    store.close()


def _svt(svt_id, support="none", ce=None):
    return {
        "svtId": svt_id,
        "limitCount": 4,
        "lv": 90,
        "skillLvs": [10, 9, 8],
        "appendLvs": [0, 10, 0, 0, 0],
        "tdLv": 2,
        "atkFou": 1000,
        "equip1": {"id": ce, "limitBreak": True, "lv": 100} if ce else {},
        "supportType": support,
    }


TEAM = {
    "quest": {"id": 93031101, "phase": 1, "region": "JP"},
    "options": {"mightyChain": True},
    "team": {
        "mysticCode": {"mysticCodeId": 20, "level": 10},
        "onFieldSvts": [_svt(2), _svt(3), _svt(3, support="friend")],
        "backupSvts": [_svt(1), None, None],
    },
    "delegate": {"replaceMemberIndexes": [[1, 0]]},
    "actions": [
        {"type": "skill", "svt": 1, "skill": 1, "options": {"playerTarget": 0}},
        {"type": "skill", "svt": 2, "skill": 0, "options": {}},
        {"type": "skill", "svt": None, "skill": 2, "options": {}},
        {"type": "skill", "svt": 1, "skill": 0, "options": {}},
        {
            "type": "attack",
            "attacks": [
                {"svt": 0, "isTD": True, "critical": False, "cardType": 2},
                {"svt": 1, "isTD": False, "critical": True, "cardType": 1},
            ],
            "options": {},
        },
        {"type": "skill", "svt": 0, "skill": 0, "options": {}},
    ],
    "isCritTeam": True,
}


def _link(data, prefix=True):
    encoded = encode_share_data(data)
    return "https://chaldea.center/laplace/share?data=" + (encoded if prefix else encoded[1:])


# ── 解码 ───────────────────────────────────────────────────


def test_roundtrip_with_and_without_prefix():
    assert decode_share_link(_link(TEAM)) == TEAM
    assert decode_share_link(_link(TEAM, prefix=False)) == TEAM


def test_find_links_in_chat_text():
    text = f"帮我看看这个队（{_link(TEAM)}）怎么打"
    links = find_share_links(text)
    assert len(links) == 1 and decode_share_link(links[0]) == TEAM
    assert find_share_links("https://link.chaldea.center/laplace/share/?id=123") == [
        "https://link.chaldea.center/laplace/share/?id=123"
    ]


def test_id_only_link_explains_what_to_do():
    with pytest.raises(ShareLinkError, match="复制分享链接"):
        decode_share_link("https://link.chaldea.center/laplace/share/?id=123")


@pytest.mark.parametrize("data", ["G!!!not-base64", "G" + base64.urlsafe_b64encode(b"not gzip").decode()])
def test_corrupted_data_is_reported(data):
    with pytest.raises(ShareLinkError):
        decode_share_link("https://chaldea.center/laplace/share?data=" + data)


def test_decompression_bomb_is_rejected():
    bomb = gzip.compress(b"0" * (MAX_DECODED_BYTES + 10), 9)
    data = "G" + base64.urlsafe_b64encode(bomb).decode()
    with pytest.raises(ShareLinkError, match="过大"):
        decode_share_link("https://chaldea.center/laplace/share?data=" + data)


def test_non_team_payload_is_rejected():
    raw = "G" + base64.urlsafe_b64encode(gzip.compress(json.dumps([1, 2]).encode())).decode()
    with pytest.raises(ShareLinkError):
        decode_share_link("https://chaldea.center/laplace/share?data=" + raw)
    with pytest.raises(ShareLinkError, match="没有从者"):
        parse_share_team({"team": {"onFieldSvts": [None, None, None]}})


def test_module_makes_no_network_calls():
    source = Path("server/gamedata/share_link.py").read_text(encoding="utf-8")
    assert not re.search(r"\b(requests|httpx|urllib\.request|aiohttp)\b", source)


# ── 讲解 ───────────────────────────────────────────────────


def test_explain_team_and_turns(share_ctx):
    store, naming = share_ctx
    view = explain_share(parse_share_team(TEAM), store, naming)
    assert view["魔术礼装"] == "魔术礼装·迦勒底战斗服（等级10）"
    assert [m["从者"] for m in view["编队"]] == ["千子村正（剑阶）", "梅林（术阶）", "梅林（术阶）", "女王梅芙（骑阶）"]
    assert view["编队"][0]["练度"].startswith("Lv.90，灵基第4阶段，技能 10/9/8，宝具等级2")
    assert view["编队"][2]["来源"] == "助战"
    turn1, turn2 = view["回合"]
    ops = turn1["操作"]
    assert ops[0] == "梅林（自己的）：技能2「技能2号」（目标：千子村正）"  # 单体充能可选目标
    assert ops[1] == "梅林（助战）：技能1「技能1号」"  # 全体效果不写目标
    assert ops[2] == "御主技能3「Order Change」：梅林（自己的） 换下，女王梅芙 上场"
    assert ops[3] == "女王梅芙：技能1「技能1号」"  # 换人后前排第 2 位是梅芙
    assert ops[4] == "出卡：千子村正 宝具、女王梅芙 Arts（暴击）"
    assert turn2["操作"] == ["千子村正：技能1「技能1号」", "（之后未记录出卡）"]
    assert "这套队伍依赖暴击" in view["说明"][0]


def test_explain_has_no_internal_ids_or_english(share_ctx):
    store, naming = share_ctx
    text = json.dumps(explain_share(parse_share_team(TEAM), store, naming), ensure_ascii=False)
    leaks = [w for w in LEAK.findall(text) if w not in ALLOWED]
    assert leaks == []
    assert "93031101" not in text  # 关卡 ID 不外露（本地找不到时给中文说明）


def test_unknown_entities_get_placeholders_not_ids(share_ctx):
    store, naming = share_ctx
    team = json.loads(json.dumps(TEAM))
    team["team"]["onFieldSvts"][0] = _svt(999999, ce=8888888)
    team["team"]["mysticCode"]["mysticCodeId"] = 777
    view = explain_share(parse_share_team(team), store, naming)
    text = json.dumps(view, ensure_ascii=False)
    assert "未收录的从者" in text and "未收录的礼装" in text and view["魔术礼装"] == "未收录的魔术礼装"
    assert "999999" not in text and "8888888" not in text and "777" not in text


def test_missing_in_cn_is_flagged(share_ctx, tmp_path):
    store, naming = share_ctx
    jp_data = ingest_servants(
        [MEDB, MURAMASA, SUPPORT, {**MURAMASA, "id": 5, "collectionNo": 500}], cn_names_by_id={5: "新从者"}
    )
    jp_path = tmp_path / "jp.sqlite"
    build_store(jp_path, jp_data, _catalog(), SnapshotMeta("JP", "t", "h", 1, "now", {}))
    jp = FactStore(jp_path)
    try:
        team = json.loads(json.dumps(TEAM))
        team["team"]["backupSvts"][1] = _svt(5)
        view = explain_share(parse_share_team(team), store, naming, {"JP": jp})
        assert view["国服尚未实装"] == ["新从者（剑阶）"]
    finally:
        jp.close()


# ── L6 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_routes_share_link_to_explanation(share_ctx, monkeypatch):
    from server import pipeline

    store, naming = share_ctx
    ctx = QueryContext({"CN": store}, _catalog(), namings={"CN": naming})
    prompts: list[str] = []

    async def classify(**_kwargs):
        return {"pipeline": "C", "confidence": 0.9, "_model": "c", "_usage": {}}

    async def gen(**kwargs):
        prompts.append(kwargs["user_message"])
        return {"text": "讲解", "_model": "g", "_usage": {}}

    with (
        patch("server.nodes.classify.chat_completion", side_effect=classify),
        patch("server.nodes.share_link.get_query_context", return_value=ctx),
        patch("server.nodes.generate.chat_completion", side_effect=gen),
    ):
        resp = await pipeline.handle_skill_mode(user_message=f"这个队怎么打 {_link(TEAM)}", trace_id="t-share")
    assert resp.reply == "讲解"
    assert "Order Change" in prompts[0] and "女王梅芙 上场" in prompts[0]
    assert "svtId" not in prompts[0] and "onFieldSvts" not in prompts[0]


REAL_DB = Path(__file__).resolve().parents[1] / "server" / "data" / "gamedata_CN.sqlite"


@pytest.mark.skipif(not REAL_DB.exists(), reason="未构建本地事实库")
def test_real_team_on_cn_store():
    from server.gamedata.ir_eval import default_context
    from server.gamedata.query import find_quests

    ctx = default_context()
    cn = ctx.stores["CN"]
    try:
        if cn.mystic_code(20) is None:
            pytest.skip("本地事实库尚未包含魔术礼装（需重新构建）")
        quest = find_quests(cn, name_contains="冠位解放战〔剑士〕", limit=1)[0]
        team = json.loads(json.dumps(TEAM))
        team["quest"]["id"] = quest.id
        team["team"]["onFieldSvts"] = [_svt(104900, ce=9400480), _svt(503900), _svt(503900, support="friend")]
        team["team"]["backupSvts"] = [_svt(501900), None, None]
        view = explain_share(parse_share_team(team), cn, ctx.namings["CN"], {"JP": ctx.stores.get("JP")})
        assert view["关卡"]["名称"] == "冠位解放战〔剑士〕"
        assert view["编队"][0]["礼装"] == "黑之圣杯（满破，Lv.100）"
        ops = view["回合"][0]["操作"]
        assert ops[2] == "御主技能3「Order Change」：斯卡哈·斯卡蒂（自己的） 换下，诸葛孔明〔埃尔梅罗Ⅱ世〕 上场"
    finally:
        for store in ctx.stores.values():
            store.close()


# ── 冠位从者羁绊礼装改为「冠位接续」（开场 NP，2026-11-29 修复） ──


class _ConstStore:
    def __init__(self, values):
        self._values = values

    def constant(self, key):
        return self._values.get(key)


def _grand_raw(swapped: bool, equip2=9304750):
    raw = _svt(2, ce=9400480)
    raw.update(
        grandSvt=True,
        equip2={"id": equip2, "limitBreak": True, "lv": 80} if equip2 else {},
        equip3={"id": 9403520, "limitBreak": True, "lv": 15},
        classBoardData={"grandBondEquipSkillChange": swapped},
    )
    return raw


def test_grand_bond_ce_swap_gives_start_np_and_drops_bond_effect():
    from server.gamedata.share_link import _grand_bond_np, _grand_extra_ces, _member

    store = _ConstStore({"GRAND_FRIENDSHIP_EQUIP_NP": 5000})
    swapped = _member(0, _grand_raw(True))
    assert _grand_bond_np(store, swapped) == (("羁绊礼装改为「冠位接续」开场", 50.0),)
    assert _grand_extra_ces(swapped) == ((9403520, True),)  # 羁绊礼装原效果不再计入

    kept = _member(0, _grand_raw(False))
    assert _grand_bond_np(store, kept) == ()
    assert _grand_extra_ces(kept) == ((9304750, True), (9403520, True))

    no_bond = _member(0, _grand_raw(True, equip2=None))
    assert _grand_bond_np(store, no_bond) == ()  # 没装羁绊礼装就不能改

    not_grand = _member(0, {**_grand_raw(True), "grandSvt": False})
    assert _grand_bond_np(store, not_grand) == () and _grand_extra_ces(not_grand) == ()

    assert _grand_bond_np(_ConstStore({}), swapped) == ()  # 事实库缺少该常量时不臆造数值


def test_grand_bond_start_np_parsed_from_game_skill():
    from server.gamedata.battle_field import grand_bond_start_np

    skill = {
        "functions": [
            {"funcType": "gainNp", "funcTargetType": "self", "svals": [{"Value": 5000}]},
            {"funcType": "gainNp", "funcTargetType": "ptAll", "svals": [{"Value": 1000}]},
        ]
    }
    assert grand_bond_start_np(skill) == 5000
    assert grand_bond_start_np({"functions": []}) is None
    assert grand_bond_start_np(None) is None


def test_grand_member_view_lists_extra_ces(share_ctx):
    from server.gamedata.share_link import _member, _member_view, _Names

    store, naming = share_ctx
    view = _member_view(_member(0, _grand_raw(True)), _Names(store, naming))
    assert view["冠位从者"].startswith("是")
    assert len(view["冠位礼装"]) == 2
    assert "冠位接续" in view["冠位礼装"][0] and "冠位接续" not in view["冠位礼装"][1]
    assert "冠位礼装" not in _member_view(_member(0, _svt(2)), _Names(store, naming))
