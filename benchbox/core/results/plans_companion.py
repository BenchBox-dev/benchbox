from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from typing import Any

from benchbox.core.results.query_normalizer import normalize_query_id

PLANS_COMPANION_BYTE_CAP = 2_000_000
RAW_EXPLAIN_OMITTED_KEY = "raw_explain_omitted"
PLAN_CAPTURE_SCOPE_ALL = "all"
PLAN_CAPTURE_SCOPE_POWER = "power"
PLAN_CAPTURE_SCOPES = (PLAN_CAPTURE_SCOPE_ALL, PLAN_CAPTURE_SCOPE_POWER)
NON_POWER_PHASES = frozenset({"throughput", "maintenance"})
REQUIRED_EMPTY_PLAN_FIELDS = frozenset({"optimization_hints"})


def plan_variant_segment(stream_id: Any, test_type: Any, run: Any = None) -> str:
    segment = f"{stream_id}:{test_type or ''}"
    return f"{segment}:2" if run == 2 else segment


_PLAN_VARIANT = re.compile(r"([0-9]+)(?::([^:#]*)(:2)?(?::i(0|[1-9][0-9]*))?)?")


def plan_bindings(
    rows: list[dict[str, Any]], queries: dict[str, Any]
) -> Iterator[tuple[str, dict[str, Any], list[dict[str, Any]]]]:
    if not queries:
        return
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_id[normalize_query_id(row.get("id", ""))].append(row)
    for key, entry in queries.items():
        query_id, sep, segment = key.partition("#")
        candidates = by_id.get(normalize_query_id(query_id), [])
        run = None
        if sep:
            variant = _PLAN_VARIANT.fullmatch(segment)
            if variant is None:
                raise ValueError(f"Invalid plan variant {key!r}")
            stream, phase, run, iteration = variant.groups()
            if iteration is not None and (
                type(entry.get("iteration")) is not int or entry["iteration"] != int(iteration)
            ):
                raise ValueError(f"Plan variant {key!r} does not match its iteration")
            candidates = [
                row
                for row in candidates
                if str(row.get("stream", 0)) == stream and (phase is None or phase == (row.get("test_type") or ""))
            ]
        expected_run = 2 if run or (candidates and all(row.get("run") == 2 for row in candidates)) else 1
        matches = [
            row
            for row in candidates
            if (row.get("run") or 1) == expected_run
            and ("run" not in entry or entry["run"] == expected_run)
            and ("iteration" not in entry or row.get("iter") == entry["iteration"])
            and ("run_type" not in entry or row.get("run_type") == entry["run_type"])
        ]
        yield key, entry, matches


def bound_plan_index(rows: list[dict[str, Any]], queries: dict[str, Any]) -> dict[int, dict[str, Any]]:
    indexed: dict[int, dict[str, Any]] = {}
    for key, entry, matches in plan_bindings(rows, queries):
        if len(matches) > 1 or (matches and id(matches[0]) in indexed):
            raise ValueError(f"plan entry {key!r} is ambiguous across primary result query executions")
        if matches:
            indexed[id(matches[0])] = entry
    return indexed


def plan_capture_in_scope(scope: str | None, phase: str | None) -> bool:
    return scope != PLAN_CAPTURE_SCOPE_POWER or phase == "power"


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str | list | dict) and len(value) == 0)


def _slim_value(value: Any) -> Any:
    if isinstance(value, dict):
        slimmed = {key: _slim_value(item) for key, item in value.items()}
        return {key: item for key, item in slimmed.items() if not _is_empty(item)}
    if isinstance(value, list):
        return [_slim_value(item) for item in value]
    return value


def _slim_operator(node: Any, drop_metadata: bool) -> Any:
    if not isinstance(node, dict):
        return _slim_value(node)
    slimmed: dict[str, Any] = {}
    for key, value in node.items():
        if key == "children" and isinstance(value, list):
            item: Any = [_slim_operator(child, drop_metadata) for child in value]
        elif key == "physical_operator" and isinstance(value, dict):
            item = _slim_value({k: v for k, v in value.items() if not (drop_metadata and k == "platform_metadata")})
        else:
            item = _slim_value(value)
        if not _is_empty(item):
            slimmed[key] = item
    return slimmed


def _minify_raw_explain(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if not isinstance(parsed, dict | list):
        return text
    return json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)


def _slim_plan(plan: Any, drop_metadata: bool) -> Any:
    if not isinstance(plan, dict):
        return plan
    slimmed: dict[str, Any] = {}
    for key, value in plan.items():
        if key == "logical_root":
            item = _slim_operator(value, drop_metadata)
        elif key == "raw_explain_output":
            item = _minify_raw_explain(value)
        else:
            item = _slim_value(value)
        if not _is_empty(item) or key in REQUIRED_EMPTY_PLAN_FIELDS:
            slimmed[key] = item
    return slimmed


def _slim_entry(entry: Any, drop_metadata: bool) -> Any:
    if not isinstance(entry, dict):
        return entry
    slimmed: dict[str, Any] = {}
    for key, value in entry.items():
        item = _slim_plan(value, drop_metadata) if key == "plan" else _slim_value(value)
        if key == "plan" or not _is_empty(item):
            slimmed[key] = item
    return slimmed


def slim_plans_payload(payload: dict[str, Any], *, drop_platform_metadata: bool = False) -> dict[str, Any]:
    queries = payload.get("queries")
    if not isinstance(queries, dict):
        return dict(payload)
    return {**payload, "queries": {key: _slim_entry(entry, drop_platform_metadata) for key, entry in queries.items()}}


def _compact_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False) + "\n"


def _without_raw_explain(payload: dict[str, Any]) -> dict[str, Any]:
    queries = payload.get("queries")
    if not isinstance(queries, dict):
        return {**payload, RAW_EXPLAIN_OMITTED_KEY: True}
    stripped: dict[str, Any] = {}
    for key, entry in queries.items():
        plan = entry.get("plan") if isinstance(entry, dict) else None
        if isinstance(plan, dict) and "raw_explain_output" in plan:
            entry = {**entry, "plan": {k: v for k, v in plan.items() if k != "raw_explain_output"}}
        stripped[key] = entry
    return {**payload, "queries": stripped, RAW_EXPLAIN_OMITTED_KEY: True}


def plans_companion_text(payload: dict[str, Any], *, drop_platform_metadata: bool = False) -> str:
    slimmed = slim_plans_payload(payload, drop_platform_metadata=drop_platform_metadata)
    text = _compact_text(slimmed)
    if len(text.encode("utf-8")) <= PLANS_COMPANION_BYTE_CAP:
        return text
    return _compact_text(_without_raw_explain(slimmed))
