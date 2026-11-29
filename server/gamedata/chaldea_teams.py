"""Chaldea 共享队伍：收集入库、目标清单、数据包与检索（ADR-042，SOP docs/sop/chaldea-shared-teams.md）。

原始样本（不进 Git）：``server/data/raw/chaldea_teams/*.jsonl``，每行一支队伍：
    {source, collected_at, region, quest_id, phase, share_team_no, likes, dislikes, share_data, decoded}
不含上传者信息（分享数据本身不含；收集时也不记录界面上的昵称）。

命令：
    python -m server.gamedata.chaldea_teams add --quest 94161108 --phase 1 --no 104992 --likes 16 --dislikes 2 [--link G…]
        （不给 --link 时读剪贴板）
    python -m server.gamedata.chaldea_teams fetch [--quest ID] [--kind 冠位戴冠战]  # 经 Chaldea 队伍接口收集待收关卡
    python -m server.gamedata.chaldea_teams targets [--json]    # 收集范围、已收条数、待收清单（每周检查也用它）
    python -m server.gamedata.chaldea_teams stats
    python -m server.gamedata.chaldea_teams build               # → server/data/shared_teams.sqlite
    python -m server.gamedata.chaldea_teams publish --host <ssh 主机别名>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from server.gamedata.share_link import ShareLinkError, decode_share_link

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "server" / "data" / "raw" / "chaldea_teams"
PACKAGE = ROOT / "server" / "data" / "shared_teams.sqlite"
SCOPE = ROOT / "server" / "config" / "shared_team_scope.json"
SOURCE = "Chaldea 共享队伍"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS team (
    quest_id INTEGER, phase INTEGER, team_no INTEGER, likes INTEGER, dislikes INTEGER,
    members TEXT, ce_ids TEXT, mystic_code INTEGER, share_data TEXT, collected_at TEXT,
    PRIMARY KEY (quest_id, team_no)
);
CREATE INDEX IF NOT EXISTS idx_team_quest ON team (quest_id);
"""


def scope() -> dict:
    return json.loads(SCOPE.read_text(encoding="utf-8"))


# ── 入库 ────────────────────────────────────────────────────


def load_records(raw: Path | None = None) -> list[dict]:
    out = []
    for path in sorted((raw or RAW).glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _key(rec: dict) -> tuple:
    return (rec["quest_id"], rec.get("share_team_no") or hashlib.sha1(rec["share_data"].encode()).hexdigest()[:12])


def add(
    link: str,
    *,
    quest_id: int,
    phase: int,
    team_no: int | None,
    likes: int | None = None,
    dislikes: int | None = None,
    raw: Path | None = None,
) -> tuple[bool, str]:
    """校验并追加一支队伍；返回 (是否新增, 说明)。分享数据里的关卡必须与目标关卡一致。"""
    link = link.strip()
    query: dict[str, list[str]] = {}
    if "data=" in link:
        # 完整链接：按 URL 解析（Chaldea 会把 base64 填充「=」编码成 %3D，必须解码）
        query = parse_qs(urlparse(link if "://" in link else "https://x/?" + link.split("?", 1)[-1]).query)
        data = (query.get("data") or [""])[0].strip()
    else:
        data = link
    try:
        decoded = decode_share_link(data)
    except ShareLinkError as exc:
        return False, f"无法解析：{exc}"
    q = decoded.get("quest") or {}
    if q.get("id") and int(q["id"]) != quest_id:
        return False, f"分享数据中的关卡 {q['id']} 与目标关卡 {quest_id} 不一致"
    link_quest = (query.get("questId") or [None])[0]
    if link_quest and int(link_quest) != quest_id:
        return False, f"链接中的关卡 {link_quest} 与目标关卡 {quest_id} 不一致"
    link_phase = (query.get("phase") or [None])[0]
    if link_phase and int(link_phase) != phase:
        return False, f"链接中的阶段 {link_phase} 与目标阶段 {phase} 不一致"
    rec = {
        "source": SOURCE,
        "collected_at": datetime.now(UTC).date().isoformat(),
        "region": "JP",
        "quest_id": quest_id,
        "phase": phase,
        "share_team_no": team_no,
        "likes": likes,
        "dislikes": dislikes,
        "share_data": data,
        "decoded": decoded,
    }
    raw = raw or RAW
    if any(_key(r) == _key(rec) or r["share_data"] == data for r in load_records(raw) if r["quest_id"] == quest_id):
        return False, "已收集过（同一队伍）"
    raw.mkdir(parents=True, exist_ok=True)
    with (raw / f"{quest_id}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return True, "已入库"


# ── 收集范围（ADR-042）─────────────────────────────────────


def targets(jp_store) -> list[dict]:
    """收集目标：「最终本」（除高难、讨伐本外等级最高的周回本）：冠位戴冠战每个职阶 + 锚点活动起日服每个活动。附已收条数与待收数。"""
    from server.gamedata.event_names import QUEST_EVENT_TYPES, _ref, farming_quests

    cfg = scope()
    per_quest = int(cfg.get("每关条数", 30))
    counts: dict[int, int] = {}
    for rec in load_records():
        counts[rec["quest_id"]] = counts.get(rec["quest_id"], 0) + 1
    out: list[dict] = []
    anchor = jp_store._conn.execute("SELECT started_jp FROM event_ref WHERE event_id=?", (cfg["锚点活动"],)).fetchone()
    start = anchor[0] if anchor else 0
    for (eid,) in jp_store._conn.execute(
        "SELECT event_id FROM event_ref WHERE started_jp>=? ORDER BY started_jp", (start,)
    ):
        ref = _ref(jp_store, eid)
        if ref is None or ref.type not in QUEST_EVENT_TYPES:
            continue
        quests = farming_quests([jp_store], ref)  # 已排除高难与讨伐本，按等级从高到低
        if quests:
            q = quests[0]
            out.append(_target(q, "活动最终本", ref.name, ref.name_jp, ref.started_jp, counts, per_quest))
    if cfg.get("冠位戴冠战"):
        from server.gamedata.event_names import _lv_key

        by_war: dict[int, list] = {}
        for (qid,) in jp_store._conn.execute(
            "SELECT id FROM quest WHERE war_name LIKE ? AND phases_with_enemies != '[]' ORDER BY id",
            ("%冠位戴冠%",),
        ):
            q = jp_store.quest(qid)
            by_war.setdefault(q.war_id, []).append(q)
        for quests in by_war.values():  # 每个职阶的最终本：等级最高（Extra 职阶有 2 个不同关卡）
            top = max(_lv_key(q.recommend_lv) for q in quests)
            groups: dict[tuple, list] = {}
            for q in quests:
                if _lv_key(q.recommend_lv) == top and "★★★" in (q.recommend_lv or ""):  # 只收 100★★★
                    groups.setdefault(_quest_identity(q), []).append(q)
            for same in groups.values():  # 限时版与常驻版是同一关卡：取常驻（结束最晚）的那个，其余并入
                q = max(same, key=lambda x: (x.closed_at or 0, x.id))
                others = sorted(x.id for x in same if x.id != q.id)
                row = _target(q, "冠位戴冠战", q.war_name, q.war_name, 0, counts, per_quest, others)
                out.append(row)
    out += _progress_targets(jp_store, counts, per_quest)
    return out


def _progress_targets(jp_store, counts: dict, per_quest: int) -> list[dict]:
    """活动进度关卡（第二部终章「支柱七树战」，每根柱子不同职阶）：决断战是活动期的团体战（Chaldea 没有共享队伍），
    社区队伍都在常驻复刻的最高难度（追忆战 α）上，所以收那一档；关卡清单取自 server/config/progress_effects.json。"""
    from server.gamedata.progress import load_config, team_tier

    out = []
    for group, cfg in load_config().items():
        tier = team_tier(group)
        for p in cfg.get("据点") or []:
            q = jp_store.quest(int((p.get("追忆战") or {}).get(tier) or 0))
            if q is None or not (q.phases_with_enemies or q.phases):
                continue
            row = _target(q, group, cfg.get("所属", group), q.war_name, q.opened_at or 0, counts, per_quest)
            row["据点"] = f"第{p['编号']}柱 {p.get('敌人', '')}（追忆战{tier}）"
            out.append(row)
    return out


def _quest_identity(q) -> tuple:
    """同一关卡的不同 ID（限时版 / 常驻版）：同一战役、同名、同推荐等级。"""
    return (q.war_id, q.original_name or q.name, q.recommend_lv)


def same_quest_ids(stores, quest) -> list[int]:
    """与该关卡本质相同的所有关卡 ID（含自身），用于跨 ID 合并共享队伍。"""
    ids = {quest.id}
    name = quest.original_name or quest.name
    for st in stores:
        for (qid,) in st._conn.execute(
            "SELECT id FROM quest WHERE war_id=? AND COALESCE(NULLIF(original_name, ''), name)=? AND recommend_lv=?",
            (quest.war_id, name, quest.recommend_lv),
        ):
            ids.add(qid)
    return sorted(ids)


def _target(q, kind: str, event: str, event_jp: str, started: int, counts: dict, per_quest: int, others=()) -> dict:
    phase = max(q.phases_with_enemies or q.phases or (1,))
    got = sum(counts.get(i, 0) for i in (q.id, *others))
    return {
        "类别": kind,
        "活动": event,
        "活动（日文，Chaldea 中查找用）": event_jp,
        "关卡ID": q.id,
        "阶段": phase,
        "关卡（日文）": q.original_name or q.name,
        "推荐等级": q.recommend_lv,
        "日服开始": datetime.fromtimestamp(started, UTC).date().isoformat() if started else "",
        "已收集": got,
        "待收集": max(0, per_quest - got),
        "同关卡其他ID": list(others),
    }


# ── 经 Chaldea 队伍接口收集（Laplace 2026-11-29 授权）────────────
# 只读取公开的队伍列表；每关一次请求、请求间隔数秒；上传者 ID / 昵称在内存中即丢弃，不落盘。


def _api_headers(cfg: dict) -> dict:
    api = cfg.get("Chaldea接口") or {}
    return {
        "User-Agent": "LaplaceBot/1.0 (FGO data sync; +https://github.com/Laplace321/Laplace)",
        "x-chaldea-ver": str(api.get("客户端版本", "2.6.2")),
        "x-chaldea-build": str(api.get("编译号", 992)),
        "x-chaldea-uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, "laplace-fgo")),
        "x-chaldea-lang": "zh",
        "x-chaldea-platform": "macos",
        "x-chaldea-client": "app",
    }


def _enemy_hash(quest_id: int, phase: int) -> str | None:
    path = ROOT / "server" / "data" / "raw" / "JP_quests" / f"{quest_id}_{phase}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("enemyHash")


def fetch_quest(quest_id: int, phase: int, *, limit: int, session=None, raw: Path | None = None) -> dict:
    """取该关卡点赞最多的前 limit 支队伍并入库（与界面收集同格式、同校验、同去重）。"""
    import requests

    cfg = scope()
    host = (cfg.get("Chaldea接口") or {}).get("地址", "https://api.chaldea.center/api/v1/teams/")
    params = {"questId": quest_id, "phase": phase, "sort": "upvotes", "limit": min(200, max(limit, 1))}
    enemy_hash = _enemy_hash(quest_id, phase)
    if enemy_hash:
        params["enemyHash"] = enemy_hash
    resp = (session or requests).get(host, params=params, headers=_api_headers(cfg), timeout=30)
    resp.raise_for_status()
    rows = (resp.json() or {}).get("data") or []
    teams = [
        {"id": r.get("id"), "up": r.get("up") or 0, "down": r.get("down") or 0, "data": r.get("data") or ""}
        for r in rows  # 只保留队伍本身，丢弃上传者信息
    ]
    teams.sort(key=lambda t: -t["up"])
    added = skipped = failed = 0
    for t in teams[:limit]:
        ok, msg = add(
            t["data"], quest_id=quest_id, phase=phase, team_no=t["id"], likes=t["up"], dislikes=t["down"], raw=raw
        )
        if ok:
            added += 1
        elif msg.startswith("已收集过"):
            skipped += 1
        else:
            failed += 1
    return {"关卡ID": quest_id, "接口返回": len(rows), "新增": added, "已有": skipped, "失败": failed}


def fetch(rows: list[dict], *, per_quest: int, pause: float = 5.0) -> list[dict]:
    import requests

    out = []
    with requests.Session() as session:
        for i, r in enumerate(rows):
            if i:
                time.sleep(pause)
            try:
                res = fetch_quest(r["关卡ID"], r["阶段"], limit=per_quest, session=session)
            except Exception as exc:  # 网络或接口变化：记录后继续下一关
                res = {"关卡ID": r["关卡ID"], "错误": str(exc)[:200]}
            res["关卡（日文）"] = r["关卡（日文）"]
            print(json.dumps(res, ensure_ascii=False), flush=True)
            out.append(res)
    return out


# ── 数据包与检索 ────────────────────────────────────────────


def _members(decoded: dict) -> tuple[list[int], list[int], int | None]:
    team = decoded.get("team") or {}
    svts = [*(team.get("onFieldSvts") or []), *(team.get("backupSvts") or [])]
    ids = [int(s["svtId"]) for s in svts if isinstance(s, dict) and s.get("svtId")]
    ces = [int(s["ceId"]) for s in svts if isinstance(s, dict) and s.get("ceId")]
    mc = (team.get("mysticCode") or {}).get("mysticCodeId")
    return ids, ces, int(mc) if mc else None


def build(package: Path = PACKAGE) -> dict:
    recs = load_records()
    tmp = package.with_suffix(".building.sqlite")
    if tmp.exists():
        tmp.unlink()
    conn = sqlite3.connect(tmp)
    conn.executescript(_SCHEMA)
    seen = set()
    for rec in recs:
        key = _key(rec)
        if key in seen:
            continue
        seen.add(key)
        ids, ces, mc = _members(rec["decoded"])
        conn.execute(
            "INSERT OR REPLACE INTO team VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rec["quest_id"],
                rec.get("phase") or 1,
                rec.get("share_team_no") or 0,
                rec.get("likes"),
                rec.get("dislikes"),
                json.dumps(ids),
                json.dumps(ces),
                mc,
                rec["share_data"],
                rec.get("collected_at"),
            ),
        )
    meta = {"built_at": datetime.now(UTC).isoformat(timespec="seconds"), "source": SOURCE, "teams": str(len(seen))}
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", meta.items())
    conn.commit()
    conn.close()
    tmp.replace(package)
    return {"teams": len(seen), "quests": len({k[0] for k in seen})}


_cache: dict[str, tuple[float, sqlite3.Connection]] = {}


def _open(package: Path = PACKAGE) -> sqlite3.Connection | None:
    if not package.exists():
        return None
    mtime = package.stat().st_mtime
    cached = _cache.get(str(package))
    if cached and cached[0] == mtime:
        return cached[1]
    conn = sqlite3.connect(f"file:{package}?mode=ro", uri=True, check_same_thread=False)
    _cache[str(package)] = (mtime, conn)
    return conn


def lookup(quest_id, *, must_use: set[int] | None = None, package: Path = PACKAGE) -> list[dict]:
    """某关卡的共享队伍（已按指定从者过滤），未排序。quest_id 可为多个同关卡 ID，队伍按分享内容去重。"""
    conn = _open(package)
    if conn is None:
        return []
    ids = [quest_id] if isinstance(quest_id, int) else list(quest_id)
    marks = ",".join("?" * len(ids))
    out = []
    seen: set[str] = set()
    for row in conn.execute(
        "SELECT team_no, likes, dislikes, members, ce_ids, share_data, collected_at FROM team "
        f"WHERE quest_id IN ({marks})",
        ids,
    ):
        if row[5] in seen:
            continue
        seen.add(row[5])
        members = json.loads(row[3])
        if must_use and not must_use <= set(members):
            continue
        out.append(
            {
                "team_no": row[0],
                "likes": row[1] or 0,
                "dislikes": row[2] or 0,
                "members": members,
                "ce_ids": json.loads(row[4]),
                "share_data": row[5],
                "collected_at": row[6],
            }
        )
    return out


_USAGE_CACHE: dict[tuple, dict[int, int]] = {}


def usage_counts(package: Path = PACKAGE) -> dict[int, int]:
    """各从者在已收录共享队伍中的出场支数（每支队伍计一次）；数据包按修改时间缓存。"""
    if not package.exists():
        return {}
    key = (str(package), package.stat().st_mtime_ns)
    if key not in _USAGE_CACHE:
        conn = sqlite3.connect(package)
        try:
            counts: dict[int, int] = {}
            for (members,) in conn.execute("SELECT members FROM team"):
                for sid in set(json.loads(members)):
                    counts[sid] = counts.get(sid, 0) + 1
        finally:
            conn.close()
        _USAGE_CACHE.clear()
        _USAGE_CACHE[key] = counts
    return _USAGE_CACHE[key]


def team_total(package: Path = PACKAGE) -> int:
    if not package.exists():
        return 0
    conn = sqlite3.connect(package)
    try:
        return conn.execute("SELECT COUNT(*) FROM team").fetchone()[0]
    finally:
        conn.close()


def publish(host: str, remote_dir: str, package: Path = PACKAGE) -> None:
    if not package.exists():
        raise SystemExit(f"没有数据包 {package}，先运行 build")
    remote_tmp = f"{remote_dir}/.{package.name}.uploading"
    subprocess.run(["scp", "-q", str(package), f"{host}:{remote_tmp}"], check=True)
    subprocess.run(["ssh", host, f"mv -f {remote_tmp} {remote_dir}/{package.name}"], check=True)
    print(f"已发布 {package.name} → {host}:{remote_dir}")


# ── 命令行 ──────────────────────────────────────────────────


def _clipboard() -> str:
    return subprocess.run(["pbpaste"], capture_output=True, text=True, check=True).stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.gamedata.chaldea_teams", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="入库一支队伍（不给 --link 时读剪贴板）")
    a.add_argument("--quest", type=int, required=True)
    a.add_argument("--phase", type=int, default=1)
    a.add_argument("--no", type=int, help="界面上的队伍编号")
    a.add_argument("--likes", type=int)
    a.add_argument("--dislikes", type=int)
    a.add_argument("--link")
    t = sub.add_parser("targets", help="收集范围与待收清单")
    t.add_argument("--json", action="store_true")
    t.add_argument("--pending", action="store_true", help="只列待收集的关卡")
    f = sub.add_parser("fetch", help="经 Chaldea 队伍接口收集待收关卡")
    f.add_argument("--quest", type=int, help="只收某个关卡")
    f.add_argument("--kind", help="只收某类（冠位戴冠战 / 活动最终本）")
    f.add_argument("--pause", type=float, default=5.0, help="两次请求之间的间隔秒数")
    sub.add_parser("stats")
    sub.add_parser("build")
    p = sub.add_parser("publish")
    p.add_argument("--host", required=True)
    p.add_argument("--remote-dir", default="/opt/laplace/server/data")
    args = parser.parse_args(argv)
    if args.cmd == "add":
        ok, msg = add(
            args.link or _clipboard(),
            quest_id=args.quest,
            phase=args.phase,
            team_no=args.no,
            likes=args.likes,
            dislikes=args.dislikes,
        )
        print(msg)
        return 0 if ok else 1
    if args.cmd == "fetch":
        from server.gamedata.store import FactStore

        jp = FactStore(ROOT / "server" / "data" / "gamedata_JP.sqlite")
        rows = [r for r in targets(jp) if r["待收集"] > 0]
        if args.quest:
            rows = [r for r in rows if r["关卡ID"] == args.quest]
        if args.kind:
            rows = [r for r in rows if r["类别"] == args.kind]
        fetch(rows, per_quest=int(scope().get("每关条数", 30)), pause=args.pause)
        return 0
    if args.cmd in ("targets", "stats"):
        from server.gamedata.store import FactStore

        jp = FactStore(ROOT / "server" / "data" / "gamedata_JP.sqlite")
        rows = targets(jp)
        if args.cmd == "targets" and args.pending:
            rows = [r for r in rows if r["待收集"] > 0]
        if args.cmd == "stats":
            done = sum(1 for r in rows if r["待收集"] == 0)
            print(
                json.dumps(
                    {"目标关卡": len(rows), "已完成": done, "已收集队伍": sum(r["已收集"] for r in rows)},
                    ensure_ascii=False,
                )
            )
            return 0
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for r in rows:
                print(
                    f"{r['类别']}｜{r['活动']}｜{r['关卡（日文）']}（{r['关卡ID']}）｜已收 {r['已收集']}，待收 {r['待收集']}"
                )
        return 0
    if args.cmd == "build":
        print(json.dumps(build(), ensure_ascii=False))
        return 0
    publish(args.host, args.remote_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
