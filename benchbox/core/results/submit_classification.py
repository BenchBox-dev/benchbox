from __future__ import annotations

import json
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
from benchbox.core.results.subscale_policy import result_native_query_generator


class SubmitTerminalState(str, Enum):
    submittable = "submittable"
    unofficial = "unofficial"
    query_failure = "query_failure"
    schema_violation = "schema_violation"
    bundle_load_error = "bundle_load_error"
    unvalidated = "unvalidated"
    missing_manifest = "missing_manifest"


NATIVE_QUERY_GENERATOR_REFUSAL = "native_query_generator"


def result_public_refusal(result: Any) -> str | None:
    refusal = corpus_rule.public_refusal_for_facts(facts_for_result(result))
    if refusal is None and result_native_query_generator(result):
        return NATIVE_QUERY_GENERATOR_REFUSAL
    return refusal


PUBLIC_REFUSAL_REASONS = {
    corpus_rule.HELD_GATEWAY_ROUTED: "unofficial_nonstandard",
    NATIVE_QUERY_GENERATOR_REFUSAL: "unofficial_nonstandard",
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


def classify_loaded_result(result: Any) -> SubmitTerminalState:
    refusal = result_public_refusal(result)
    if refusal in (corpus_rule.HELD_GATEWAY_ROUTED, corpus_rule.CLASS_SUBSCALE, NATIVE_QUERY_GENERATOR_REFUSAL):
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
    if result_json is None:
        return SubmitTerminalState.missing_manifest
    path = Path(result_json).expanduser()
    if not path.exists():
        return SubmitTerminalState.missing_manifest
    try:
        result, _raw = load_result_file(path)
    except FileNotFoundError:
        return SubmitTerminalState.missing_manifest
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, ResultLoadError, UnsupportedSchemaError):
        return SubmitTerminalState.bundle_load_error
    return classify_loaded_result(result)
