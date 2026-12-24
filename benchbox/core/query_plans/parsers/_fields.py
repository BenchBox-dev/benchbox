from __future__ import annotations

import re

_OPENERS = {"(": ")", "[": "]", "{": "}"}
_SORT_SUFFIX_RE = re.compile(r"(?:\s+(?P<direction>ASC|DESC))?(?:\s+NULLS\s+(?P<nulls>FIRST|LAST))?$", re.IGNORECASE)


def _scan(text: str):
    depth = 0
    quote = ""
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char in _OPENERS:
            depth += 1
        elif char in _OPENERS.values():
            depth -= 1
        yield index, char, depth, quote


def bracket_content(text: str, start: int = 0) -> str | None:
    opening = next((i for i in range(start, len(text)) if text[i] in _OPENERS), None)
    if opening is None:
        return None
    for index, char, depth, quote in _scan(text[opening:]):
        if depth == 0 and not quote and char in _OPENERS.values():
            return text[opening + 1 : opening + index]
    return None


def split_list(text: str) -> list[str]:
    items: list[str] = []
    begin = 0
    for index, char, depth, quote in _scan(text):
        if char == "," and depth == 0 and not quote:
            items.append(text[begin:index])
            begin = index + 1
    items.append(text[begin:])
    return [item.strip() for item in items if item.strip()]


def sort_key(text: str) -> dict[str, str]:
    match = _SORT_SUFFIX_RE.search(text)
    key = {"expr": text[: match.start()].strip(), "direction": (match.group("direction") or "ASC").upper()}
    if match.group("nulls"):
        key["nulls"] = match.group("nulls").lower()
    return key
