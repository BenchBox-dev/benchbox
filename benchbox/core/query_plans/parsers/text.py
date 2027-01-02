from __future__ import annotations

import re

NULLS_EQUAL = "NullsEqual: true"

_QUOTED_RE = re.compile(r"'((?:[^']|'')*)'")
_DATA_FILE_PATH_RE = re.compile(
    r".*[\\/].*\.(?:parquet|csv|tsv|json|ndjson|jsonl|orc|avro|arrow|feather|tbl|dat|txt)(?:\.(?:gz|zst|bz2|xz))?$",
    re.IGNORECASE,
)


def path_tail(path: str) -> str:
    *directories, name = re.split(r"[\\/]+", path)
    kept: list[str] = []
    while directories and "=" in directories[-1]:
        kept.insert(0, directories.pop())
    return "/".join([*kept, name] if name else kept)


def strip_literal_directories(text: str, *, any_separator: bool = False) -> str:
    def replace(literal: re.Match[str]) -> str:
        value = literal.group(1)
        if (any_separator and ("/" in value or "\\" in value)) or _DATA_FILE_PATH_RE.match(value):
            return f"'{path_tail(value)}'"
        return literal.group(0)

    return _QUOTED_RE.sub(replace, text)


_OPENING = "([{"
_CLOSING = ")]}"
_SORT_DIRECTION_RE = re.compile(r"\s+(ASC|DESC)((?:\s+[\w'\"]+)*)$", re.IGNORECASE)
_SCAN_PREDICATE_RE = re.compile(r"(?<!\w)predicate=(.*?)(?=, (?:\w+=|required_guarantees)|$)")
_DYNAMIC_FILTER_RE = re.compile(r" AND DynamicFilter \[[^\]]*\]|DynamicFilter \[[^\]]*\](?: AND )?")


def split_top_level(text: str, separator: str = ",", quotes: str = "'\"`") -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = ""
    current: list[str] = []
    for index, char in enumerate(text):
        if quote:
            if char == quote and text[index - 1] != "\\":
                quote = ""
        elif char in quotes:
            quote = char
        elif char in _OPENING:
            depth += 1
        elif char in _CLOSING:
            depth -= 1
        elif char == separator and depth <= 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    parts.append("".join(current).strip())
    return [part for part in parts if part]


def bracketed(text: str) -> str:
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1]
    return text


def bracket_content(text: str, start: int = 0) -> str | None:
    depth = 0
    quote = ""
    begin = -1
    for index in range(start, len(text)):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"`" and begin >= 0:
            quote = char
        elif char in _OPENING:
            if begin < 0:
                begin = index
            depth += 1
        elif char in _CLOSING and depth:
            depth -= 1
            if depth == 0:
                return text[begin + 1 : index]
    return None


def scan_predicate(details: str) -> str | None:
    predicate = _SCAN_PREDICATE_RE.search(details)
    return _DYNAMIC_FILTER_RE.sub("", predicate.group(1)).strip() or None if predicate else None


def sort_key(text: str) -> dict[str, str]:
    text = text.strip()
    match = _SORT_DIRECTION_RE.search(text)
    if not match:
        return {"expr": text, "direction": "ASC"}
    return {"expr": " ".join([text[: match.start()], *match.group(2).split()]), "direction": match.group(1).upper()}
