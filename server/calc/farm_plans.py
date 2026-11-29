"""配队预算：本机批量计算 → 结果包 → 发布到服务器 → 在线检索（L5 / L4，R6.7，ADR-040）。

结果包 ``server/data/farm_plans_{区服}.sqlite``：
- meta：区服、事实库快照指纹（含借用敌人的日服快照）、解析器版本、规则指纹、计算时间
- quest：关卡、阶段、状态（有解 / 无解）、候选数、最高预筛比值
- plan：每个关卡**全部成立的编队**（成员、排序键、每回合操作的中文视图），在线按「指定从者」过滤

命令：
    python -m server.calc.farm_plans build --region CN [--limit N] [--force]
    python -m server.calc.farm_plans publish --region CN --host <ssh 主机别名> [--remote-dir /opt/laplace/server/data]
    python -m server.calc.farm_plans status --region CN
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from server.gamedata.store import FactStore

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "server" / "data"
CONFIG_DIR = ROOT / "server" / "config"
WHITELIST = CONFIG_DIR / "farm_whitelist.json"
RULE_FILES = (CONFIG_DIR / "farm_supports.json",)  # 只影响编队结果的规则；白名单与用语只决定算哪些关卡
UPCOMING_SECONDS = 7 * 86400
BATCH_CANDIDATES = 40
BATCH_PER_CANDIDATE = 3.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS quest (
    quest_id INTEGER PRIMARY KEY, phase INTEGER, name TEXT, status TEXT, candidates INTEGER,
    best_margin REAL, computed_at TEXT, fingerprint TEXT
);
CREATE TABLE IF NOT EXISTS plan (
    quest_id INTEGER, rank INTEGER, attacker INTEGER, members TEXT, mystic_code INTEGER, rank_key TEXT, view TEXT
);
CREATE INDEX IF NOT EXISTS idx_plan_quest ON plan (quest_id);
"""


def plans_path(region: str, root: Path = DATA_DIR) -> Path:
    return root / f"farm_plans_{region}.sqlite"


def rules_fingerprint() -> str:
    h = hashlib.sha256()
    for p in RULE_FILES:
        h.update(p.read_bytes() if p.exists() else b"")
    return h.hexdigest()[:12]


def data_fingerprint(store: FactStore, enemy_store: FactStore | None) -> str:
    snap = store.snapshot()
    parts = [snap.get("region", ""), snap.get("info_hash", ""), snap.get("parser_version", "")]
    if enemy_store is not None:
        es = enemy_store.snapshot()
        parts += [es.get("info_hash", ""), es.get("parser_version", "")]
    return "/".join(str(x) for x in parts) + "/" + rules_fingerprint()


# ── 白名单 ──────────────────────────────────────────────────


def whitelist_quests(store: FactStore, *, jp_store: FactStore | None = None, now: int | None = None) -> list[int]:
    """白名单关卡 ID。「来源：日服」的规则按日服关卡列表选取（国服预算也覆盖日服已实装的活动）。"""
    from server.gamedata.event_names import QUEST_EVENT_TYPES, _ref, farming_quests
    from server.gamedata.quest_terms import matches

    cfg = json.loads(WHITELIST.read_text(encoding="utf-8"))
    ts = int(time.time()) if now is None else now
    ids: set[int] = set(int(x) for x in cfg.get("关卡ID", []))
    jp = jp_store or store
    for rule in cfg.get("规则", []):
        if rule.get("启用") is False:
            continue
        src = jp if rule.get("来源") == "日服" else store
        if rule.get("活动最终本"):
            for (eid,) in src._conn.execute("SELECT event_id FROM event_ref"):
                ref = _ref(src, eid)
                if ref is None or ref.type not in QUEST_EVENT_TYPES:
                    continue
                quests = farming_quests([src], ref)
                if quests:
                    ids.add(quests[0].id)
            continue
        for (qid,) in src._conn.execute("SELECT id FROM quest"):
            q = src.quest(qid)
            if q is None:
                continue
            if rule.get("类别") and not any(matches(q, c) for c in rule["类别"]):
                continue
            if rule.get("推荐等级") and q.recommend_lv not in rule["推荐等级"]:
                continue
            if rule.get("战争名包含") and not any(w in (q.war_name or "") for w in rule["战争名包含"]):
                continue
            if rule.get("仅当前开放") and not (q.opened_at <= ts + UPCOMING_SECONDS and ts <= q.closed_at):
                continue
            ids.add(q.id)
    return sorted(ids)


def is_hard_quest(quest) -> bool:
    """难关（90++、高难、冠位戴冠战）：白名单外不做现场计算。"""
    from server.gamedata.quest_terms import matches

    cfg = json.loads(WHITELIST.read_text(encoding="utf-8"))
    if any(matches(quest, c) for c in cfg.get("难关类别", [])):
        return True
    return any(w in (quest.war_name or "") or w in (quest.original_name or "") for w in cfg.get("难关战争名包含", []))


# ── 批量计算 ────────────────────────────────────────────────


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    return conn


def build(region: str, *, limit: int | None = None, force: bool = False, out: Path | None = None) -> dict:
    from server.calc import farm_recommend
    from server.calc.damage_view import quest_waves
    from server.calc.farm_recommend import candidates, rank_key
    from server.calc.farm_view import quest_field_traits, result_view
    from server.gamedata.runtime import get_query_context

    ctx = get_query_context()
    store, naming = ctx.stores[region], ctx.namings[region]
    enemy_store = ctx.stores.get("JP") if region != "JP" else None
    fingerprint = data_fingerprint(store, enemy_store)
    path = out or plans_path(region)
    tmp = path.with_suffix(".building.sqlite")
    if tmp.exists():
        tmp.unlink()
    if path.exists():
        tmp.write_bytes(path.read_bytes())  # 增量：沿用已算且指纹相同的关卡
    conn = _connect(tmp)
    done = (
        {r[0] for r in conn.execute("SELECT quest_id FROM quest WHERE fingerprint=?", (fingerprint,))}
        if not force
        else set()
    )
    targets = whitelist_quests(store, jp_store=ctx.stores.get("JP"))
    if limit:
        targets = targets[:limit]
    cfg = farm_recommend.load_templates()
    order = cfg.get("排序", [])
    stats = {"total": len(targets), "computed": 0, "skipped": 0, "solved": 0}
    for i, qid in enumerate(targets, 1):
        if qid in done:
            stats["skipped"] += 1
            continue
        q = store.quest(qid) or (enemy_store.quest(qid) if enemy_store else None)
        if q is None:
            continue
        phase = max(q.phases_with_enemies or q.phases or (1,))
        waves_map = quest_waves(store, qid, phase) or (quest_waves(enemy_store, qid, phase) if enemy_store else {})
        conn.execute("DELETE FROM plan WHERE quest_id=?", (qid,))
        if not waves_map:
            conn.execute(
                "INSERT OR REPLACE INTO quest VALUES (?,?,?,?,?,?,?,?)",
                (qid, phase, q.name or q.spot_name, "无敌人明细", 0, 0.0, _now(), fingerprint),
            )
            continue
        waves = [waves_map[w] for w in sorted(waves_map)]
        traits = quest_field_traits(store, qid, phase, enemy_store)
        t0 = time.monotonic()
        pool = candidates(store, waves, top=BATCH_CANDIDATES, quest_traits=traits)
        recs = _solve_all(store, waves, pool, traits)
        recs.sort(key=lambda r: rank_key(store, r, order))
        for rank, r in enumerate(recs, 1):
            view = result_view(store, naming, r.candidate.team, r.result)
            members = [f.entity_id for f in r.candidate.team]
            conn.execute(
                "INSERT INTO plan VALUES (?,?,?,?,?,?,?)",
                (
                    qid,
                    rank,
                    r.candidate.attacker,
                    json.dumps(members),
                    r.mystic_code_id,
                    json.dumps(rank_key(store, r, order)),
                    json.dumps(
                        {"配法": r.candidate.template, "编队": _team_view(store, naming, r)} | view, ensure_ascii=False
                    ),
                ),
            )
        conn.execute(
            "INSERT OR REPLACE INTO quest VALUES (?,?,?,?,?,?,?,?)",
            (
                qid,
                phase,
                q.name or q.spot_name,
                "有解" if recs else "无解",
                len(pool),
                max((c.margin for c in pool), default=0.0),
                _now(),
                fingerprint,
            ),
        )
        conn.commit()
        stats["computed"] += 1
        stats["solved"] += bool(recs)
        print(
            f"[{i}/{len(targets)}] {q.name or q.spot_name}：{len(recs)} 套成立（{time.monotonic() - t0:.0f} 秒）",
            flush=True,
        )
    meta = {
        "region": region,
        "fingerprint": fingerprint,
        "built_at": _now(),
        "rules": rules_fingerprint(),
        "data": json.dumps(store.snapshot().get("info_hash")),
    }
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", meta.items())
    # 白名单外的旧结果删除
    keep = ",".join(str(x) for x in targets) or "0"
    conn.execute(f"DELETE FROM plan WHERE quest_id NOT IN ({keep})")
    conn.execute(f"DELETE FROM quest WHERE quest_id NOT IN ({keep})")
    conn.commit()
    conn.close()
    tmp.replace(path)
    return stats


def _solve_all(store, waves, pool, traits):
    from server.calc.battle import Simulator
    from server.calc.farm_recommend import Recommendation, load_templates
    from server.calc.farm_view import start_np

    out = []
    seen: set[tuple] = set()
    for cand in pool:
        key = tuple(sorted(f.entity_id for f in cand.team[:3]))
        if key in seen or cand.margin * 1.8 < 1:
            continue
        for mc_id in load_templates().get("mysticCodes", []):
            mc = store.mystic_code(mc_id)
            if mc is None:
                continue
            sim = Simulator(
                store,
                cand.team,
                waves,
                mystic_code=mc,
                start_np={f.position: start_np(store, f, traits) for f in cand.team},
                time_limit=BATCH_PER_CANDIDATE,
                quest_traits=traits,
            )
            if not sim._np_reachable(sim.initial()):
                continue
            result = sim.solve()
            if result.success:
                out.append(Recommendation(cand, mc_id, result))
                seen.add(key)
                break
    return out


def _team_view(store, naming, rec) -> list[str]:
    from server.calc.np_view import POSITIONS
    from server.gamedata.entity_view import entity_label

    return [
        f"{POSITIONS[f.position]}：{entity_label(store.entities[f.entity_id], naming)}"
        + (f"（宝具{f.np_level}）" if f.position == 0 and f.np_level > 1 else "")
        + (f"，礼装「{store.entities[f.ce_id].name_cn or '礼装'}」（满级）" if f.ce_id else "")
        for f in rec.candidate.team
    ]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ── 在线检索 ────────────────────────────────────────────────

_cache: dict[str, tuple[float, sqlite3.Connection]] = {}


def _open(region: str, root: Path = DATA_DIR) -> sqlite3.Connection | None:
    path = plans_path(region, root)
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    cached = _cache.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]  # 发布会替换文件（mtime 变化）→ 自动重新打开
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    _cache[str(path)] = (mtime, conn)
    return conn


def lookup(region: str, quest_id: int, *, must_use: set[int] | None = None, limit: int = 3, root: Path = DATA_DIR):
    """返回 None（未预算）或 {"状态", "编队": [...], "计算时间", "指纹"}。"""
    conn = _open(region, root)
    if conn is None:
        return None
    row = conn.execute(
        "SELECT status, computed_at, fingerprint, best_margin FROM quest WHERE quest_id=?", (quest_id,)
    ).fetchone()
    if row is None:
        return None
    plans = []
    for members, view in conn.execute("SELECT members, view FROM plan WHERE quest_id=? ORDER BY rank", (quest_id,)):
        if must_use and not must_use <= set(json.loads(members)):
            continue
        plans.append(json.loads(view))
        if len(plans) >= limit:
            break
    return {"状态": row[0], "编队": plans, "计算时间": row[1], "指纹": row[2], "最高比值": row[3]}


def is_stale(fingerprint: str, store: FactStore, enemy_store: FactStore | None) -> bool:
    return fingerprint != data_fingerprint(store, enemy_store)


# ── 发布 ────────────────────────────────────────────────────


def publish(region: str, host: str, remote_dir: str) -> None:
    """经 SSH 上传结果包：先传临时文件，再在服务器上原子改名（服务器只读，不参与计算）。"""
    path = plans_path(region)
    if not path.exists():
        raise SystemExit(f"没有结果包 {path}，先运行 build")
    remote_tmp = f"{remote_dir}/.{path.name}.uploading"
    subprocess.run(["scp", "-q", str(path), f"{host}:{remote_tmp}"], check=True)
    subprocess.run(["ssh", host, f"mv -f {remote_tmp} {remote_dir}/{path.name}"], check=True)
    print(f"已发布 {path.name} → {host}:{remote_dir}")


def status(region: str) -> None:
    conn = _open(region)
    if conn is None:
        print("没有结果包")
        return
    meta = dict(conn.execute("SELECT key, value FROM meta"))
    counts = dict(conn.execute("SELECT status, COUNT(*) FROM quest GROUP BY status"))
    plans = conn.execute("SELECT COUNT(*) FROM plan").fetchone()[0]
    print(json.dumps({"meta": meta, "关卡": counts, "编队": plans}, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.calc.farm_plans", description="配队预算（ADR-040）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="本机批量计算白名单关卡")
    b.add_argument("--region", choices=["CN", "JP"], default="CN")
    b.add_argument("--limit", type=int)
    b.add_argument("--force", action="store_true", help="忽略指纹，全部重算")
    p = sub.add_parser("publish", help="上传结果包到服务器")
    p.add_argument("--region", choices=["CN", "JP"], default="CN")
    p.add_argument("--host", required=True, help="SSH 主机别名（~/.ssh/config）")
    p.add_argument("--remote-dir", default="/opt/laplace/server/data")
    s = sub.add_parser("status", help="查看结果包")
    s.add_argument("--region", choices=["CN", "JP"], default="CN")
    args = parser.parse_args(argv)
    if args.cmd == "build":
        print(json.dumps(build(args.region, limit=args.limit, force=args.force), ensure_ascii=False))
    elif args.cmd == "publish":
        publish(args.region, args.host, args.remote_dir)
    else:
        status(args.region)
    return 0


if __name__ == "__main__":
    sys.exit(main())
