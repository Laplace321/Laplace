"""定时同步：逐区服检测变化并构建，对比上一版做诊断，写状态文件，异常时告警。

由服务器 cron 调用（见 deploy/gamedata-sync/）。设计要点：
- 文件锁防止重叠运行；同一时刻只构建一个区服，控制内存峰值
- 构建失败时上一版事实库原样保留（构建本身是原子替换），并发 CRITICAL 告警
- 构建成功但数据异常（实体数骤降、未知作用对象、无法匹配的效果、缺失子技能增加、缺失关卡阶段）发 WARNING
- 上次失败、本次恢复时发 RECOVERY
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import traceback
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from server.gamedata.builder import DATA_DIR, build_region, default_db_path

STATUS_PATH = DATA_DIR / "gamedata_sync_status.json"
LOCK_PATH = DATA_DIR / ".gamedata_sync.lock"
# 实体 / 关卡数量相对上一版下降超过该比例即告警（上游导出不完整的典型信号）
DROP_THRESHOLD = 0.02
_COUNT_KEYS = ("servants", "craft_essences", "quests", "quest_phases_with_detail")


@dataclass(frozen=True)
class Issue:
    level: str  # WARNING / CRITICAL
    message: str


class SyncLocked(RuntimeError):
    """已有同步在运行。"""


@contextmanager
def _file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SyncLocked(str(path)) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def previous_stats(region: str) -> dict | None:
    """读取当前事实库的构建统计（作为对比基线）；没有库或库损坏时返回 None。"""
    path = default_db_path(region)
    if not path.exists():
        return None
    from server.gamedata.store import FactStore

    try:
        store = FactStore(path)
    except Exception:
        return None
    try:
        return store.snapshot().get("built_stats")
    except Exception:
        return None
    finally:
        store.close()


def evaluate(region: str, prev: dict | None, new: dict) -> list[Issue]:
    """对比新旧构建统计，返回需要人工关注的问题。"""
    issues: list[Issue] = []
    if prev:
        for key in _COUNT_KEYS:
            before, after = prev.get(key) or 0, new.get(key) or 0
            if before and after < before * (1 - DROP_THRESHOLD):
                issues.append(Issue("WARNING", f"{region} {key} 从 {before} 降到 {after}"))
        grown = set(map(int, new.get("missing_trigger_skills", []))) - set(
            map(int, prev.get("missing_trigger_skills", []))
        )
        if grown:
            issues.append(Issue("WARNING", f"{region} 新增缺失的条件触发子技能: {sorted(grown)[:10]}"))
    if new.get("unknown_targets"):
        issues.append(Issue("WARNING", f"{region} 出现未声明的作用对象: {new['unknown_targets']}"))
    if new.get("unmatchable_effects"):
        issues.append(Issue("WARNING", f"{region} 效果目录中有无法匹配的效果: {new['unmatchable_effects']}"))
    if new.get("mooncell_error"):
        issues.append(Issue("WARNING", f"{region} Mooncell 同步失败，中文名沿用缓存: {new['mooncell_error']}"))
    missing_phases = new.get("missing_quest_phases") or []
    if missing_phases:
        issues.append(Issue("WARNING", f"{region} 有 {len(missing_phases)} 个关卡阶段未拉取到明细"))
    return issues


def _read_status(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_status(path: Path, status: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _summary(stats: dict) -> dict:
    keys = ("servants", "craft_essences", "facts", "quests", "quest_phases_with_detail", "enemies", "missing_cn_names")
    return {k: stats.get(k) for k in keys}


def _default_notify(level: str, title: str, message: str, key: str) -> None:
    from server.monitor.alerter import get_alerter

    alerter = get_alerter()
    if not alerter.is_configured:
        print(f"[sync] 告警通道未配置，跳过推送: {title}")
        return
    asyncio.run(alerter.send_alert(level, title, message, alert_key=key))


def run_sync(
    regions: Iterable[str],
    *,
    force: bool = False,
    alert: bool = True,
    build: Callable[..., dict | None] = build_region,
    notify: Callable[[str, str, str, str], None] = _default_notify,
    baseline: Callable[[str], dict | None] | None = None,
    status_path: Path = STATUS_PATH,
    lock_path: Path = LOCK_PATH,
) -> dict:
    """执行一次同步并返回状态（同时写入 status_path）。已有同步运行时直接返回 locked 状态。"""
    started = datetime.now(UTC).isoformat()
    try:
        with _file_lock(lock_path):
            last = _read_status(status_path)
            status: dict = {"started_at": started, "regions": {}}
            for region in regions:
                status["regions"][region] = _sync_region(region, force, last, build, baseline or previous_stats)
            status["finished_at"] = datetime.now(UTC).isoformat()
            _write_status(status_path, status)
    except SyncLocked:
        return {"started_at": started, "locked": True, "regions": {}}

    if alert:
        _send_alerts(status, last, notify)
    return status


def _sync_region(
    region: str, force: bool, last: dict, build: Callable[..., dict | None], baseline: Callable[[str], dict | None]
) -> dict:
    prev = baseline(region)
    base = {"checked_at": datetime.now(UTC).isoformat()}
    try:
        stats = build(region, True, force)
    except Exception as exc:  # 上一版事实库保持不变
        return {
            **base,
            "result": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=5),
            "issues": [
                asdict(Issue("CRITICAL", f"{region} 同步失败，继续使用上一版数据: {type(exc).__name__}: {exc}"))
            ],
        }
    if stats is None:
        previous_region = last.get("regions", {}).get(region, {})
        db = default_db_path(region)
        fallback = datetime.fromtimestamp(db.stat().st_mtime, UTC).isoformat() if db.exists() else None
        return {
            **base,
            "result": "unchanged",
            "last_updated_at": previous_region.get("last_updated_at") or fallback,
            "issues": [],
        }
    issues = evaluate(region, prev, stats)
    return {
        **base,
        "result": "updated",
        "last_updated_at": base["checked_at"],
        "summary": _summary(stats),
        "issues": [asdict(i) for i in issues],
    }


def _send_alerts(status: dict, last: dict, notify: Callable[[str, str, str, str], None]) -> None:
    for region, info in status["regions"].items():
        issues = info.get("issues", [])
        if info["result"] == "failed":
            notify("CRITICAL", f"游戏数据同步失败（{region}）", issues[0]["message"], f"gamedata_sync_failed_{region}")
            continue
        if issues:
            body = "\n".join(f"- {i['message']}" for i in issues)
            notify("WARNING", f"游戏数据同步需要关注（{region}）", body, f"gamedata_sync_warning_{region}")
        if last.get("regions", {}).get(region, {}).get("result") == "failed":
            notify(
                "RECOVERY",
                f"游戏数据同步已恢复（{region}）",
                f"本次结果：{info['result']}",
                f"gamedata_sync_recovery_{region}",
            )
