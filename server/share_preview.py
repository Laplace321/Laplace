"""Derive plain-text social metadata from a selected share snapshot only."""

import math
import re
from collections.abc import Iterator
from unicodedata import category

_TITLE_LIMIT = 60
_DESCRIPTION_LIMIT = 120
_DEFAULT_TITLE = "Laplace 对话分享"
# Same canonical face URLs allowed by the share snapshot and recipient page.
_ATLAS_FACE = re.compile(r"https://static\.atlasacademy\.io/(CN|JP)/Faces/f_[0-9]{1,20}\.png")
_CARD_TYPES = ("从者", "从者列表", "从者对比", "礼装", "礼装列表", "礼装对比")
_SENTENCE_END = re.compile(r"""(?:[。！？!?]+|(?<!\d)．|．(?!\d)|\.(?=\s|[”’"'」』）)]|$))[”’"'」』）)]*""")
_UNBREAKABLE = re.compile(r"「[^「」]+」|『[^『』]+』|[+-]?\d+(?:[.．,，]\d+)*[%％]?|[ぁ-ゖァ-ヺー・]+|[A-Za-z]+")
_MARKDOWN_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\([^()\n]*\)")
_MARKDOWN_SPAN = re.compile(r"(\*\*|__|~~|`|\*|_)([^\n]+?)\1")
_LIST_PREFIX = re.compile(r"^(?:>\s*|(?:[-+*]|\d+[.)])\s+)+")


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    visible = "".join(c if c.isspace() or category(c) not in {"Cc", "Cf", "Cs"} else " " for c in value)
    return " ".join(visible.split())


def _amount(value: object) -> str:
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return str(value)
    return _text(value)


def _rows(value: object) -> Iterator[dict]:
    if isinstance(value, list):
        yield from (row for row in value if isinstance(row, dict))


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    end = limit - 1
    for match in _UNBREAKABLE.finditer(text):
        if match.start() >= end:
            break
        if match.end() > end and match.start():
            end = match.start()
            break
    # Don't leave a base character without its combining mark.
    while end and category(text[end]).startswith("M"):
        end -= 1
    return text[:end].rstrip() + "…"


def _first_sentence(value: object) -> str:
    if not isinstance(value, str):
        return ""
    lines = []
    fence = ""
    for line in value.splitlines():
        line = line.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]).strip():
                fence = ""
            continue
        if line.startswith(("```", "~~~")):
            if lines:
                break
            fence = line[0] * (len(line) - len(line.lstrip(line[0])))
            continue
        if not line or line.startswith(("# ", "##", "|")):
            if lines:
                break
            continue
        prefix = _LIST_PREFIX.match(line)
        if prefix:
            if lines:
                break
            line = line[prefix.end() :]
        line = _MARKDOWN_LINK.sub(r"\1", line)
        line = _text(_MARKDOWN_SPAN.sub(r"\2", line))
        if any(c.isalnum() for c in line):
            lines.append(line)
            if _SENTENCE_END.search(line):
                break
    paragraph = " ".join(lines)
    end = _SENTENCE_END.search(paragraph)
    return paragraph[: end.end()] if end else paragraph


def _card_point(card: dict, display: dict, name: str) -> str:
    subject = f"「{name}」"
    scope = _text(display.get("条件"))
    groups = ("礼装效果",) if display["类型"].startswith("礼装") else ("技能", "宝具", "职阶技能", "附加技能")
    # Use one complete evidence line, not the row score paired with an arbitrary
    # evidence condition: the score can aggregate multiple effects.
    evidence = card.get("依据")
    if isinstance(evidence, list):
        for entry in evidence:
            point = _text(entry)
            if point:
                return _fit_point(subject, point, scope)
    if amount := _amount(card.get("数值")):
        return _fit_point(subject, amount, scope)
    for group in groups:
        for block in _rows(card.get(group)):
            for effect in _rows(block.get("效果")):
                label, amount = _text(effect.get("效果")), _amount(effect.get("数值"))
                if label and amount:
                    # Keep the published qualifiers with the amount. Do not
                    # replace specific conditions with an inferred shorthand.
                    qualifiers = (_text(effect.get(key)) for key in ("对象", "条件", "限定", "触发", "持续", "次数"))
                    version = _text(block.get("版本")).partition("；另有")[0]
                    return _fit_point(subject, f"{version} {label} {amount}".strip(), *qualifiers, scope)
    return ""


def _fit_point(*parts: str) -> str:
    point = " · ".join(filter(None, parts))
    # A clipped qualifier can change the meaning of a number (e.g. lose an AND).
    return point if len(point) <= _DESCRIPTION_LIMIT else ""


def preview_metadata(messages: list[dict]) -> dict:
    """Summarize selected messages in order. Escape returned text at the rendering sink."""
    question = card_name = answer_text = description = card_fallback = ""
    kind, avatar = "text", None
    for message in _rows(messages):
        if message.get("role") == "user":
            question = question or _text(message.get("text"))
            continue
        if message.get("role") != "assistant":
            continue
        if not answer_text and not description:
            answer_text = _first_sentence(message.get("text"))
        display = message.get("display")
        if not isinstance(display, dict):
            continue
        display_type = display.get("类型")
        if display_type in _CARD_TYPES and not card_name:
            for card in _rows(display.get("项目")):
                if not (name := _text(card.get("名称"))):
                    continue
                card_name = name
                if not description:
                    description = _card_point(card, display, name)
                    card_fallback = f"「{name}」"
                    face = card.get("头像")
                    if isinstance(face, str) and _ATLAS_FACE.fullmatch(face):
                        kind, avatar = "portrait", face
                break
        elif display_type == "共享队伍" and not (description or card_fallback):
            count = sum(1 for _ in _rows(display.get("推荐编队")))
            if count:
                quest = display.get("关卡")
                label = _text(quest.get("名称")) if isinstance(quest, dict) else ""
                count_text = f"本次展示 {count} 支共享队伍"
                label = _clip(label, _DESCRIPTION_LIMIT - len(count_text) - len(" · "))
                description = f"{label} · {count_text}" if label else count_text
                kind = "team"
    return {
        "title": _clip(question or card_name or _DEFAULT_TITLE, _TITLE_LIMIT),
        "description": _clip(description or answer_text or card_fallback, _DESCRIPTION_LIMIT),
        "kind": kind,
        "avatar": avatar,
    }
