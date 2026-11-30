"""事实库构建流程：变更检测 → 拉取 → 导入 → 原子发布。"""

from __future__ import annotations

import gc
import json
from pathlib import Path

from server.gamedata.catalog import EffectCatalog
from server.gamedata.constants import CONSTANT_FILES, ingest_constants
from server.gamedata.content import ingest_content
from server.gamedata.event_names import build_event_names
from server.gamedata.ingest import add_manual_aliases, cn_name_map, ingest_equips, ingest_servants
from server.gamedata.mooncell import (
    event_pages_path,
    fetch_event_pages,
    fetch_mooncell_names,
    fetch_servant_page_nicknames,
    load_mooncell_names,
)
from server.gamedata.quests import ingest_quests, select_detail_phases
from server.gamedata.snapshot import (
    RAW_DIR,
    TRIGGER_FILE,
    fetch_quest_phases,
    fetch_snapshot,
    fetch_trigger_skills_recursive,
    load_content_file,
    load_quest_phases,
    load_snapshot,
    load_wars,
    write_trigger_file,
)
from server.gamedata.store import PARSER_VERSION, FactStore, build_store

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def default_db_path(region: str) -> Path:
    return DATA_DIR / f"gamedata_{region}.sqlite"


def cn_names_from_store(region: str) -> tuple[dict[tuple[str, int], str], dict[int, str]]:
    """国服官方中文名：国服库直接取自身名称；其他区服读取已构建的国服库按 ID 关联（国服未实装的保持空）。

    返回 ({(来源, 技能/宝具 ID): 名称}, {道具 ID: 名称})。国服库不存在时返回空映射。
    """
    path = default_db_path("CN")
    if region == "CN" or not path.exists():
        return {}, {}
    import sqlite3

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        skills = {(s, i): n for s, i, n in conn.execute("SELECT source, id, name FROM skill_variant") if n}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_np_variant'").fetchone():
            skills.update({(s, i): n for s, i, n in conn.execute("SELECT source, id, name FROM query_np_variant") if n})
        items = {i: n for i, n in conn.execute("SELECT id, name FROM item") if n}
    except sqlite3.Error:
        return {}, {}
    finally:
        conn.close()
    return skills, items


def _apply_cn_names(region: str, data, content) -> None:
    from dataclasses import replace

    skills, items = cn_names_from_store(region)
    if region == "CN":
        data.variants[:] = [replace(v, name_cn=v.name) for v in data.variants]
        data.query_np_variants[:] = [replace(v, name_cn=v.name) for v in data.query_np_variants]
        content.items[:] = [replace(i, name_cn=i.name) for i in content.items]
        content.mystic_codes[:] = [
            replace(m, name_cn=m.name, skills=tuple(replace(sk, name_cn=sk.name) for sk in m.skills))
            for m in content.mystic_codes
        ]
        return
    data.variants[:] = [replace(v, name_cn=skills.get((v.source, v.id))) for v in data.variants]
    data.query_np_variants[:] = [replace(v, name_cn=skills.get((v.source, v.id))) for v in data.query_np_variants]
    content.items[:] = [replace(i, name_cn=items.get(i.id)) for i in content.items]
    mc_names, mc_skill_names = _cn_mystic_code_names()
    content.mystic_codes[:] = [
        replace(
            m,
            name_cn=mc_names.get(m.id),
            skills=tuple(replace(sk, name_cn=mc_skill_names.get(sk.skill_id)) for sk in m.skills),
        )
        for m in content.mystic_codes
    ]


def _cn_mystic_code_names() -> tuple[dict[int, str], dict[int, str]]:
    """国服库的魔术礼装与技能中文名（按 ID 关联；国服库缺失或为旧库时返回空映射）。"""
    path = default_db_path("CN")
    if not path.exists():
        return {}, {}
    import sqlite3

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT id, name, skills FROM mystic_code").fetchall()
    except sqlite3.Error:
        return {}, {}
    finally:
        conn.close()
    names = {i: n for i, n, _ in rows if n}
    skill_names = {sk["skill_id"]: sk["name"] for _, _, raw in rows for sk in json.loads(raw) if sk.get("name")}
    return names, skill_names


CATALOG_INPUTS = (
    KNOWLEDGE_DIR / "effect_schema.json",
    KNOWLEDGE_DIR / "value_units.json",
    KNOWLEDGE_DIR / "enum_names.json",
    CONFIG_DIR / "effect_overrides.json",
    CONFIG_DIR / "effect_semantics.json",
    CONFIG_DIR / "effect_query_presets.json",
    CONFIG_DIR / "quest_sync.json",
    CONFIG_DIR / "entity_aliases.json",
    CONFIG_DIR / "quest_terms.json",
    CONFIG_DIR / "event_aliases.json",
    CONFIG_DIR / "progress_effects.json",
)


def catalog_fingerprint() -> str:
    """效果目录与同步范围配置的指纹：配置变化时即使上游数据未变也要重建（效果标签在构建时物化）。"""
    import hashlib

    digest = hashlib.sha256()
    for path in CATALOG_INPUTS:
        digest.update(path.name.encode())
        digest.update(path.read_bytes() if path.exists() else b"-")
    return digest.hexdigest()[:16]


def built_fingerprint(region: str) -> str | None:
    path = default_db_path(region)
    if not path.exists():
        return None
    try:
        store = FactStore(path)
    except Exception:
        return None
    try:
        return (store.snapshot().get("built_stats") or {}).get("catalog_fingerprint")
    except Exception:
        return None
    finally:
        store.close()


def built_parser_version(region: str) -> str | None:
    """现有事实库的解析器版本；没有库或无法读取时返回 None。"""
    path = default_db_path(region)
    if not path.exists():
        return None
    try:
        store = FactStore(path)
    except Exception:
        return None
    try:
        return store.snapshot().get("parser_version")
    except Exception:
        return None
    finally:
        store.close()


def _trigger_types() -> list[str]:
    schema = json.loads((KNOWLEDGE_DIR / "effect_schema.json").read_text(encoding="utf-8"))
    return schema.get("triggerBuffTypes", [])


def _build_quests(region: str, fetch: bool, force: bool):
    """返回 (关卡导入结果或 None, 本次新拉取的阶段数)。"""
    wars = load_wars(region, RAW_DIR)
    if not wars:
        print("快照中没有 nice_war.json，跳过关卡数据（使用 --fetch 下载）")
        return None, 0, []
    config = json.loads((CONFIG_DIR / "quest_sync.json").read_text(encoding="utf-8"))
    pairs = select_detail_phases(wars, config, region)
    fetched = 0
    if fetch:
        fetched, failed = fetch_quest_phases(
            pairs, region, RAW_DIR, force=force, workers=int(config.get("requestWorkers", 4))
        )
        print(f"关卡阶段明细：范围 {len(pairs)}，本次拉取 {fetched}，失败 {len(failed)}")
    return ingest_quests(wars, load_quest_phases(pairs, region, RAW_DIR), pairs), fetched, pairs


def _drop_details(region: str, pairs: list[tuple[int, int]]) -> tuple[dict, str]:
    """掉落统计：优先本区服；国服导出没有掉落统计时，用相同关卡 ID 的日服统计并标注来源区服。"""
    details = load_quest_phases(pairs, region, RAW_DIR)
    if any(d.get("drops") for d in details.values()) or region == "JP":
        return details, region
    jp = load_quest_phases(pairs, "JP", RAW_DIR)
    return (jp, "JP") if any(d.get("drops") for d in jp.values()) else (details, region)


def _battle_field(region: str, fetch: bool, force: bool, pairs, content) -> None:
    """R6.8 战斗外增益：职阶星图 / 冠位强化盘、冠位从者加成、关卡场地效果（按需拉取场地 AI）。"""
    from server.gamedata.battle_field import field_ai_refs, parse_class_boards, parse_field_buffs, parse_grand_graphs
    from server.gamedata.snapshot import fetch_field_ais, load_field_ais

    content.board_buffs = parse_class_boards(load_content_file(region, "nice_class_board.json"))
    content.grand_graphs = parse_grand_graphs(load_content_file(region, "nice_grand_graph.json"))
    phase_ais = field_ai_refs(load_quest_phases(pairs or [], region, RAW_DIR))
    ids = {i for v in phase_ais.values() for i, _raid in v}
    if fetch and ids:
        fetched, failed = fetch_field_ais(ids, region, RAW_DIR, force=force)
        print(f"场地效果：{len(ids)} 个，本次拉取 {fetched}，失败 {len(failed)}")
    content.field_buffs = parse_field_buffs(phase_ais, load_field_ais(ids, region, RAW_DIR))
    _grand_bond_np(region, fetch, force, content)
    _progress_effects(region, fetch, force, content)


def _progress_effects(region: str, fetch: bool, force: bool, content) -> None:
    """活动进度效果（终章决断战）：按配置中的进度技能编号拉取技能，解析施加在敌方的 Buff。"""
    from server.gamedata.battle_field import parse_progress_skill
    from server.gamedata.snapshot import fetch_skill_cached, load_skill_cached

    path = CONFIG_DIR / "progress_effects.json"
    if not path.exists():
        return
    for group, cfg in json.loads(path.read_text(encoding="utf-8")).items():
        if group.startswith("_") or not isinstance(cfg, dict):
            continue
        for count, skill_id in (cfg.get("进度技能") or {}).items():
            skill = fetch_skill_cached(int(skill_id), region, RAW_DIR, force=force) if fetch else None
            buffs = parse_progress_skill(group, int(count), skill or load_skill_cached(int(skill_id), region, RAW_DIR))
            if not buffs:
                print(f"{group} 进度技能 {skill_id} 未取得，已击破 {count} 时的效果缺失")
            content.progress_buffs.extend(buffs)
        for p in cfg.get("据点") or []:
            content.progress_quests.append((group, int(p["决断战"]), f"第{p['编号']}柱"))


def _grand_bond_np(region: str, fetch: bool, force: bool, content) -> None:
    """冠位从者羁绊礼装可改为「冠位接续」技能（开场自身充能），数值取自游戏常量引用的技能，存为派生常量。"""
    from server.gamedata.battle_field import GRAND_BOND_NP_KEY, GRAND_BOND_SKILL_KEY, grand_bond_start_np
    from server.gamedata.snapshot import fetch_skill_cached, load_skill_cached

    consts = content.constants
    skill_id = consts.values.get(GRAND_BOND_SKILL_KEY) if consts else None
    if not skill_id:
        return
    skill = fetch_skill_cached(skill_id, region, RAW_DIR, force=force) if fetch else None
    value = grand_bond_start_np(skill or load_skill_cached(skill_id, region, RAW_DIR))
    if value:
        consts.values[GRAND_BOND_NP_KEY] = value
    else:
        print(f"冠位接续技能 {skill_id} 未取得或无开场充能，分享队伍重放不计入")


def build_region(region: str, fetch: bool, force: bool, refresh_triggers: bool = False) -> dict | None:
    """检测变化、拉取并构建一个区服的事实库。返回构建统计；数据无变化而跳过构建时返回 None。"""
    trigger_types = _trigger_types()
    if fetch:
        meta, changed = fetch_snapshot(region, RAW_DIR, force=force, trigger_types=trigger_types)
        print(f"快照 {region} hash={meta.info_hash} dataVer={meta.data_ver} {'已更新' if changed else '无变化'}")
    mooncell_changed, mooncell_error = False, None
    if fetch:
        try:
            mooncell_changed = any(fetch_mooncell_names(RAW_DIR, force=force).values())
            mooncell_changed = fetch_servant_page_nicknames(RAW_DIR, force=force) or mooncell_changed
            mooncell_changed = fetch_event_pages(RAW_DIR, force=force) or mooncell_changed
        except Exception as exc:  # Mooncell 不可用不阻塞构建，沿用缓存并在统计中上报
            mooncell_error = f"{type(exc).__name__}: {exc}"
            print(f"Mooncell 同步失败，沿用缓存: {mooncell_error}")
    quests, new_phases, pairs = _build_quests(region, fetch, force)
    unchanged = fetch and not changed and not new_phases and not mooncell_changed
    fingerprint = catalog_fingerprint()
    same_code = built_parser_version(region) == PARSER_VERSION and built_fingerprint(region) == fingerprint
    if unchanged and same_code and not force:
        print("数据未变化，跳过构建")
        return None
    snap = load_snapshot(region, RAW_DIR)
    if refresh_triggers or not (RAW_DIR / region / TRIGGER_FILE).exists():
        # 手工放置的快照缺少子技能文件时补拉（含礼装与多层触发）
        print("补拉条件触发子技能...")
        found, missing = fetch_trigger_skills_recursive([*snap.servants, *snap.equips], trigger_types, region)
        write_trigger_file(RAW_DIR / region, found, missing)
        snap = load_snapshot(region, RAW_DIR)
    mappings = json.loads((KNOWLEDGE_DIR / "mappings.json").read_text(encoding="utf-8"))
    catalog = EffectCatalog.load_default(snap.buff_actions)
    mooncell = load_mooncell_names(RAW_DIR)
    data = ingest_servants(
        snap.servants,
        cn_name_map(mappings),
        trigger_skills=snap.trigger_skills,
        trigger_types=trigger_types,
        cn_names_by_id=snap.cn_names_by_id,
        mooncell=mooncell,
    )
    ingest_equips(
        snap.equips,
        cn_names_by_id=snap.cn_names_by_id,
        trigger_skills=snap.trigger_skills,
        trigger_types=trigger_types,
        result=data,
        mooncell=mooncell,
    )
    alias_path = CONFIG_DIR / "entity_aliases.json"
    if alias_path.exists():
        add_manual_aliases(data, json.loads(alias_path.read_text(encoding="utf-8")))
    content = ingest_content(servants=snap.servants)  # 从者素材需求，需在释放原始数据前提取
    meta = snap.meta
    del snap  # 原始 JSON 占用大部分内存，导入完成后尽早释放（线上机器内存有限）
    gc.collect()
    # 内容域导出体积大（活动约 43 MB），逐个加载、导入后立即释放，控制峰值内存
    ingest_content(wars=load_wars(region, RAW_DIR), result=content)
    for key, name in (
        ("events", "nice_event.json"),
        ("gachas", "nice_gacha.json"),
        ("items", "nice_item.json"),
        ("mystic_codes", "nice_mystic_code.json"),
    ):
        ingest_content(**{key: load_content_file(region, name)}, result=content)
        gc.collect()
    pages_path = event_pages_path(RAW_DIR)
    pages = json.loads(pages_path.read_text(encoding="utf-8")).get("pages", {}) if pages_path.exists() else {}
    content.event_refs, content.event_aliases = build_event_names(region, RAW_DIR, pages)
    del pages
    gc.collect()
    content.constants = ingest_constants({name: load_content_file(region, name) for name in CONSTANT_FILES})
    _battle_field(region, fetch, force, pairs, content)
    drop_details, drop_region = _drop_details(region, pairs)
    ingest_content(phase_details=drop_details, result=content)
    del drop_details
    gc.collect()
    _apply_cn_names(region, data, content)
    extra = {"mooncell_revisions": mooncell.revisions, "catalog_fingerprint": fingerprint}
    if mooncell_error:
        extra["mooncell_error"] = mooncell_error
    return build_store(default_db_path(region), data, catalog, meta, quests, content, drop_region, extra)
