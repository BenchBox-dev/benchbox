from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.results.query_status import (
    bundle_failed_query_count,
    has_failed_query_validation,
    int_or_none,
    qualification_failed,
)

NON_CLEAN_VALIDATION_STATUSES: frozenset[str] = frozenset(
    {"failed", "interrupted", "timed_out", "partial", "error", "not_run", "not_validated", "uncertain", "unknown"}
)
NON_CLEAN_TRANSLATION_STATUSES: frozenset[str] = frozenset({"fallback", "failed"})
CLI_FAILURE_VALIDATION_STATUSES: frozenset[str] = frozenset({"failed", "interrupted", "timed_out", "partial", "error"})
UNVALIDATED_VALIDATION_STATUSES: frozenset[str] = NON_CLEAN_VALIDATION_STATUSES - CLI_FAILURE_VALIDATION_STATUSES


def normalize_validation_status(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("status")
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized or None


def validation_status_is_non_clean(value: Any) -> bool:
    status = normalize_validation_status(value)
    return status in NON_CLEAN_VALIDATION_STATUSES


def normalize_translation_status(value: Any) -> str | None:
    if isinstance(value, Mapping):
        value = value.get("status")
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized or None


def translation_status_is_non_clean(value: Any) -> bool:
    status = normalize_translation_status(value)
    return status in NON_CLEAN_TRANSLATION_STATUSES


def result_failed_query_count(result: Any) -> int:
    failed = int_or_none(getattr(result, "failed_queries", None))
    if failed is not None:
        return max(failed, 0)

    total = int_or_none(getattr(result, "total_queries", None))
    successful = int_or_none(getattr(result, "successful_queries", None))
    if total is not None and successful is not None and total > successful:
        return max(total - successful, 0)
    return 0


def _result_reason(result: Any, failing_validation_statuses: frozenset[str]) -> str | None:
    failed = result_failed_query_count(result)
    if failed:
        noun = "query" if failed == 1 else "queries"
        return f"{failed} failed {noun}"

    if has_failed_query_validation(getattr(result, "query_results", None)):
        return "query validation failed"

    status = normalize_validation_status(getattr(result, "validation_status", None))
    if status in failing_validation_statuses:
        return f"validation_status={status}"

    translation_status = _result_translation_status(result)
    if translation_status in NON_CLEAN_TRANSLATION_STATUSES:
        return f"translation_status={translation_status}"
    return None


def result_non_clean_reason(result: Any) -> str | None:
    return _result_reason(result, NON_CLEAN_VALIDATION_STATUSES)


def result_is_clean_pass(result: Any) -> bool:
    return result_non_clean_reason(result) is None


def result_cli_failure_reason(result: Any) -> str | None:
    return _result_reason(result, CLI_FAILURE_VALIDATION_STATUSES)


def result_unvalidated_reason(result: Any) -> str | None:
    if result_failed_query_count(result) or has_failed_query_validation(getattr(result, "query_results", None)):
        return None

    status = normalize_validation_status(getattr(result, "validation_status", None))
    if status in UNVALIDATED_VALIDATION_STATUSES:
        return f"validation_status={status}"
    return None


def bundle_non_clean_reason(data: dict[str, Any]) -> str | None:
    failed = bundle_failed_query_count(data)
    if failed:
        noun = "query" if failed == 1 else "queries"
        return f"{failed} failed {noun}"

    if has_failed_query_validation(data.get("queries")):
        return "query validation failed"

    status = _bundle_validation_status(data)
    if status in NON_CLEAN_VALIDATION_STATUSES:
        return f"validation_status={status}"

    translation_status = _bundle_translation_status(data)
    if translation_status in NON_CLEAN_TRANSLATION_STATUSES:
        return f"translation_status={translation_status}"
    return None


def bundle_is_clean_pass(data: dict[str, Any]) -> bool:
    return bundle_non_clean_reason(data) is None


def _result_translation_status(result: Any) -> str | None:
    execution_metadata = getattr(result, "execution_metadata", None)
    if not isinstance(execution_metadata, Mapping):
        return None
    return normalize_translation_status(execution_metadata.get("translation"))


def _bundle_validation_status(data: dict[str, Any]) -> str | None:
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    return normalize_validation_status(summary.get("validation"))


def _bundle_translation_status(data: dict[str, Any]) -> str | None:
    execution = data.get("execution")
    if not isinstance(execution, dict):
        return None
    return normalize_translation_status(execution.get("translation"))


def _stage_failed(stage: Any) -> bool:
    return isinstance(stage, dict) and stage.get("status") == "FAILED" and isinstance(stage.get("stage"), str)


def _failed_stage_cause(stage: dict[str, Any]) -> str:
    cause = f"{stage['stage'].replace('_', ' ')} validation failed"
    errors = [str(error) for error in stage.get("errors") or ()]
    return f"{cause}: {'; '.join(errors[:3])}" if errors else cause


def _failed_row_evidence(query: Any) -> dict[str, Any] | None:
    evidence = query.get("row_count_validation") if isinstance(query, dict) else None
    if isinstance(evidence, dict) and str(evidence.get("status") or "").upper() == "FAILED":
        return evidence
    return None


def _failed_query_validation_cause(query_results: Any) -> str | None:
    if not has_failed_query_validation(query_results):
        return None
    failed = [(query, evidence) for query in query_results if (evidence := _failed_row_evidence(query)) is not None]
    if not failed:
        return "query validation failed"
    query, evidence = failed[0]
    parts = []
    if query.get("stream_id") is not None:
        parts.append(f"stream {query['stream_id']}")
    if query.get("query_id") is not None:
        parts.append(f"query {query['query_id']}")
    if evidence.get("expected") is not None:
        parts.append(f"expected {evidence['expected']} rows")
    if evidence.get("actual") is not None:
        parts.append(f"observed {evidence['actual']}")
    if evidence.get("error"):
        parts.append(str(evidence["error"]))
    cause = "query validation failed" if len(failed) == 1 else f"query validation failed in {len(failed)} queries"
    return f"{cause}: {', '.join(parts)}" if parts else cause


QUALIFICATION_SUMMARY_STATEMENTS = 3
QUALIFICATION_SUMMARY_DETAIL_CHARS = 160


def _failing_qualification_statement(entry: Any) -> tuple[str, str] | None:
    if not isinstance(entry, Mapping):
        return None
    verdict = str(entry.get("verdict") or "").strip().lower()
    if verdict in {"", "match"} or verdict.startswith("classified:"):
        return None
    name = f"Q{entry.get('statement') or '?'}"
    rows, expected = entry.get("rows"), entry.get("expected_rows")
    counts = f"expected {expected} rows, observed {rows}" if rows is not None and expected is not None else ""
    text = f"{name} {verdict}"
    if counts:
        text += f" ({counts})"
    detail = " ".join(str(entry.get("detail") or "").split())
    if detail:
        if len(detail) > QUALIFICATION_SUMMARY_DETAIL_CHARS:
            detail = detail[: QUALIFICATION_SUMMARY_DETAIL_CHARS - 3] + "..."
        text += f" ({detail})"
    return text, f"{name} ({counts})" if counts else name


def _qualification_failure_cause(details: Any) -> str:
    receipt = details.get("qualification") if isinstance(details, Mapping) else None
    statements = receipt.get("statements") if isinstance(receipt, Mapping) else None
    if not isinstance(statements, (list, tuple)):
        return "qualification failed"
    failing = [item for entry in statements if (item := _failing_qualification_statement(entry))]
    if not failing:
        return "qualification failed"
    if len(failing) == 1:
        return f"qualification failed: {failing[0][0]}"
    shown = [text for text, _ in failing[:QUALIFICATION_SUMMARY_STATEMENTS]]
    hidden = [short for _, short in failing[QUALIFICATION_SUMMARY_STATEMENTS:]]
    tail = f"; +{len(hidden)} more: {', '.join(hidden)}" if hidden else ""
    return f"qualification failed in {len(failing)} statements: {'; '.join(shown)}{tail}"


def validation_failure_summary(result: Any) -> str:
    details = getattr(result, "validation_details", None)
    cause = details.get("error") if isinstance(details, dict) else None
    if not cause and qualification_failed(details):
        cause = _qualification_failure_cause(details)
    if not cause and isinstance(details, dict):
        cause = next(
            (_failed_stage_cause(stage) for stage in details.get("stages") or () if _stage_failed(stage)),
            None,
        )
    if not cause:
        cause = _failed_query_validation_cause(getattr(result, "query_results", None))
    summary = f"Benchmark failed: {result.validation_status}"
    return f"{summary}: {cause}" if cause else summary
