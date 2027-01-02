from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from benchbox.core.execution_engine import NOT_CAPTURED
from benchbox.core.results import comparison_identity, corpus_rule
from benchbox.core.results.comparison_modes import bundle_timing_method
from benchbox.core.results.execution_variant import money_float_exceptions, money_state, read_table_mode
from benchbox.core.results.power_stream_policy import cohort_power_sequence
from benchbox.core.results.query_workload_policy import bundle_query_workload_tag
from benchbox.core.results.schema import recorded_compliance_class

LANE_PHASES = {
    corpus_rule.LANE_COMBINED: "combined",
    corpus_rule.LANE_POWER_ONLY: "power",
    corpus_rule.LANE_SUBSCALE: "power",
    corpus_rule.LANE_THROUGHPUT: "throughput",
}

_OTHER_PROGRAMS_UNKNOWN_REASONS = ("engine_outside_benchbox", "query_phase_too_short")


class UndeterminedOutcomeError(ValueError):
    pass


def lane_phase(lane: str, data: Mapping[str, Any]) -> str:
    fixed = LANE_PHASES.get(lane)
    if fixed is not None:
        return fixed
    ran = corpus_rule.phases_ran(data) or frozenset()
    only_throughput = corpus_rule.PHASE_THROUGHPUT in ran and corpus_rule.PHASE_POWER not in ran
    return LANE_PHASES[corpus_rule.LANE_THROUGHPUT if only_throughput else corpus_rule.LANE_POWER_ONLY]


def derive_outcome(
    data: Mapping[str, Any], bundle_path: Path, *, validation_status: str | None, failed_query_count: int
) -> corpus_rule.Outcome:
    facts = corpus_rule.facts_from_result(
        data,
        known_defects=corpus_rule.sidecar_known_defects(bundle_path),
        validation_status=validation_status,
        failed_queries=failed_query_count,
    )
    outcome = corpus_rule.derive_outcome(facts)
    if outcome.class_name == corpus_rule.CLASS_UNDETERMINED:
        raise UndeterminedOutcomeError(
            f"{bundle_path}: the corpus rule cannot place this result; missing facts: {', '.join(outcome.missing_facts)}"
        )
    return outcome


def unranked_reason(outcome: corpus_rule.Outcome) -> str | None:
    if outcome.lanes:
        return None
    return outcome.held_reason or f"not_ranked_{outcome.class_name}"


def compliance_class(
    outcome: corpus_rule.Outcome,
    data: Mapping[str, Any],
    *,
    validation_status: str | None,
    failed_query_count: int,
) -> str | None:
    facts = corpus_rule.facts_from_result(data, validation_status=validation_status, failed_queries=failed_query_count)
    benchmark = data.get("benchmark")
    stamp = benchmark.get("compliance_class") if isinstance(benchmark, Mapping) else None
    return recorded_compliance_class(
        outcome, facts, requested_class=stamp if isinstance(stamp, str) else None, validation_status=validation_status
    )


def observed_engine(recorded: str | None) -> str | None:
    return None if not recorded or recorded == NOT_CAPTURED else recorded


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _reading(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def machine_load_columns(data: Mapping[str, Any]) -> dict[str, Any]:
    environment = _mapping(data.get("environment"))
    cpu_counts = (environment.get("cpu_count"), _mapping(environment.get("client_host")).get("cpu_count"))
    cpu_count = next((count for count in cpu_counts if type(count) is int and count > 0), None)
    load = _mapping(_mapping(environment.get("host_load")).get("start")).get("load_average")
    readings = load[:2] if cpu_count and isinstance(load, list) and len(load) == 3 else (None, None)
    one_minute, five_minutes = (_reading(value) for value in readings)
    use = _mapping(environment.get("query_phase_cpu"))
    reason = use.get("unknown_reason")
    return {
        "start_load_1m_per_cpu": None if one_minute is None else one_minute / cpu_count,
        "start_load_5m_per_cpu": None if five_minutes is None else five_minutes / cpu_count,
        "other_programs_cores": _reading(use.get("other_programs_cores")) if reason is None else None,
        "other_programs_unknown_reason": reason if reason in _OTHER_PROGRAMS_UNKNOWN_REASONS else None,
    }


def corpus_columns(
    outcome: corpus_rule.Outcome,
    data: Mapping[str, Any],
    *,
    variant_id: str,
    recorded_observed_engine: str | None,
    validation_status: str | None,
    failed_query_count: int,
) -> dict[str, Any]:
    identity = comparison_identity.comparison_identity(data, variant_id)
    table_mode, external_format = read_table_mode(data)
    version = identity.comparison_version
    return {
        "compliance_class": compliance_class(
            outcome, data, validation_status=validation_status, failed_query_count=failed_query_count
        ),
        "corpus_class": outcome.class_name,
        "corpus_lanes": list(outcome.lanes),
        "corpus_labels": list(outcome.labels),
        "comparison_identity": identity.label,
        "comparison_version": version.text,
        "version_is_release": version.is_release,
        "observed_engine": observed_engine(recorded_observed_engine),
        "row_count_evidence_label": (
            corpus_rule.ROW_COUNTS_NOT_CHECKED_LABEL
            if corpus_rule.ROW_COUNTS_NOT_CHECKED_LABEL in outcome.labels
            else None
        ),
        "iteration_label": (
            corpus_rule.SINGLE_ITERATION_LABEL if corpus_rule.SINGLE_ITERATION_LABEL in outcome.labels else None
        ),
        "power_sequence": cohort_power_sequence(data),
        "workload_revision": bundle_query_workload_tag(data),
        "money_arithmetic": money_state(data),
        "money_float_exceptions": money_float_exceptions(data),
        "table_mode": table_mode,
        "external_format": external_format,
        "timing_method": int(bundle_timing_method(data)),
        **machine_load_columns(data),
    }
