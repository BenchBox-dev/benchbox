from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from benchbox.core.results.loader import iter_query_results
from benchbox.core.results.query_normalizer import normalize_query_id

_FAILURE_MESSAGES = {
    "not_supported": "query plan capture is not supported on this platform",
    "not_selected": "not selected by the plan_queries filter; add the query to it and rerun",
    "not_captured": "plan capture was not attempted for this execution",
    "explain_failed": "the engine refused or failed the plan request; check the run log",
    "timeout": "plan capture timed out; check the run log",
    "parser_unavailable": "no query plan parser is available for this platform",
    "parse_error": "the engine's plan output could not be parsed",
    "serialization_error": "the captured plan could not be saved",
}
_UNKNOWN_FAILURE = "capture_failed"
_UNKNOWN_FAILURE_MESSAGE = "plan capture failed; check the run log"
_SCOPE_KEYS = ("stream_id", "iteration", "test_type")
_VERSION_DETAIL_PREFIX = "Plans are not comparable: fingerprint version "
VERSION_CAUSE = "plans come from different BenchBox versions"


def _same_execution(record: dict[str, Any], row: dict[str, Any]) -> bool:
    stream = row.get("stream_id", row.get("stream")) or 0
    iteration = row.get("iteration", row.get("iter"))
    test_type = row.get("test_type")
    if record.get("stream_id") is not None and str(record["stream_id"]) != str(stream):
        return False
    if record.get("iteration") is not None and iteration is not None and str(record["iteration"]) != str(iteration):
        return False
    if record.get("test_type") and test_type and str(record["test_type"]).lower() != str(test_type).lower():
        return False
    return record.get("run") is None or str(record["run"]) == str(row.get("run") or 1)


def plan_failures(errors: Iterable[dict[str, Any]], query_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    target = normalize_query_id(query_id)
    measured = [row for row in rows if row.get("run_type") != "warmup"]
    failures: list[dict[str, Any]] = []
    for record in errors:
        if normalize_query_id(record.get("query_id", "")) != target:
            continue
        if not any(_same_execution(record, row) for row in measured):
            continue
        code = record.get("reason")
        if code not in _FAILURE_MESSAGES:
            code = _UNKNOWN_FAILURE
        failure = {"reason": code, "message": _FAILURE_MESSAGES.get(code, _UNKNOWN_FAILURE_MESSAGE)}
        failure.update({key: record[key] for key in _SCOPE_KEYS if record.get(key) is not None})
        if failure not in failures:
            failures.append(failure)
    return failures


def run_plan_failures(results: Any, query_id: str) -> list[dict[str, Any]]:
    errors = getattr(results, "plan_capture_errors", None)
    if not errors:
        return []
    target = normalize_query_id(query_id)
    rows = [row for row in iter_query_results(results) if normalize_query_id(row.get("query_id", "")) == target]
    if any(row.get("query_plan") is not None for row in rows):
        return []
    return plan_failures(errors, query_id, rows)


def describe_plan_failures(failures: list[dict[str, Any]]) -> str:
    scopes: dict[str, list[str]] = {}
    for failure in failures:
        labels = scopes.setdefault(failure["message"], [])
        label = " ".join(f"{key.removesuffix('_id')} {failure[key]}" for key in _SCOPE_KEYS if key in failure)
        if label:
            labels.append(label)
    return "; ".join(f"{message} ({', '.join(labels)})" if labels else message for message, labels in scopes.items())


def plan_failure_warnings(runs: dict[str, Any], query_ids: Iterable[str] | None = None) -> list[str]:
    lines: list[str] = []
    for label, results in runs.items():
        if not getattr(results, "plan_capture_errors", None):
            continue
        wanted = query_ids
        if wanted is None:
            wanted = dict.fromkeys(str(row["query_id"]) for row in iter_query_results(results) if row.get("query_id"))
        by_reason: dict[str, list[str]] = {}
        for query_id in wanted:
            if failures := run_plan_failures(results, query_id):
                by_reason.setdefault(describe_plan_failures(failures), []).append(query_id)
        lines.extend(f"Warning: no query plan in {label} for {', '.join(ids)}: {why}" for why, ids in by_reason.items())
    return lines


def not_comparable_causes(differences: Iterable[Any]) -> list[str]:
    causes = (
        VERSION_CAUSE
        if change.details.startswith(_VERSION_DETAIL_PREFIX)
        else change.details.removeprefix("Plans are not comparable: ")
        for change in differences
        if change.change_type == "not_comparable"
    )
    return list(dict.fromkeys(causes))
