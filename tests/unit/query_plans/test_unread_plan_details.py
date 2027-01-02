from __future__ import annotations

import json
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.query_plans.comparison import compare_query_plans
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from tests.utilities.plan_fingerprints import _plan_texts

pytestmark = [pytest.mark.unit, pytest.mark.medium]

TABLE_PATH = Path(__file__).with_name("unread_plan_details.json")
PARTLY = "Partly read: "
NEEDS_SCAN_ORDER = {("PostgreSQLQueryPlanParser", "Scan Direction")}
SWAPS = {
    "true": "false",
    "ASC": "DESC",
    "asc": "desc",
    "FIRST": "LAST",
    "LEFT": "RIGHT",
    "Left": "Right",
    "left": "right",
    "LeftAnti": "LeftSemi",
    "RightAnti": "RightSemi",
    "INNER": "LEFT",
    "Inner": "Left",
    "inner": "left",
    "SEMI": "ANTI",
    "Forward": "Backward",
    "forward": "backward",
    "RANGE": "ROWS",
    "Range": "Rows",
    "ALL": "ANY",
    "AND": "OR",
    "and": "or",
    "NONE": "5",
}
SWAPS |= {new: old for old, new in SWAPS.items() if new not in SWAPS and new != "5"}
SWAP_RE = re.compile(rf"(?<![A-Za-z0-9_])({'|'.join(SWAPS)})(?![A-Za-z0-9_])")
TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*|\d+(?:\.\d+)?")
MASKS = tuple(re.compile(pattern) for pattern in (r"[#@]\d+L?|\(\d+:\d+\)", r"@\d+|\(\d+:\d+\)"))
LABEL_RE = re.compile(
    r"^[^A-Za-z\[(]*(?P<head>[A-Za-z_]+(?: [A-Za-z_]+)*): "
    r"|(?<![A-Za-z0-9_#.])(?P<assigned>[A-Za-z_]+)=(?![=\s])"
    r"|[\[{(,] ?(?P<nested>[A-Za-z_]+(?: [A-Za-z_]+)*): "
    r"|(?<![A-Za-z0-9_#.])(?P<listed>[A-Za-z][A-Za-z_]*):? ?(?=\[(?!#))"
    r"| (?P<spaced>[a-z]+-[a-z]+|workers): "
    r"| (?P<tight>[A-Za-z_]+):(?=[A-Za-z0-9_])"
    r"| (?P<joined>ON) "
)
NEXT_FIELD_RE = re.compile(
    r", (?=[A-Za-z_]+(?: [A-Za-z_]+)*[=:])| (?=[A-Za-z_]+(?:-[a-z]+)?: )| (?=[A-Za-z_]+:[A-Za-z0-9_])"
)


def _changed_text(value: str) -> str:
    if swap := SWAP_RE.search(value):
        return value[: swap.start()] + SWAPS[swap[0]] + value[swap.end() :]
    for mask in MASKS:
        if tokens := list(TOKEN_RE.finditer(mask.sub(lambda match: " " * len(match[0]), value))):
            start, end = tokens[-1].span()
            return value[:start] + (tokens[-1][0] + "7" if tokens[-1][0][0].isdigit() else "zq") + value[end:]
    return value + "zq"


def _changed_value(value: Any) -> Any:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 7
    return _changed_text(value) if value else "zq"


def _leaves(node: Any, key: str = "", operator: str = "") -> Iterator[tuple[str, str, Any, Any, Any]]:
    if isinstance(node, dict):
        for field in ("Node Type", "operator_name", "operator", "nodeType", "step_type"):
            if isinstance(node.get(field), str):
                operator = node[field]
                break
    children = node.items() if isinstance(node, dict) else enumerate(node)
    for index, child in children:
        name = str(index) if isinstance(node, dict) else key
        if isinstance(child, (dict, list)):
            yield from _leaves(child, name, operator)
        else:
            yield operator, name, node, index, child


def _json_changes(document: Any) -> Iterator[tuple[str, str]]:
    first: dict[tuple[str, str], tuple[Any, Any, Any]] = {}
    for operator, key, node, index, value in _leaves(document):
        field = operator, key
        if field not in first or first[field][2] in ("", None):
            first[field] = node, index, value
    for (_, key), (node, index, value) in first.items():
        node[index] = _changed_value(value)
        yield key, json.dumps(document)
        node[index] = value


def _value_end(line: str, start: int) -> int:
    depth = 0
    for position in range(start, len(line)):
        if line[position] in "[({":
            depth += 1
        elif line[position] in "])}":
            depth -= 1
            if depth < 0:
                return position
            if not depth and line[start] in "[({":
                return position + 1
        elif not depth and NEXT_FIELD_RE.match(line, position):
            return position
    return len(line)


def _text_changes(text: str) -> Iterator[tuple[str, str]]:
    offset = max(text.rfind("== Physical Plan =="), text.find("physical_plan"), 0)
    end = text.find("\nTuples:")
    seen = set()
    for line in text[offset : end if end >= 0 else len(text)].splitlines(keepends=True):
        body = line.rstrip("\n")
        for match in LABEL_RE.finditer(body):
            label = match[match.lastgroup]
            if label in seen:
                continue
            start, stop = match.end(), _value_end(body, match.end())
            if not body[start:stop].strip("[](){} "):
                continue
            seen.add(label)
            changed = body[:start] + _changed_text(body[start:stop]) + body[stop:]
            yield label, text[:offset] + changed + text[offset + len(body) :]
        offset += len(line)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _identical(platform: str, original: str, changed: str) -> bool | None:
    parser = get_parser_for_platform(platform)
    left = parser.parse_explain_output("q", original)
    right = parser.parse_explain_output("q", changed)
    if left is None or right is None:
        return None
    result = compare_query_plans(left, right)
    return result.plans_identical if result.comparable else None


@cache
def _sweep() -> tuple[dict[str, dict[str, dict[str, str]]], set[tuple[str, str, str]]]:
    ignored: dict[str, dict[str, dict[str, str]]] = {"json": {}, "text": {}}
    read = set()
    for platform, name, text in _plan_texts():
        if not _identical(platform, text, text):
            continue
        parser = type(get_parser_for_platform(platform)).__name__
        kind = "json" if _is_json(text) else "text"
        changes = _json_changes(json.loads(text)) if kind == "json" else _text_changes(text)
        for key, changed in changes:
            identical = _identical(platform, text, changed)
            if identical is None:
                continue
            if not identical:
                read.add((kind, parser, key))
            elif key not in ignored[kind].get(parser, {}):
                ignored[kind].setdefault(parser, {})[key] = f"{name}: {_difference(text, changed)}"
    return ignored, read


def _difference(original: str, changed: str) -> str:
    if _is_json(original):
        original = json.dumps(json.loads(original), indent=0)
        changed = json.dumps(json.loads(changed), indent=0)
    for old, new in zip(original.splitlines(), changed.splitlines()):
        if old != new:
            start = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
            start = max(start - 40, 0)
            return f"{old[start : start + 80].strip()!r} -> {new[start : start + 80].strip()!r}"
    return "no visible difference"


@cache
def _table() -> dict[str, Any]:
    return json.loads(TABLE_PATH.read_text(encoding="utf-8"))


def _shared_rule(key: str) -> str | None:
    return next((rule for rule, entry in _table()["shared"].items() if re.fullmatch(entry["keys"], key)), None)


@pytest.mark.parametrize("kind", ["json", "text"])
def test_every_ignored_detail_is_reviewed(kind: str) -> None:
    ignored, read = _sweep()
    listed = _table()[kind]
    problems = [
        f"{parser} ignores {key!r}. Example {example}. Either read it in the parser, "
        f"or list it under {kind!r} in {TABLE_PATH.name} with a reason."
        for parser, keys in sorted(ignored[kind].items())
        for key, example in sorted(keys.items())
        if key not in listed.get(parser, {}) and not _shared_rule(key) and (parser, key) not in NEEDS_SCAN_ORDER
    ]
    for parser, entries in sorted(listed.items()):
        for key, reason in sorted(entries.items()):
            example = ignored[kind].get(parser, {}).get(key)
            entry = f"{parser} entry {key!r} under {kind!r} in {TABLE_PATH.name}"
            if example is None or _shared_rule(key):
                problems.append(f"{entry} is no longer needed: remove it.")
            elif reason.startswith(PARTLY) and (kind, parser, key) not in read:
                problems.append(
                    f"{parser} no longer reads {key!r} in any plan, although its entry says {PARTLY!r}. "
                    f"Example {example}. Either read it in the parser, or change the reason."
                )
            elif not reason.startswith(PARTLY) and (kind, parser, key) in read:
                problems.append(f"{entry}: the parser reads it in some plans, so start the reason with {PARTLY!r}.")
    assert not problems, "\n" + "\n".join(problems)


def test_every_shared_rule_is_needed() -> None:
    used = {_shared_rule(key) for parsers in _sweep()[0].values() for keys in parsers.values() for key in keys}
    unused = sorted(set(_table()["shared"]) - used)
    assert not unused, f"Shared rules that no ignored detail needs, remove them from {TABLE_PATH.name}: {unused}"


def test_scan_direction_is_compared_when_the_plan_relies_on_the_scan_order() -> None:
    plans = [
        json.dumps(
            [
                {
                    "Plan": {
                        "Node Type": "Limit",
                        "Plans": [{"Node Type": "Index Scan", "Relation Name": "t", "Scan Direction": direction}],
                    }
                }
            ]
        )
        for direction in ("Forward", "Backward")
    ]
    assert _identical("postgresql", *plans) is False, "PostgreSQL must read 'Scan Direction' when a limit relies on it"


def test_repeated_output_keys_on_different_steps_are_probed_independently() -> None:
    scan = {"Node Type": "Seq Scan", "Relation Name": "t", "Output": ["t.id"]}
    plan = [{"Plan": {"Node Type": "Sort", "Output": ["t.id"], "Sort Key": ["t.id"], "Plans": [scan]}}]
    original = json.dumps(plan)
    outputs = [changed for key, changed in _json_changes(plan) if key == "Output"]
    assert len(set(outputs)) == 2
    assert all(_identical("postgresql", original, changed) is False for changed in outputs)
    assert _identical("postgresql", original, "[]") is None
