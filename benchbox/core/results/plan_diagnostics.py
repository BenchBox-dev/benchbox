from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from benchbox.core.results.loader import iter_query_results
from benchbox.core.results.plans_companion import plan_error_matches
from benchbox.core.results.query_normalizer import normalize_query_id

_FAILURE_MESSAGES = {
    "not_supported": "query plan capture is not supported on this platform",
    "unsupported": "query plan capture is not supported on this platform",
    "not_selected": "not selected by the plan_queries filter; add the query to it and rerun",
    "not_captured": "plan capture was not attempted for this execution",
    "explain_failed": "the engine refused or failed the plan request; check the run log",
    "timeout": "plan capture timed out; check the run log",
    "parser_unavailable": "no query plan parser is available for this platform",
    "parse_error": "the engine's plan output could not be parsed",
    "serialization_error": "the captured plan could not be saved",
    "raw_plan_withheld": "raw engine text was withheld from public export; inspect the original local result",
    "private_path_withheld": "the plan contained a private path and was withheld; inspect the original local result",
    "credential_withheld": "a possible credential was withheld; inspect the original local result",
}
_UNKNOWN_FAILURE = "capture_failed"
_UNKNOWN_FAILURE_MESSAGE = "plan capture failed; check the run log"
_SCOPE_KEYS = ("stream_id", "iteration", "test_type", "run")
_VERSION_DETAIL_PREFIX = "Plans are not comparable: fingerprint version "
VERSION_CAUSE = "plans come from different BenchBox versions"


def plan_failures(errors: Iterable[dict[str, Any]], query_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    target = normalize_query_id(query_id)
    failures: list[dict[str, Any]] = []
    for record in errors:
        if normalize_query_id(record.get("query_id", "")) != target:
            continue
        if not any(plan_error_matches(record, row) for row in rows):
            continue
        code = record.get("reason")
        if not isinstance(code, str) or code not in _FAILURE_MESSAGES:
            code = _UNKNOWN_FAILURE
        failure = {"reason": code, "message": _FAILURE_MESSAGES.get(code, _UNKNOWN_FAILURE_MESSAGE)}
        for key in _SCOPE_KEYS:
            value = record.get(key)
            if key == "test_type":
                if value in ("power", "throughput", "maintenance"):
                    failure[key] = value
            elif str(value).isascii() and str(value).isdecimal():
                failure[key] = value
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
