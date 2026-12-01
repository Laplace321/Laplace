"""执行期间使用的澄清选项。选项只对原查询中的同类查找生效。"""

from contextlib import contextmanager
from contextvars import ContextVar

Selection = tuple[str, str, str]  # 对象类型、原查找词、候选键
_selections: ContextVar[tuple[Selection, ...]] = ContextVar("query_selections", default=())


@contextmanager
def use_selections(selections: tuple[Selection, ...]):
    token = _selections.set(selections)
    try:
        yield
    finally:
        _selections.reset(token)


def selected_key(target: str, name: str, candidates: list[tuple[str, str]]) -> str | None:
    for kind, query, key in reversed(_selections.get()):
        if (kind, query) == (target, name):
            return key if any(candidate == key for candidate, _ in candidates) else None
    return None
