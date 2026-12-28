from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any

from benchbox.core.results import corpus_rule
from benchbox.core.results.loader import (
    ResultLoadError,
    UnsupportedSchemaError,
    load_result_file,
)
from benchbox.core.results.result_outcome import facts_for_result
from benchbox.core.results.status import (
    result_failed_query_count,
    result_non_clean_reason,
    result_unvalidated_reason,
)


class SubmitTerminalState(str, Enum):
    submittable = "submittable"
    unofficial = "unofficial"
    query_failure = "query_failure"
    schema_violation = "schema_violation"
    bundle_load_error = "bundle_load_error"
    unvalidated = "unvalidated"
    missing_manifest = "missing_manifest"


def result_public_refusal(result: Any) -> str | None:
    return corpus_rule.public_refusal_for_facts(facts_for_result(result))


PUBLIC_REFUSAL_REASONS = {
    corpus_rule.HELD_GATEWAY_ROUTED: "unofficial_nonstandard",
    corpus_rule.HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR: "unofficial_nonstandard",
    corpus_rule.CLASS_SUBSCALE: "unofficial_subscale",
    corpus_rule.HELD_FAILED_VALIDATION: "validation_failed",
    corpus_rule.HELD_NO_TIMED_PHASE: "no_timed_phase",
    corpus_rule.CLASS_UNDETERMINED: "undetermined",
}


def result_public_refusal_reason(result: Any) -> str | None:
    refusal = result_public_refusal(result)
    return None if refusal is None else PUBLIC_REFUSAL_REASONS.get(refusal, refusal)


def result_refused_at_submission(result: Any) -> bool:
    return result_public_refusal(result) is not None


def result_unchecked_reference_reason(result: Any) -> str | None:
    if not facts_for_result(result).public_validation_refused:
        return None
    reasons = Counter(
        str(validation.get("warning") or "no reason recorded").split(". Actual rows returned", 1)[0]
        for row in getattr(result, "query_results", None) or ()
        if isinstance(row, Mapping)
        and isinstance(validation := row.get("row_count_validation"), Mapping)
        and validation.get("status") == "SKIPPED"
    )
    summary = "row counts were not checked against the reference for this benchmark and scale"
    if not reasons:
        return summary
    reason, count = reasons.most_common(1)[0]
    return f"{summary}; {count} of {sum(reasons.values())} skipped rows: {reason}"


def classify_loaded_result(result: Any) -> SubmitTerminalState:
    refusal = result_public_refusal(result)
    if refusal in (
        corpus_rule.HELD_GATEWAY_ROUTED,
        corpus_rule.CLASS_SUBSCALE,
        corpus_rule.HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR,
    ):
        return SubmitTerminalState.unofficial
    if refusal is not None and refusal != corpus_rule.HELD_FAILED_VALIDATION:
        return SubmitTerminalState.schema_violation

    non_clean_reason = result_non_clean_reason(result)
    if non_clean_reason:
        if result_failed_query_count(result):
            return SubmitTerminalState.query_failure
        if result_unvalidated_reason(result):
            return SubmitTerminalState.unvalidated
        return SubmitTerminalState.schema_violation
    if refusal == corpus_rule.HELD_FAILED_VALIDATION:
        return SubmitTerminalState.unvalidated
    return SubmitTerminalState.submittable


def classify_result_path(result_json: Path | str | None) -> SubmitTerminalState:
    return classify_result_with_payload(result_json)[0]


def classify_result_with_payload(
    result_json: Path | str | None,
) -> tuple[SubmitTerminalState, dict[str, Any] | None]:
    if result_json is None:
        return SubmitTerminalState.missing_manifest, None
    try:
        result, raw = load_result_file(Path(result_json).expanduser())
    except FileNotFoundError:
        return SubmitTerminalState.missing_manifest, None
    except (ValueError, OSError, ResultLoadError, UnsupportedSchemaError):
        return SubmitTerminalState.bundle_load_error, None
    return classify_loaded_result(result), raw
