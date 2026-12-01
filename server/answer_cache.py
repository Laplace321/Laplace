"""SPEED-D：仅复用与会话无关、成功完成的公开数据回答。"""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from hashlib import sha256

from server.gamedata.runtime import query_data_files, userdata_import_enabled
from server.graph.state import PipelineState

_ANSWER_VERSION = "team-recommendation-intent-v1"  # 队内职责口径变更时递增；共享包另由数据文件指纹覆盖。
_TTL_SECONDS = 15 * 60
_CAPACITY = 256
_MAX_ANSWER_BYTES = 64 * 1024
_MAX_QUESTION_LENGTH = 240

# 进程重启（含应用版本更新）自动清空。仅在管线协程内同步读写。
_entries: OrderedDict[tuple, tuple[float, str]] = OrderedDict()


@dataclass(frozen=True)
class CachedAnswer:
    reply: str
    count: int
    ir: dict
    display: dict | None
    reference: dict | None
    brief: str
    structured_summary: bool


def request_key(state: PipelineState) -> tuple | None:
    question = state.user_message.strip()
    if not question or len(question) > _MAX_QUESTION_LENGTH:
        return None
    if state.extras.get("is_confirmation") or userdata_import_enabled():
        return None
    store = state.extras.get("session_store")
    if store is not None and (store.load_prev_turn(state.session_id) or store.has_pending(state.session_id)):
        return None
    try:
        return sha256(question.encode()).hexdigest(), _data_version()
    except OSError:
        return None


def _data_version() -> tuple:
    stamp = []
    for path in query_data_files():
        try:
            info = path.stat()
        except FileNotFoundError:
            stamp.append((path, None))
        else:
            stamp.append((path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return _ANSWER_VERSION, tuple(stamp)


def get(key: tuple) -> CachedAnswer | None:
    entry = _entries.get(key)
    if entry is None:
        return None
    expires, payload = entry
    if expires <= time.monotonic():
        del _entries[key]
        return None
    _entries.move_to_end(key)
    return CachedAnswer(**json.loads(payload))


def put(key: tuple, answer: CachedAnswer) -> None:
    try:
        # 数据同步可能在规划和回答之间发生，不能以旧输入为新版本填缓存。
        if key[1] != _data_version():
            return
    except OSError:
        return
    payload = json.dumps(asdict(answer), ensure_ascii=False)
    if len(payload.encode()) > _MAX_ANSWER_BYTES:
        return
    _entries[key] = time.monotonic() + _TTL_SECONDS, payload
    _entries.move_to_end(key)
    if len(_entries) > _CAPACITY:
        _entries.popitem(last=False)


def is_eligible(ir: dict, body: dict, *, shared_summary: bool) -> bool:
    """业务结果必须可独立复用；规划器的标记只用于收窄范围。"""
    if ir.get("独立公开查询") is not True or ir.get("时间") or body.get("总数") == 0:
        return False
    if (rec := ir.get("推荐")) is not None:
        return (
            shared_summary
            and rec.get("目标") == "通关"
            and not any(
                rec.get(key)
                for key in (
                    "比较共享队伍羁绊",
                    "队伍范围",
                    "成员条件",
                    "玩家从者信息",
                    "成员偏好",
                    "仅持有",
                    "必须使用",
                    "不使用",
                    "COST上限",
                    "解释打法",
                )
            )
        )
    return ir.get("意图") in ("详情", "列表") and ir.get("对象") in ("从者", "礼装", "关卡", "道具")
