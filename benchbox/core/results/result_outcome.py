from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from benchbox.core.results import corpus_rule
from benchbox.core.results.builder import normalize_benchmark_id
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.schema import _build_phases_block, _build_query_results_section
from benchbox.core.results.status import normalize_validation_status, result_failed_query_count, result_non_clean_reason
from benchbox.core.results.subscale_policy import result_gateway_routed, result_query_generator
from benchbox.core.results.tpcdi_audit import tpcdi_bundle_view


def facts_for_result(result: Any) -> corpus_rule.Facts:
    source_facts = getattr(result, "_tpcdi_source_facts", None)
    if source_facts is not None:
        if source_facts.validation_failed or source_facts.tpcdi_problems != ():
            return source_facts
        if normalize_validation_status(result.validation_status) != "passed" or result_non_clean_reason(result):
            return replace(source_facts, validation_failed=True)
        view = tpcdi_bundle_view(vars(result))
        view["benchmark"]["id"] = result.benchmark_id
        view["summary"]["validation"] = result.validation_status
        view["phases"] = _build_phases_block(result)
        return replace(
            source_facts,
            scale_factor=result.scale_factor,
            gateway_routed=source_facts.gateway_routed or result_gateway_routed(result),
            unverified_native_query_generator=(
                source_facts.unverified_native_query_generator
                or corpus_rule.unverified_native_query_generator_used(result_query_generator(result))
            ),
            tpcdi_problems=corpus_rule.tpcdi_evidence_problems(view),
        )
    data = getattr(result, "_corpus_rule_data", None)
    if data is not None:
        return corpus_rule.facts_from_result(data)
    benchmark = getattr(result, "benchmark_id", None)
    if not benchmark:
        name = getattr(result, "benchmark_name", None)
        benchmark = normalize_benchmark_id(name) if isinstance(name, str) else None
    phases = _build_phases_block(result) if hasattr(result, "execution_phases") else None
    queries = _build_query_results_section(result)[1] if getattr(result, "query_results", None) else []
    data = {
        "benchmark": {"id": benchmark, "scale_factor": getattr(result, "scale_factor", None)},
        "platform": {"gateway": {"routed": result_gateway_routed(result)}},
        "config": {"query_generator": result_query_generator(result)},
        "phases": phases,
        "summary": {"validation": getattr(result, "validation_status", None)},
        "queries": queries,
    }
    if corpus_rule.normalize_benchmark_id(benchmark) == "tpcdi":
        view = tpcdi_bundle_view(vars(result))
        data["benchmark"] = {**view["benchmark"], "id": benchmark}
        data["execution"] = view["execution"]
        data["platform"].update(view["platform"])
        data["config"].update(view["config"])
        data["summary"] = {**data["summary"], **view["summary"]}
        data["result_schema_version"] = view["result_schema_version"]
    facts = corpus_rule.facts_from_result(data, failed_queries=result_failed_query_count(result))
    return replace(facts, validation_failed=True) if result_non_clean_reason(result) else facts


def outcome_for_result(result: Any) -> corpus_rule.Outcome:
    if not isinstance(result, BenchmarkResults):
        return outcome_from_stored_facts(None)
    return corpus_rule.derive_outcome(facts_for_result(result))


def facts_to_json(facts: corpus_rule.Facts) -> str:
    return json.dumps(
        {
            "benchmark": facts.benchmark,
            "scale_factor": facts.scale_factor,
            "phases": None if facts.phases is None else sorted(facts.phases),
            "streams": facts.streams,
            "gateway_routed": facts.gateway_routed,
            "unverified_native_query_generator": facts.unverified_native_query_generator,
            "known_defect": facts.known_defect,
            "validation_failed": facts.validation_failed,
            "public_validation_refused": facts.public_validation_refused,
            "row_counts_checked": facts.row_counts_checked,
            "measured_iterations": facts.measured_iterations,
            "tpcdi_problems_v2": None if facts.tpcdi_problems is None else list(facts.tpcdi_problems),
            "median_of_runs": facts.median_of_runs,
            "retired_strategy": facts.retired_strategy,
        },
        sort_keys=True,
    )


def facts_from_json(text: str | None) -> corpus_rule.Facts | None:
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, Mapping) or not isinstance(payload.get("phases"), list):
        return None
    benchmark = payload.get("benchmark")
    problems = payload.get("tpcdi_problems_v2")
    if isinstance(problems, list):
        tpcdi_problems: tuple[str, ...] | None = tuple(str(problem) for problem in problems)
    elif corpus_rule.normalize_benchmark_id(benchmark) == "tpcdi":
        tpcdi_problems = (corpus_rule.TPCDI_RESULT_BLOCK_MISSING,)
    else:
        tpcdi_problems = None
    median_of_runs = payload.get("median_of_runs")
    return corpus_rule.Facts(
        benchmark=benchmark,
        scale_factor=payload.get("scale_factor"),
        phases=frozenset(str(phase) for phase in payload["phases"]),
        streams=payload.get("streams"),
        gateway_routed=bool(payload.get("gateway_routed")),
        unverified_native_query_generator=bool(
            payload.get("unverified_native_query_generator") or payload.get("native_query_generator")
        ),
        known_defect=bool(payload.get("known_defect")),
        retired_strategy=payload.get("retired_strategy")
        or (corpus_rule.HELD_RETIRED_XML_READER if payload.get("retired_xml_reader") else None),
        validation_failed=bool(payload.get("validation_failed")),
        public_validation_refused=bool(payload.get("public_validation_refused")),
        row_counts_checked=bool(payload.get("row_counts_checked", True)),
        measured_iterations=_positive_int(payload.get("measured_iterations")),
        tpcdi_problems=tpcdi_problems,
        median_of_runs=median_of_runs
        if isinstance(median_of_runs, int) and not isinstance(median_of_runs, bool) and median_of_runs >= 2
        else None,
    )


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def outcome_from_stored_facts(text: str | None) -> corpus_rule.Outcome:
    facts = facts_from_json(text)
    if facts is None:
        facts = corpus_rule.Facts(benchmark=None, scale_factor=None, phases=None)
    return corpus_rule.derive_outcome(facts)


POWER_SCORE_SOURCES = frozenset(
    {
        corpus_rule.SCORE_QPH_AND_POWER,
        corpus_rule.SCORE_FROM_TIMINGS,
        corpus_rule.SCORE_POWER_QUERY_TIMINGS_ONLY,
        corpus_rule.SCORE_POWER_FROM_TIMINGS,
    }
)
THROUGHPUT_SCORE_SOURCES = frozenset(
    {
        corpus_rule.SCORE_QPH_AND_POWER,
        corpus_rule.SCORE_FROM_TIMINGS,
        corpus_rule.SCORE_THROUGHPUT_FROM_TIMINGS,
    }
)
QPH_SCORE_SOURCES = frozenset({corpus_rule.SCORE_QPH_AND_POWER})
SPEC_METRIC_SCORE_SOURCES = {
    "power_at_size": POWER_SCORE_SOURCES,
    "throughput_at_size": THROUGHPUT_SCORE_SOURCES,
    "qph_at_size": QPH_SCORE_SOURCES,
}


def supports_spec_metric(outcome: corpus_rule.Outcome, metric: str) -> bool:
    if outcome.held_reason is not None:
        return False
    return outcome.score_source in SPEC_METRIC_SCORE_SOURCES.get(metric, ())


def admitted_for_ranking(outcome: corpus_rule.Outcome, include_unofficial: bool, metric: str) -> bool:
    if metric in SPEC_METRIC_SCORE_SOURCES and not supports_spec_metric(outcome, metric):
        return False
    if include_unofficial:
        return outcome.maintainer_admission and outcome.held_reason is None and outcome.score_source is not None
    return outcome.ranked and outcome.public_admission


def facts_describe_result(facts: corpus_rule.Facts, result: BenchmarkResults) -> bool:
    benchmark = corpus_rule.normalize_benchmark_id(getattr(result, "benchmark_id", None))
    scale = getattr(result, "scale_factor", None)
    return (
        benchmark is not None
        and benchmark == corpus_rule.normalize_benchmark_id(facts.benchmark)
        and isinstance(scale, int | float)
        and facts.scale_factor is not None
        and abs(float(scale) - facts.scale_factor) < 1e-9
    )


def outcome_words(outcome: corpus_rule.Outcome) -> tuple[str, str]:
    if outcome.class_name == corpus_rule.CLASS_UNDETERMINED:
        missing = ", ".join(outcome.missing_facts) or corpus_rule.MISSING_PHASES
        return (
            corpus_rule.CLASS_UNDETERMINED,
            f"Undetermined: facts missing ({missing}); re-import the result file to derive its class",
        )
    if outcome.held_reason == corpus_rule.HELD_NO_TIMED_PHASE:
        return outcome.class_name, "Not a result: no timed phase ran"
    return outcome.class_name, "; ".join(outcome.labels)
