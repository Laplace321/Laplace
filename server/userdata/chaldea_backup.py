"""Chaldea 用户数据备份（``chaldea-userdata-*.json``）解析（ADR-038）。

只提取求解所需的持有信息，其余字段（账号名、计划、道具、抽卡记录等）一律丢弃：
- 从者：是否持有（``cur.favorite``）、羁绊等级（``bond``）、羁绊上限（``cur.bondLimit``，默认 10）
- 礼装：是否持有（``status == 2``）、是否满破（``limitCount == 4``）

格式为互通独立实现（未复制 Chaldea 源码）：``users[curUserKey]``；``servants`` / ``craftEssences`` 以图鉴编号为键。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from server.calc.bond_solver import Box
from server.gamedata.store import FactStore

MAX_BACKUP_BYTES = 30_000_000
CE_OWNED = 2
DEFAULT_BOND_LIMIT = 10


class BackupError(ValueError):
    """备份无法读取；消息为面向玩家的中文。"""


@dataclass(frozen=True)
class BackupSummary:
    servants: int
    ces: int
    bond_known: int
    unmatched: int  # 本地资料中找不到的图鉴编号（多为另一区服的新内容）


def parse_chaldea_backup(raw: bytes | str, store: FactStore) -> tuple[Box, BackupSummary]:
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if len(raw) > MAX_BACKUP_BYTES:
        raise BackupError("备份文件过大，请确认上传的是 Chaldea 导出的用户数据 JSON")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("无法读取备份文件，请上传 Chaldea「导出用户数据」得到的 JSON 文件") from exc
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list) or not users:
        raise BackupError("备份中没有账号数据，请确认上传的是 Chaldea 导出的用户数据")
    key = data.get("curUserKey", 0)
    user = users[key] if isinstance(key, int) and 0 <= key < len(users) else users[0]
    if not isinstance(user, dict):
        raise BackupError("备份中的账号数据格式不正确")

    svt_by_no = {e.collection_no: e.id for e in store.entities.values() if e.kind == "servant" and e.collection_no > 0}
    ce_by_no = {e.collection_no: e.id for e in store.entities.values() if e.kind == "ce" and e.collection_no > 0}
    owned: set[int] = set()
    bond_levels: dict[int, int] = {}
    bond_limits: dict[int, int] = {}
    unmatched = 0
    for no, status in (user.get("servants") or {}).items():
        if not isinstance(status, dict):
            continue
        cur = status.get("cur") if isinstance(status.get("cur"), dict) else {}
        if not cur.get("favorite"):
            continue
        svt_id = svt_by_no.get(_int(no))
        if svt_id is None:
            unmatched += 1
            continue
        owned.add(svt_id)
        if status.get("bond") is not None:
            bond_levels[svt_id] = _int(status.get("bond"))
        bond_limits[svt_id] = _int(cur.get("bondLimit"), DEFAULT_BOND_LIMIT) or DEFAULT_BOND_LIMIT
    ces: dict[int, bool] = {}
    for no, status in (user.get("craftEssences") or {}).items():
        if not isinstance(status, dict) or _int(status.get("status")) != CE_OWNED:
            continue
        ce_id = ce_by_no.get(_int(no))
        if ce_id is None:
            unmatched += 1
            continue
        ces[ce_id] = _int(status.get("limitCount")) >= 4
    if not owned and not ces:
        raise BackupError("备份中没有已持有的从者或礼装，请确认在 Chaldea 中已录入持有情况")
    box = Box(servants=frozenset(owned), ces=ces, bond_levels=bond_levels, bond_limits=bond_limits)
    return box, BackupSummary(len(owned), len(ces), len(bond_levels), unmatched)


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
