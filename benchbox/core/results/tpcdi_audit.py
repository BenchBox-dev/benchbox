from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from benchbox.core.results import corpus_rule
from benchbox.core.results.platform_info import platform_info_entry
from benchbox.core.results.schema_policy import CURRENT_SCHEMA_VERSION
from benchbox.core.results.status import validation_status_is_non_clean
from benchbox.core.results.subscale_policy import normalize_tpc_benchmark_id

TPCDI_BENCHMARK_ID = "tpcdi"
TPCDI_AUDIT_ROLE_SUT = "sut"
TPCDI_AUDIT_ROLE_EXPORT = "duckdb-export"
TPCDI_AUDIT_ROLES = (TPCDI_AUDIT_ROLE_SUT, TPCDI_AUDIT_ROLE_EXPORT)
UNAUDITED_VALIDATION_STATUS = "NOT_VALIDATED"
LEGACY_TPCDI_NOTE = "Legacy TPC-DI result from a withdrawn workload; not validated."
LEGACY_METADATA_KEY = "legacy_result_note"
LEGACY_TPCDI_REFUSAL = f"{LEGACY_TPCDI_NOTE} It cannot be compared, published or submitted."


def is_tpcdi_id(value: Any) -> bool:
    return normalize_tpc_benchmark_id(value) == TPCDI_BENCHMARK_ID


def _query_view(row: Mapping[str, Any]) -> dict[str, Any]:
    seconds = row.get("execution_time_seconds")
    if isinstance(seconds, int | float) and not isinstance(seconds, bool):
        duration = seconds * 1000.0
    else:
        duration = row.get("ms", row.get("execution_time_ms"))
    return {
        "id": row.get("query_id", row.get("id")),
        "ms": duration,
        "status": row.get("status"),
        "run_type": row.get("run_type"),
    }


def tpcdi_bundle_view(state: Mapping[str, Any]) -> dict[str, Any]:
    benchmark: dict[str, Any] = {
        "id": TPCDI_BENCHMARK_ID,
        "scale_factor": state.get("scale_factor"),
        "data_generation_hash": state.get("data_generation_hash"),
        "data_generator_backend": state.get("data_generator_backend"),
        "data_generator_backend_version": state.get("data_generator_backend_version"),
        "manifest_hash": state.get("manifest_hash"),
    }
    if state.get("data_generator_output_contract") is not None:
        benchmark["data_generator_output_contract"] = state["data_generator_output_contract"]
    if state.get("tpcdi") is not None:
        benchmark["tpcdi"] = state["tpcdi"]
    rows = state.get("query_results")
    context = state.get("execution_context")
    metadata = state.get("execution_metadata")
    platform = state.get("platform_info")
    config_mode = metadata.get("mode") if isinstance(metadata, Mapping) else None
    platform_mode = platform.get("execution_mode") if isinstance(platform, Mapping) else None
    context_mode = context.get("mode") if isinstance(context, Mapping) else None
    platform_view: dict[str, Any] = {"name": state.get("platform"), "config": {"execution_mode": platform_mode}}
    engine = platform_info_entry(platform, "execution_engine") if isinstance(platform, Mapping) else None
    if isinstance(engine, Mapping):
        platform_view["execution_engine"] = engine
    return {
        "result_schema_version": state.get("_tpcdi_source_schema_version") or CURRENT_SCHEMA_VERSION,
        "benchmark": benchmark,
        "execution": {"mode": context_mode},
        "platform": platform_view,
        "config": {"mode": config_mode},
        "summary": {"tpc_metrics": state.get("tpcdi_metrics") or {}},
        "queries": [_query_view(row) for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else [],
    }


def audited_validation_status(
    benchmark_ids: Iterable[Any],
    validation_status: Any,
    evidence_problems: Callable[[], tuple[str, ...] | None],
) -> Any:
    if not any(is_tpcdi_id(candidate) for candidate in benchmark_ids):
        return validation_status
    if validation_status_is_non_clean(validation_status):
        return validation_status
    if corpus_rule.tpcdi_open() and evidence_problems() == ():
        return validation_status
    return UNAUDITED_VALIDATION_STATUS


def enforce_tpcdi_audit_rule(result: Any) -> None:
    state = vars(result)
    if "execution_context" not in state:
        return
    metadata = state.get("execution_metadata")
    status = audited_validation_status(
        (
            state["benchmark_name"],
            state.get("_benchmark_id_override"),
            metadata.get("benchmark_id") if isinstance(metadata, Mapping) else None,
        ),
        state["validation_status"],
        lambda: corpus_rule.tpcdi_evidence_problems(tpcdi_bundle_view(state)),
    )
    if status is not state["validation_status"]:
        object.__setattr__(result, "validation_status", status)


def mark_legacy_tpcdi_result(result: Any) -> None:
    if not is_tpcdi_id(getattr(result, "benchmark_id", None)) and not is_tpcdi_id(
        getattr(result, "benchmark_name", None)
    ):
        return
    block = getattr(result, "tpcdi", None)
    if isinstance(block, Mapping) and block:
        return
    metadata = dict(getattr(result, "execution_metadata", None) or {})
    metadata[LEGACY_METADATA_KEY] = LEGACY_TPCDI_NOTE
    result.execution_metadata = metadata


def legacy_tpcdi_note(result: Any) -> str | None:
    metadata = getattr(result, "execution_metadata", None)
    if not isinstance(metadata, Mapping):
        return None
    note = metadata.get(LEGACY_METADATA_KEY)
    return str(note) if note else None


def is_legacy_tpcdi_bundle(data: Any) -> bool:
    from benchbox.core.results.loader import reconstruct_benchmark_results

    try:
        return legacy_tpcdi_note(reconstruct_benchmark_results(data)) is not None
    except Exception:
        if not isinstance(data, Mapping):
            return False
        benchmark = data.get("benchmark")
        execution = data.get("execution")
        candidates = (
            benchmark.get("id") if isinstance(benchmark, Mapping) else None,
            benchmark.get("name") if isinstance(benchmark, Mapping) else None,
            execution.get("benchmark_id") if isinstance(execution, Mapping) else None,
        )
        return any(is_tpcdi_id(candidate) for candidate in candidates)
