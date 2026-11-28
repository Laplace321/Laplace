"""会话级持有数据存储：进程内、带过期时间，只按会话 ID 取用；不落盘、不写日志（ADR-038）。

服务重启或过期后需要重新导入，回答中会说明「按全部可用计算」。
"""

from __future__ import annotations

import threading
import time

from server.calc.bond_solver import Box

TTL_SECONDS = 6 * 3600
MAX_SESSIONS = 500

_lock = threading.Lock()
_boxes: dict[str, tuple[float, Box]] = {}


def put(session_id: str, box: Box) -> None:
    if not session_id:
        raise ValueError("需要会话 ID")
    now = time.time()
    with _lock:
        _evict(now)
        if len(_boxes) >= MAX_SESSIONS:  # 超出容量时淘汰最早的
            oldest = min(_boxes, key=lambda k: _boxes[k][0])
            _boxes.pop(oldest, None)
        _boxes[session_id] = (now, box)


def get(session_id: str) -> Box | None:
    if not session_id:
        return None
    with _lock:
        item = _boxes.get(session_id)
        if item is None or time.time() - item[0] > TTL_SECONDS:
            _boxes.pop(session_id, None)
            return None
        return item[1]


def clear(session_id: str) -> bool:
    with _lock:
        return _boxes.pop(session_id, None) is not None


def _evict(now: float) -> None:
    for key in [k for k, (t, _) in _boxes.items() if now - t > TTL_SECONDS]:
        _boxes.pop(key, None)
