"""运行时入口：进程内共享的查询上下文与新查询链路开关（ADR-037 / R5.6）。

- 事实库由定时同步原子替换；这里按文件修改时间判断是否需要重新打开，避免服务重启。
- 开关 ``LAPLACE_QUERY_PATH``：``legacy``（默认，旧查询 Skill）/ ``ir``（查询中间语言）。
  v0.6 一次上线：R8 切换时改为默认 ``ir`` 并删除旧链路；在此之前新链路只在显式开启时生效。
"""

from __future__ import annotations

import json
import os
import threading

from server.gamedata.ir_exec import QueryContext

QUERY_PATH_ENV = "LAPLACE_QUERY_PATH"
REGIONS = ("CN", "JP")

_lock = threading.Lock()
_cached: tuple[tuple, QueryContext] | None = None


def query_ir_enabled() -> bool:
    return os.getenv(QUERY_PATH_ENV, "legacy").strip().lower() == "ir"


USERDATA_IMPORT_ENV = "LAPLACE_USERDATA_IMPORT"


def userdata_import_enabled() -> bool:
    """导入 Chaldea 用户数据：低优先级支线（ADR-038 修订），默认关闭；需同时开启新查询链路。"""
    flag = os.getenv(USERDATA_IMPORT_ENV, "").strip().lower() in ("1", "true", "on", "yes")
    return flag and query_ir_enabled()


def _paths():
    from server.gamedata.builder import default_db_path
    from server.gamedata.snapshot import BUFF_ACTION_FILE, RAW_DIR

    dbs = {r: default_db_path(r) for r in REGIONS}
    return dbs, RAW_DIR / "JP" / BUFF_ACTION_FILE


def _fingerprint(dbs: dict, actions) -> tuple:
    stamp = []
    for region, path in sorted(dbs.items()):
        stamp.append((region, path.stat().st_mtime_ns if path.exists() else None))
    stamp.append(("actions", actions.stat().st_mtime_ns if actions.exists() else None))
    return tuple(stamp)


def build_context() -> QueryContext:
    """打开本地事实库（国服 + 日服，至少一个）与默认效果目录；缺库时抛 FileNotFoundError。"""
    from server.gamedata.catalog import EffectCatalog
    from server.gamedata.store import FactStore

    dbs, actions = _paths()
    stores = {r: FactStore(p) for r, p in dbs.items() if p.exists()}
    if not stores or not actions.exists():
        for store in stores.values():
            store.close()
        raise FileNotFoundError("未构建本地事实库")
    catalog = EffectCatalog.load_default(json.loads(actions.read_text(encoding="utf-8")))
    return QueryContext(stores, catalog)


def get_query_context() -> QueryContext | None:
    """进程内共享的查询上下文；事实库被同步替换后自动重新打开；不可用时返回 None。"""
    global _cached
    dbs, actions = _paths()
    stamp = _fingerprint(dbs, actions)
    with _lock:
        if _cached is not None and _cached[0] == stamp:
            return _cached[1]
        try:
            ctx = build_context()
        except (FileNotFoundError, OSError, ValueError):
            return None
        # 旧上下文可能仍被进行中的请求使用：只解除引用，不主动关闭（只读连接随对象回收释放）
        _cached = (stamp, ctx)
    return ctx
