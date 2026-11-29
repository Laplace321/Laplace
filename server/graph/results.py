"""节点间传递的查询结果（查询中间语言 / 分享链接 → generate）。"""

from __future__ import annotations

from typing import Protocol


class ResponseBuilder(Protocol):
    """生成 Prompt 的构造器（查询中间语言、分享链接各自一个）。"""

    name: str

    def build_prompt(self, user_message: str, context_json: str) -> str: ...


class ExecutionResult:
    """查询结果：custom_context 为全中文、带依据的完整上下文，response_skill 决定生成 Prompt。"""

    def __init__(
        self,
        servants: list[dict] | None = None,
        total_found: int = 0,
        response_skill: ResponseBuilder | None = None,
        custom_context: dict | list | None = None,
        clarification: dict | None = None,
    ):
        self.servants = servants or []
        self.total_found = total_found
        self.response_skill = response_skill
        self.custom_context = custom_context
        self.clarification = clarification
