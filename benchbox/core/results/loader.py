from __future__ import annotations

import json
import logging
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any

from benchbox.core.errors import PlanParseError
from benchbox.core.execution_variant import MONEY_TYPE_KEY, resolve_variant_platform_id
from benchbox.core.query_plans.parsers.polars import PolarsQueryPlanParser
from benchbox.core.results.corpus_rule import (
    Facts,
    carries_tpcdi_evidence,
    facts_from_result,
    is_vector_search_section,
    tpcdi_execution_mode,
)
from benchbox.core.results.execution_variant import (
    money_state,
    read_execution_engine,
    read_money_type,
    read_platform_compute,
)
from benchbox.core.results.models import (
    BenchmarkResults,
    ExecutionPhases,
    MaintenanceOperation,
    MaintenanceTestPhase,
    MigrationPhase,
    NativeComparison,
    NativeComparisonEntry,
    PowerTestPhase,
    SetupPhase,
    ThroughputStream,
    ThroughputTestPhase,
)
from benchbox.core.results.plans_companion import plan_variant_segment
from benchbox.core.results.query_execution import (
    ROW_COUNT_VALIDATION_STREAM_FIELDS,
    query_execution_from_compact_v2,
    query_execution_to_legacy_dict,
)
from benchbox.core.results.query_normalizer import normalize_query_id
from benchbox.core.results.query_plan_models import QueryPlanDAG
from benchbox.core.results.query_workload_policy import normalize_query_revisions
from benchbox.core.results.schema_policy import (
    LOADER_SCHEMA_POLICY,
    ROW_COUNT_VALIDATION_SCHEMA_VERSION,
    TPCDI_METRIC_KEYS,
    is_loader_supported_result_schema,
    result_schema_version_value,
    supports_qualification_receipt,
    supports_round_trip_timing_fields,
    supports_row_count_validation,
    supports_stream_checks,
    supports_tpcdi_block,
    supports_vector_search_metrics,
    tpcdi_version_problem,
    two_run_field_problem,
    unique_result_fields,
    validate_vector_generation_fields,
)
from benchbox.core.results.status import normalize_validation_status
from benchbox.core.results.timing_fields import bundle_timing_field_paths, net_estimate_problems, run_timing_problems
from benchbox.core.results.tpcdi_audit import mark_legacy_tpcdi_result
from benchbox.core.results.vector_search_evidence import vector_search_evidence_problem
from benchbox.validation.bundle import NON_RESULT_SUFFIXES

logger = logging.getLogger(__name__)


class ResultLoadError(Exception):
    pass


class UnsupportedSchemaError(ResultLoadError):
    pass


def find_latest_result(
    directory: Path | str,
    benchmark: str | None = None,
    platform: str | None = None,
) -> Path | None:
    directory_path = Path(directory) if isinstance(directory, str) else directory

    if not directory_path.exists() or not directory_path.is_dir():
        return None

    result_files = [f for f in directory_path.glob("*.json") if not f.name.endswith(NON_RESULT_SUFFIXES)]

    if not result_files:
        return None

    candidates: list[tuple[Path, datetime]] = []
    for filepath in result_files:
        try:
            with open(filepath, encoding="utf-8") as f:
                data = json.load(f, object_pairs_hook=unique_result_fields)

            if not is_loader_supported_result_schema(data):
                continue

            file_benchmark = data.get("benchmark", {}).get("id", "")
            file_platform = data.get("platform", {}).get("name", "")
            file_timestamp = data.get("run", {}).get("timestamp", "")

            if benchmark and benchmark.lower() not in file_benchmark.lower():
                continue
            if platform and platform.lower() not in file_platform.lower():
                continue

            try:
                timestamp_dt = datetime.fromisoformat(file_timestamp)
            except (ValueError, TypeError):
                timestamp_dt = datetime.fromtimestamp(filepath.stat().st_mtime)

            candidates.append((filepath, timestamp_dt))

        except (ValueError, OSError):
            continue

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[1], reverse=True)
    return candidates[0][0]


def load_result_file(filepath: Path | str, *, include_plans: bool = True) -> tuple[BenchmarkResults, dict[str, Any]]:
    filepath_obj = Path(filepath) if isinstance(filepath, str) else filepath

    if not filepath_obj.exists():
        raise FileNotFoundError(f"Result file not found: {filepath}")

    try:
        with open(filepath_obj, encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=unique_result_fields)
    except ValueError as e:
        raise ResultLoadError(f"Invalid JSON in result file: {e}") from e
    except OSError as e:
        raise ResultLoadError(f"Failed to read result file: {e}") from e

    try:
        version_decision = LOADER_SCHEMA_POLICY.evaluate(result_schema_version_value(data))
    except ValueError as exc:
        raise ResultLoadError(str(exc)) from exc
    if not version_decision.accepted:
        raise UnsupportedSchemaError(version_decision.error_message())

    plans_data, plans_load_error = load_plans_companion(filepath_obj, data) if include_plans else (None, None)
    tuning_data, _tuning_load_error = _load_companion_file(filepath_obj, ".tuning.json")
    applied_data, _applied_load_error = _load_companion_file(filepath_obj, ".applied.json")

    try:
        result = reconstruct_benchmark_results(data, plans_data, tuning_data, applied_data)
    except Exception as e:
        raise ResultLoadError(f"Failed to reconstruct BenchmarkResults: {e}") from e

    result.plans_load_error = plans_load_error

    return result, data


def companion_path_for(main_file: Path, suffix: str) -> Path:
    name = main_file.name
    companion_name = name[: -len(".json")] + suffix if name.endswith(".json") else name + suffix
    return main_file.with_name(companion_name)


def load_plans_companion(main_file: Path, data: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    plans, error = _load_companion_file(main_file, ".plans.json")
    if plans is None:
        return None, error
    run = data.get("run")
    run_id = run.get("id") if isinstance(run, dict) else None
    plans_run_id = plans.get("run_id") if isinstance(plans, dict) else None
    if not isinstance(plans, dict):
        problem = "plans companion is not a JSON object"
    elif run_id and plans_run_id and str(plans_run_id) != str(run_id):
        problem = f"plans belong to run {plans_run_id}, not result run {run_id}"
    else:
        return plans, None
    error = f"{companion_path_for(main_file, '.plans.json').name}: {problem}"
    logger.warning("Plans companion refused: %s", error)
    return None, error


def _load_companion_file(main_file: Path, suffix: str) -> tuple[dict[str, Any] | None, str | None]:
    companion_path = companion_path_for(main_file, suffix)

    if not companion_path.exists():
        return None, None

    try:
        with open(companion_path, encoding="utf-8") as f:
            return json.load(f), None
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Companion file %s exists but could not be loaded: %s", companion_path, e)
        return None, f"{companion_path.name}: {e}"


def _validate_vector_search_block(data: dict[str, Any], version: str) -> None:
    benchmark = _mapping_or_empty(data.get("benchmark"))
    if "vector_search" not in benchmark:
        return
    if not supports_vector_search_metrics(version):
        raise ValueError("benchmark.vector_search requires schema version 2.13 or later")
    problem = vector_search_evidence_problem(benchmark, data.get("platform"), version)
    if problem:
        raise ValueError(problem)


def _validate_versioned_query_extensions(data: dict[str, Any]) -> None:
    version = str(result_schema_version_value(data) or "")
    two_run_problem = two_run_field_problem(data, version)
    if two_run_problem:
        raise ValueError(two_run_problem)
    if not supports_round_trip_timing_fields(version):
        timing_paths = bundle_timing_field_paths(data)
        if timing_paths:
            raise ValueError(f"{timing_paths[0]} requires schema version 2.4 or later, got {version!r}")
    run_section = data.get("run")
    run_problems = run_timing_problems(run_section) if isinstance(run_section, dict) else []
    run_problems.extend(net_estimate_problems(data))
    if run_problems:
        raise ValueError(f"run.{run_problems[0]}")
    _validate_vector_search_block(data, version)
    if "tpcdi" in _mapping_or_empty(data.get("benchmark")) and not supports_tpcdi_block(version):
        raise ValueError("benchmark.tpcdi requires schema version 2.10 or later")
    source_problem = tpcdi_version_problem(data.get("benchmark"), version)
    if source_problem:
        raise ValueError(source_problem)
    if isinstance(data.get("validation"), dict) and "qualification" in data["validation"]:
        if not supports_qualification_receipt(version):
            raise ValueError(f"validation.qualification requires schema version 2.8 or later, got {version!r}")
    if not supports_stream_checks(version):
        if "validation" in data:
            raise ValueError(f"validation requires schema version 2.7 or later, got {version!r}")
        for index, query in enumerate(data.get("queries", [])):
            evidence = query.get("row_count_validation") if isinstance(query, dict) else None
            if isinstance(evidence, dict) and ROW_COUNT_VALIDATION_STREAM_FIELDS & set(evidence):
                raise ValueError(
                    f"queries[{index}].row_count_validation stream-check fields require schema version 2.7 or "
                    f"later, got {version!r}"
                )
    if supports_row_count_validation(version):
        return

    for index, query in enumerate(data.get("queries", [])):
        if isinstance(query, dict) and "row_count_validation" in query:
            raise ValueError(
                f"queries[{index}].row_count_validation requires schema version "
                f"{ROW_COUNT_VALIDATION_SCHEMA_VERSION} or later, got {version!r}"
            )


def _mapping_or_empty(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tpcdi_fields(benchmark_section: dict[str, Any], summary_section: dict[str, Any]) -> dict[str, Any]:
    tpcdi = benchmark_section.get("tpcdi")
    metrics = _mapping_or_empty(summary_section.get("tpc_metrics"))
    tpcdi_metrics = {key: metrics[key] for key in TPCDI_METRIC_KEYS if key in metrics}
    return {"tpcdi": tpcdi if isinstance(tpcdi, dict) else None, "tpcdi_metrics": tpcdi_metrics or None}


def _benchmark_block_fields(benchmark_section: dict[str, Any], summary_section: dict[str, Any]) -> dict[str, Any]:
    return {
        **_tpcdi_fields(benchmark_section, summary_section),
        "vector_search": benchmark_section.get("vector_search"),
    }


def _execution_receipt(
    data: dict[str, Any], execution: dict[str, Any], config: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, Any, Facts | None]:
    metadata = _extract_execution_metadata(execution)
    semi_structured = _mapping_or_empty(data.get("benchmark")).get("semi_structured")
    if isinstance(semi_structured, dict):
        evidence = {key: value for key, value in semi_structured.items() if key != "fixed_mix_seconds"}
        metadata = {**(metadata or {}), "semi_structured": evidence}
    context = None
    status = data.get("summary", {}).get("validation", "NOT_RUN")
    facts = None
    if carries_tpcdi_evidence(data.get("benchmark")):
        mode = tpcdi_execution_mode(data)
        if mode is not None:
            context = {"mode": mode}
            metadata = {**(metadata or {}), "mode": mode}
        facts = facts_from_result(data)
        if normalize_validation_status(status) == "passed" and (facts.validation_failed or facts.tpcdi_problems):
            status = "NOT_VALIDATED"
    is_obt = data.get("benchmark", {}).get("id") == "tpcds_obt"
    run = data.get("run", {})
    if "iterations" in run and (is_obt or (metadata or {}).get("sampling")):
        metadata = {**(metadata or {}), "requested_iterations": run["iterations"]}
    if is_obt:
        context = {key: config[key] for key in ("seed", "phases", "streams") if key in config}
        requested = list(context.get("phases") or [])
        if isinstance(execution.get("phases"), list):
            requested.extend(execution["phases"])
        mode = str(data["benchmark"].get("mode", "")).strip().lower()
        if mode == "combined":
            requested.extend(("power", "throughput"))
        elif mode in ("standard", "power", "throughput", "maintenance"):
            requested.append("power" if mode == "standard" else mode)
        if requested:
            context["phases"] = list(dict.fromkeys(requested))
    for key, kind in (
        ("seed", int),
        ("execution_engine", str),
        ("query_generator", dict),
        ("table_mode", str),
        ("external_format", str),
        ("queried_file_layout", dict),
        ("table_format", str),
        ("table_format_compression", str),
        ("table_format_partition_cols", list),
    ):
        value = config.get(key)
        if isinstance(value, kind) and (value or kind is int):
            metadata = metadata or {}
            metadata["run_config"] = {**metadata.get("run_config", {}), key: value}
    money_type = read_money_type(data)
    if money_type is None:
        metadata = {**(metadata or {}), "loaded_money_state": money_state(data)}
    if money_type:
        metadata = metadata or {}
        metadata["run_config"] = {**metadata.get("run_config", {}), MONEY_TYPE_KEY: money_type}
    return metadata, context, status, facts


def reconstruct_benchmark_results(
    data: dict[str, Any],
    plans_data: dict[str, Any] | None = None,
    tuning_data: dict[str, Any] | None = None,
    applied_data: dict[str, Any] | None = None,
) -> BenchmarkResults:
    _validate_versioned_query_extensions(data)
    run_section = data.get("run", {})
    benchmark_section = data.get("benchmark", {})
    platform_section = data.get("platform", {})
    summary_section = data.get("summary", {})
    execution_section = data.get("execution", {})
    provenance_section = data.get("provenance", {})
    timestamp = _parse_timestamp(run_section.get("timestamp", ""))
    query_results = _reconstruct_query_results(data.get("queries", []), data.get("errors", []), plans_data)

    timing = _extract_timing_metrics(summary_section)
    tpc = _extract_tpc_metrics(summary_section)
    platform_info = _extract_platform_info(platform_section)
    config_section = data.get("config", {})
    if result_schema_version_value(data) in ("2.0", "2.1", "2.2") and not platform_info.get("variant"):
        platform_info["variant"] = resolve_variant_platform_id(
            (platform_section.get("name"),), config_section.get("mode") or platform_info.get("execution_mode")
        )
    execution_metadata, execution_context, validation_status, tpcdi_source_facts = _execution_receipt(
        data, execution_section, config_section
    )
    if recorded_phases := _recorded_phase_status(data.get("phases", {})):
        execution_metadata = {**(execution_metadata or {}), "phase_status": recorded_phases}
    tuning = _extract_tuning_info(platform_section, tuning_data)
    environment_section = data.get("environment", {})
    system_profile = _extract_system_profile(environment_section)
    execution_environment = _extract_execution_environment(environment_section)
    cost_summary = _extract_cost_summary(data.get("cost", {}), data.get("normalized_cost"), summary_section.get("cost"))

    queries_counts = summary_section.get("queries", {})
    benchmark_id, scale_factor = _recorded_benchmark(benchmark_section)
    table_statistics = _table_statistics(data.get("tables", {}), benchmark_id)

    execution_phases = _reconstruct_execution_phases(data.get("phases", {}), summary_section)
    native_comparison = _reconstruct_native_comparison(data.get("comparisons", {}))

    result = BenchmarkResults(
        benchmark_name=benchmark_section.get("name", "Unknown"),
        platform=platform_section.get("name", "Unknown"),
        scale_factor=scale_factor,
        execution_id=run_section.get("id", ""),
        timestamp=timestamp,
        duration_seconds=run_section.get("total_duration_ms", 0) / 1000.0,
        total_queries=queries_counts.get("total", 0),
        successful_queries=queries_counts.get("passed", 0),
        failed_queries=queries_counts.get("failed", 0),
        query_results=query_results,
        total_execution_time=timing["total_execution_time"],
        average_query_time=timing["average_query_time"],
        data_loading_time=timing["data_loading_time"],
        total_rows_loaded=timing["total_rows_loaded"],
        table_statistics=table_statistics,
        power_at_size=tpc["power_at_size"],
        throughput_at_size=tpc["throughput_at_size"],
        qph_at_size=tpc["qph_at_size"],
        refresh_included=tpc["refresh_included"],
        qphh_unavailable=tpc["qphh_unavailable"],
        reported_run=tpc["reported_run"],
        qphds_unavailable=tpc["qphds_unavailable"],
        qphds_terms=tpc["qphds_terms"],
        geometric_mean_execution_time=tpc["geometric_mean_execution_time"],
        test_execution_type=benchmark_section.get("test_type", benchmark_section.get("mode", "standard")),
        validation_status=validation_status,
        validation_details=_extract_validation_details(execution_section, data.get("validation")),
        _tpcdi_source_schema_version=str(result_schema_version_value(data)) if tpcdi_source_facts is not None else None,
        execution_context=execution_context,
        execution_metadata=execution_metadata,
        execution_environment=execution_environment,
        platform_deployment=platform_section.get("deployment"),
        platform_cloud=platform_section.get("cloud"),
        platform_compute=read_platform_compute(platform_section),
        platform_storage=platform_section.get("storage"),
        platform_raw_config=platform_section.get("raw_config"),
        platform_raw_metadata=platform_section.get("raw_metadata"),
        system_profile=system_profile,
        query_subset=run_section.get("query_subset"),
        timing_method=run_section.get("timing_method"),
        net_estimate_status=run_section.get("net_estimate_status"),
        run_platform_timing=run_section.get("platform_timing"),
        platform_info=platform_info,
        tunings_applied=tuning["tunings_applied"],
        tuning_source_file=tuning["tuning_source_file"],
        tuning_config_hash=tuning["tuning_config_hash"],
        tuning_source=tuning["tuning_source"],
        tuning_validation_status=tuning["tuning_validation_status"],
        tuning_legacy_source=tuning["tuning_legacy_source"],
        applied_tuning_ledger=_extract_applied_ledger(platform_section, applied_data),
        applied_ledger_hash=_extract_applied_ledger_hash(platform_section, applied_data),
        effective_session_config=platform_section.get("effective_session_config"),
        failed_task_attempts=execution_section.get("failed_task_attempts"),
        **_plan_capture_fields(plans_data),
        cost_summary=cost_summary,
        execution_phases=execution_phases,
        native_comparison=native_comparison,
        _benchmark_id_override=benchmark_id,
        compliance_class=benchmark_section.get("compliance_class"),
        dataset_version=benchmark_section.get("dataset_version"),
        **_datagen_fields(benchmark_section, benchmark_id),
        query_revisions=normalize_query_revisions(
            benchmark_section.get("query_revisions"),
            benchmark_id=benchmark_id or benchmark_section.get("name"),
        ),
        flightdata_source_provenance=benchmark_section.get("source_provenance"),
        **_benchmark_block_fields(benchmark_section, summary_section),
        manifest_hash=benchmark_section.get("manifest_hash"),
        data_archive_hash=benchmark_section.get("data_archive_hash"),
        funding=provenance_section.get("funding"),
        result_source=provenance_section.get("source"),
        plan_tier=provenance_section.get("plan_tier"),
        preview_features=provenance_section.get("preview_features"),
        vendor_permission=provenance_section.get("vendor_permission"),
        vendor_notice=provenance_section.get("vendor_notice"),
        self_run=provenance_section.get("self_run"),
        execution_engine=read_execution_engine(data),
    )
    if tpcdi_source_facts is not None:
        result._tpcdi_source_facts = tpcdi_source_facts
    else:
        result._corpus_rule_data = data
    mark_legacy_tpcdi_result(result)
    return result


def _coerce_datagen_version(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _coerce_datagen_hash(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _table_statistics(tables: Any, benchmark_id: str | None) -> dict[str, Any]:
    if tables is None:
        return {}
    if not isinstance(tables, dict | list):
        raise ValueError("Unsupported tables encoding")
    if isinstance(tables, list) and not all(isinstance(item, dict) and "name" in item for item in tables):
        raise ValueError("Unsupported tables encoding")
    from benchbox.core.results.integrity_validator import reported_table_rows

    reported_table_rows(tables, vector_search=benchmark_id == "vector_search")
    entries = [(item["name"], item) for item in tables] if isinstance(tables, list) else list(tables.items())
    statistics: dict[str, Any] = {}
    for name, info in entries:
        if isinstance(info, dict):
            statistics[name] = {
                **({"rows": info["rows"]} if "rows" in info else {}),
                "load_time_ms": info.get("load_ms"),
            }
        else:
            statistics[name] = {"rows": info, "load_time_ms": None}
    return statistics


def _recorded_benchmark(benchmark_section: dict[str, Any]) -> tuple[str | None, float]:
    if not is_vector_search_section(benchmark_section):
        return benchmark_section.get("id"), benchmark_section.get("scale_factor", 1.0)
    scale = benchmark_section.get("scale_factor")
    if type(scale) not in (int, float) or not 0 < scale < float("inf"):
        raise ValueError("Invalid or missing vector_search scale_factor")
    return "vector_search", scale


def _datagen_fields(benchmark_section: dict[str, Any], benchmark_id: str | None) -> dict[str, Any]:
    dimensions = layout = None
    if benchmark_id == "vector_search":
        from benchbox.core.vector_search.generator import validate_vector_dimensions, vector_width_limit

        validate_vector_generation_fields(benchmark_section)
        backend = benchmark_section.get("data_generator_backend")
        if "dimensions" in benchmark_section:
            dimensions = benchmark_section["dimensions"]
            validate_vector_dimensions(dimensions, backend)
        else:
            vector_width_limit(backend)
        layout = benchmark_section.get("vector_layout")
    return {
        "vector_dimensions": dimensions,
        "vector_layout": layout,
        "data_generation_version": _coerce_datagen_version(benchmark_section.get("data_generation_version")),
        "data_generation_hash": _coerce_datagen_hash(benchmark_section.get("data_generation_hash")),
        "data_generation_source_hash": _coerce_datagen_hash(benchmark_section.get("data_generation_source_hash")),
        "data_generation_seed": _coerce_datagen_version(benchmark_section.get("data_generation_seed")),
        "data_generator_backend": _coerce_datagen_hash(benchmark_section.get("data_generator_backend")),
        "data_generator_backend_version": _coerce_datagen_hash(benchmark_section.get("data_generator_backend_version")),
        "data_generator_output_contract": benchmark_section.get("data_generator_output_contract"),
        "power_stream_policy": _coerce_datagen_hash(benchmark_section.get("power_stream_policy")),
    }


def _extract_execution_metadata(execution_section: dict[str, Any]) -> dict[str, Any] | None:
    metadata: dict[str, Any] = {}
    if isinstance(execution_section.get("benchbox_build"), str):
        metadata["benchbox_build"] = execution_section["benchbox_build"]
    translation = execution_section.get("translation")
    if isinstance(translation, dict):
        metadata["translation"] = translation
    comparability = execution_section.get("variant_comparability")
    if isinstance(comparability, dict):
        metadata["variant_comparability"] = comparability
    for field, kind in (("paired_diagnostics", dict), ("sampling", list), ("dataframe_skip_summary", dict)):
        value = execution_section.get(field)
        if isinstance(value, kind) and value:
            metadata[field] = value
    return metadata or None


def _extract_validation_details(execution_section: dict[str, Any], validation: Any) -> dict[str, Any] | None:
    details: dict[str, Any] = {}
    timeout = execution_section.get("timeout")
    if isinstance(timeout, dict):
        details["timeout"] = dict(timeout)
    stream_checks = validation.get("stream_checks") if isinstance(validation, dict) else None
    if isinstance(stream_checks, dict):
        details["stream_checks"] = dict(stream_checks)
    qualification = validation.get("qualification") if isinstance(validation, dict) else None
    if isinstance(qualification, dict):
        details["qualification"] = dict(qualification)
    return details or None


def _parse_timestamp(timestamp_str: str) -> datetime:
    try:
        return datetime.fromisoformat(timestamp_str)
    except (ValueError, TypeError):
        return datetime.now()


def _extract_timing_metrics(summary_section: dict[str, Any]) -> dict[str, Any]:
    timing = summary_section.get("timing", {})
    data_section = summary_section.get("data", {})
    return {
        "total_execution_time": timing.get("total_ms", 0.0) / 1000.0,
        "average_query_time": timing.get("avg_ms", 0.0) / 1000.0,
        "data_loading_time": data_section.get("load_time_ms", 0.0) / 1000.0,
        "total_rows_loaded": data_section.get("rows_loaded"),
    }


def _extract_tpc_metrics(summary_section: dict[str, Any]) -> dict[str, Any]:
    tpc = summary_section.get("tpc_metrics", {})
    timing = summary_section.get("timing", {})
    geometric_mean_ms = timing.get("geometric_mean_ms")
    return {
        "power_at_size": tpc.get("power_at_size"),
        "throughput_at_size": tpc.get("throughput_at_size"),
        "qph_at_size": tpc.get("qphh_at_size") or tpc.get("qphds_at_size"),
        "refresh_included": tpc.get("refresh_included"),
        "qphh_unavailable": tpc.get("qphh_unavailable"),
        "reported_run": tpc.get("reported_run"),
        "qphds_unavailable": tpc.get("qphds_unavailable"),
        "qphds_terms": tpc.get("qphds_terms"),
        "geometric_mean_execution_time": geometric_mean_ms / 1000.0 if geometric_mean_ms else None,
    }


def _extract_platform_info(platform_section: dict[str, Any]) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": platform_section.get("name"),
        "version": platform_section.get("version"),
        "variant": platform_section.get("variant"),
    }
    if platform_section.get("config"):
        info.update(platform_section["config"])
    for key in ("execution_engine", "gateway"):
        if isinstance(platform_section.get(key), dict):
            info[key] = platform_section[key]
    return info


def _extract_tuning_info(platform_section: dict[str, Any], tuning_data: dict[str, Any] | None) -> dict[str, Any]:
    from benchbox.core.tuning.applied_ledger import NOT_VALIDATED

    tunings_applied = None
    tuning_source_file = None
    tuning_config_hash = None
    tuning_source = None
    tuning_validation_status = None
    tuning_legacy_source = None

    tuning_summary = platform_section.get("tuning", {})
    if tuning_summary:
        tuning_config_hash = tuning_summary.get("requested_config_hash") or tuning_summary.get("hash")
        tuning_source = tuning_summary.get("tuning_source")
        tuning_validation_status = tuning_summary.get("validation_status")
        legacy_source = tuning_summary.get("source")
        if legacy_source in ("yaml", "auto"):
            tuning_legacy_source = legacy_source
        tuning_source_file = tuning_summary.get("source_file") or (
            "yaml" if tuning_summary.get("source") == "yaml" else None
        )
        inline_requested = tuning_summary.get("requested")
        if isinstance(inline_requested, dict) and inline_requested:
            tunings_applied = _flatten_requested_tuning(inline_requested)

    if tuning_data:
        requested = tuning_data.get("requested")
        if requested:
            tunings_applied = _flatten_requested_tuning(requested)
        elif tuning_data.get("clauses"):
            tunings_applied = tuning_data["clauses"]
        tuning_source_file = tuning_data.get("source_file") or tuning_source_file
        tuning_config_hash = tuning_data.get("requested_config_hash") or tuning_data.get("hash") or tuning_config_hash
        tuning_source = tuning_data.get("tuning_source") or tuning_source
        tuning_validation_status = tuning_data.get("validation_status") or tuning_validation_status

    if tuning_validation_status == NOT_VALIDATED:
        tuning_validation_status = None

    return {
        "tunings_applied": tunings_applied,
        "tuning_source_file": tuning_source_file,
        "tuning_config_hash": tuning_config_hash,
        "tuning_source": tuning_source,
        "tuning_validation_status": tuning_validation_status,
        "tuning_legacy_source": tuning_legacy_source,
    }


def _extract_applied_ledger(
    platform_section: dict[str, Any],
    applied_data: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if applied_data:
        return applied_data

    tuning_summary = platform_section.get("tuning")
    if not isinstance(tuning_summary, dict):
        return None
    applied = tuning_summary.get("applied")
    if not isinstance(applied, dict) or not applied:
        return None

    ledger = dict(applied)
    ledger_hash = tuning_summary.get("applied_ledger_hash")
    if ledger_hash and "applied_ledger_hash" not in ledger:
        ledger["applied_ledger_hash"] = ledger_hash
    return ledger


def _extract_applied_ledger_hash(
    platform_section: dict[str, Any],
    applied_data: dict[str, Any] | None,
) -> str | None:
    if applied_data and applied_data.get("applied_ledger_hash"):
        return applied_data["applied_ledger_hash"]
    tuning_summary = platform_section.get("tuning")
    if isinstance(tuning_summary, dict):
        return tuning_summary.get("applied_ledger_hash")
    return None


def _flatten_requested_tuning(requested: dict[str, Any]) -> dict[str, Any]:
    flattened = dict(requested.get("constraints") or {})
    for key in ("platform_optimizations", "table_tunings"):
        if key in requested:
            flattened[key] = requested[key]
    return flattened


def _extract_system_profile(environment_section: dict[str, Any]) -> dict[str, Any]:
    profile: dict[str, Any] = {}
    if not environment_section:
        return profile

    source = dict(environment_section)
    client_host = environment_section.get("client_host")
    if isinstance(client_host, dict):
        source.update({key: value for key, value in client_host.items() if value is not None})

    _env_field_map = {
        "arch": "architecture",
        "cpu_count": "cpu_count",
        "memory_gb": "memory_gb",
        "python": "python_version",
        "machine_id": "machine_id",
    }

    if source.get("os"):
        os_parts = source["os"].split(" ", 1)
        profile["os_type"] = os_parts[0]
        profile["os_release"] = os_parts[1] if len(os_parts) > 1 else ""

    for env_key, profile_key in _env_field_map.items():
        if source.get(env_key):
            profile[profile_key] = source[env_key]

    for key in ("execution_class", "container_runtime", "container_host_os", "execution_class_source"):
        if source.get(key):
            profile[key] = source[key]

    return profile


def _extract_execution_environment(environment_section: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(environment_section, dict):
        return None

    normalized = {
        key: environment_section[key]
        for key in ("client_host", "platform_runtime", "container", "client_link")
        if isinstance(environment_section.get(key), dict)
    }
    return normalized or None


def _extract_cost_summary(
    cost_section: dict[str, Any],
    normalized_cost_section: dict[str, Any] | None = None,
    scan_bytes_section: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not cost_section and not isinstance(scan_bytes_section, dict):
        return None
    summary: dict[str, Any] = {}
    if cost_section:
        summary.update(
            {
                "total_cost": cost_section.get("total_usd"),
                "cost_model": cost_section.get("model", "estimated"),
            }
        )
    if isinstance(normalized_cost_section, dict):
        summary["normalized_cost"] = normalized_cost_section
    if isinstance(scan_bytes_section, dict):
        summary["scan_bytes"] = dict(scan_bytes_section)
    return summary


def _plan_capture_fields(plans_data: dict[str, Any] | None) -> dict[str, Any]:
    plans_data = plans_data or {}
    return {
        "query_plans_captured": plans_data.get("plans_captured", 0),
        "plan_capture_failures": plans_data.get("capture_failures", 0),
        "plan_capture_errors": [dict(error) for error in plans_data.get("errors") or [] if isinstance(error, dict)],
    }


def _reconstruct_query_results(
    queries_list: list[dict[str, Any]],
    errors_list: list[dict[str, Any]],
    plans_data: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    plan_entries = _index_plan_entries(plans_data)
    results: list[dict[str, Any]] = []

    query_errors_by_id: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    for error in errors_list:
        if error.get("phase") != "query":
            continue
        qid = error.get("query_id")
        if qid is None:
            continue
        query_errors_by_id[normalize_query_id(qid)].append(error)

    consumed_error_ids: set[int] = set()

    for q in queries_list:
        execution = query_execution_from_compact_v2(q)
        query_id = execution.query_id
        status = execution.status
        result = query_execution_to_legacy_dict(execution)
        result.setdefault("execution_time_ms", None)
        result.setdefault("rows_returned", None)

        if status not in ("SUCCESS", "SKIPPED") and query_id is not None:
            error_queue = query_errors_by_id.get(normalize_query_id(query_id))
            if error_queue:
                error = error_queue.popleft()
                consumed_error_ids.add(id(error))
                result["error_type"] = error.get("type")
                result["error_message"] = error.get("message")

        _attach_plan(result, plan_entry_for_execution(plan_entries, q))
        results.append(result)

    for error in errors_list:
        if error.get("phase") != "query":
            continue
        if id(error) in consumed_error_ids:
            continue
        results.append(
            {
                "query_id": error.get("query_id"),
                "status": "FAILED",
                "error_type": error.get("type"),
                "error_message": error.get("message"),
            }
        )

    return results


def plan_entry_for_execution(plan_entries: dict[str, Any], row: dict[str, Any]) -> dict[str, Any] | None:
    entry = _lookup_plan_entry(plan_entries, row.get("id"), row.get("stream", 0), row.get("test_type"), row.get("run"))
    if entry and _plan_binds(entry, row.get("iter"), row.get("run_type"), row.get("stream", 0)):
        return entry
    return None


def _plan_binds(entry: dict[str, Any], iteration: Any, run_type: Any, stream: Any = None) -> bool:
    recorded_iteration = entry.get("iteration")
    if recorded_iteration is not None:
        if iteration is not None and recorded_iteration != iteration:
            return False
        if stream is not None and entry.get("stream") is not None and str(entry["stream"]) != str(stream):
            return False
    recorded_run_type = entry.get("run_type")
    return not (recorded_run_type and run_type and recorded_run_type != run_type)


def _attach_plan(
    result: dict[str, Any],
    plan_entry: dict[str, Any] | None,
    *,
    iteration: Any = None,
    run_type: Any = None,
) -> None:
    if not plan_entry or not _plan_binds(plan_entry, iteration, run_type):
        return

    if plan_entry.get("capture_time_ms") is not None:
        result["plan_capture_time_ms"] = plan_entry["capture_time_ms"]

    plan_dict = plan_entry.get("plan")
    if isinstance(plan_dict, dict) and "logical_root" in plan_dict:
        result["query_plan"] = QueryPlanDAG.from_dict(plan_dict)
    elif plan_dict is not None:
        parsed = _parse_saved_polars_plan(plan_dict, str(result.get("query_id", "")))
        if parsed is not None:
            result["query_plan"] = parsed
            result["plan_fingerprint"] = parsed.plan_fingerprint
            result["plan_fingerprint_normalized"] = parsed.normalized_fingerprint
            return
        result["query_plan_raw"] = plan_dict
    if plan_entry.get("fingerprint"):
        result["plan_fingerprint"] = plan_entry["fingerprint"]
    if plan_entry.get("fingerprint_normalized"):
        result["plan_fingerprint_normalized"] = plan_entry["fingerprint_normalized"]


def _parse_saved_polars_plan(plan: Any, query_id: str) -> QueryPlanDAG | None:
    if not isinstance(plan, dict) or str(plan.get("platform", "")).lower().removesuffix("-df") != "polars":
        return None
    text = plan.get("plan_text")
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        parsed = PolarsQueryPlanParser().parse_explain_output(query_id, text)
    except PlanParseError as exc:
        logger.debug("Saved Polars plan for %s stays text: %s", query_id, exc)
        return None
    if parsed is not None:
        parsed.raw_explain_output = text
    return parsed


def _index_plan_entries(plans_data: dict[str, Any] | None) -> dict[str, Any]:
    raw_entries: dict[str, Any] = (plans_data or {}).get("queries") or {}
    indexed: dict[str, Any] = {}
    for key, entry in raw_entries.items():
        if "#" in key:
            base_id, _, stream_id = key.rpartition("#")
            bucket = indexed.setdefault(normalize_query_id(base_id), {})
            bucket[stream_id] = entry
        else:
            indexed[normalize_query_id(key)] = entry
    return indexed


def _lookup_plan_entry(
    plan_entries: dict[str, Any], query_id: Any, stream_id: Any, test_type: Any = None, run: Any = None
) -> dict[str, Any] | None:
    if query_id is None:
        return None
    entry = plan_entries.get(normalize_query_id(query_id))
    if entry is None or "plan" in entry:
        return entry
    qualified = entry.get(plan_variant_segment(stream_id, test_type, run))
    if qualified is not None:
        return qualified
    return entry.get(str(stream_id))


def iter_query_results(results: Any) -> list[dict[str, Any]]:
    return list(getattr(results, "query_results", None) or [])


def find_plan_execution(results: Any, query_id: str) -> dict[str, Any] | None:
    target = normalize_query_id(query_id)
    matches = [qr for qr in iter_query_results(results) if normalize_query_id(qr.get("query_id", "")) == target]
    return next(
        (qr for qr in matches if qr.get("query_plan") is not None or qr.get("query_plan_raw") is not None),
        matches[0] if matches else None,
    )


_RECONSTRUCTED_PHASES = frozenset(
    {
        "power_test",
        "power_test_2",
        "throughput_test",
        "throughput_test_2",
        "maintenance_test",
        "maintenance_test_2",
        "migration",
    }
)


def _recorded_phase_status(phases_section: dict[str, Any]) -> dict[str, dict[str, Any]]:
    recorded: dict[str, dict[str, Any]] = {}
    for name, entry in (phases_section or {}).items():
        if name in _RECONSTRUCTED_PHASES or not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if not status or status == "NOT_RUN":
            continue
        recorded[name] = dict(entry)
    return recorded


def _reconstruct_throughput_phase(data: dict[str, Any]) -> ThroughputTestPhase:
    streams = [
        ThroughputStream(
            stream_id=stream.get("stream_id", 0),
            start_time="",
            end_time="",
            duration_ms=0,
            query_executions=[],
            success=stream.get("success", False),
            error_message=stream.get("error"),
        )
        for stream in data.get("stream_results", [])
    ]
    outstanding_work = data.get("outstanding_work")
    stream_numbering = data.get("stream_numbering")
    refresh_stream = data.get("refresh_stream")
    return ThroughputTestPhase(
        start_time="",
        end_time="",
        duration_ms=data.get("duration_ms", 0),
        num_streams=data.get("num_streams", len(streams)),
        streams=streams,
        total_queries_executed=0,
        throughput_at_size=None,
        success=str(data.get("status")).upper() == "COMPLETED",
        errors=list(data.get("errors", [])),
        outstanding_work=(
            {
                "stream_ids": list(outstanding_work.get("stream_ids", [])),
                "cleanup_state": outstanding_work.get("cleanup_state", "complete"),
            }
            if isinstance(outstanding_work, dict)
            else None
        ),
        stream_numbering=dict(stream_numbering) if isinstance(stream_numbering, dict) else None,
        refresh_stream=dict(refresh_stream) if isinstance(refresh_stream, dict) else None,
    )


def _reconstruct_maintenance_phase(data: dict[str, Any]) -> MaintenanceTestPhase:
    return MaintenanceTestPhase(
        start_time="",
        end_time="",
        duration_ms=data.get("duration_ms", 0),
        maintenance_operations=[
            MaintenanceOperation(
                operation=operation.get("operation", ""),
                operation_type=operation.get("operation_type", ""),
                table=operation.get("table", ""),
                execution_time_ms=operation.get("duration_ms", 0),
                rows_affected=operation.get("rows_affected", 0),
                status=operation.get("status", "UNKNOWN"),
                error_message=operation.get("error"),
                refresh_set=operation.get("refresh_set"),
                staged_rows=operation.get("staged_rows"),
                rows_by_table=operation.get("rows_by_table"),
                transactional=operation.get("transactional", True),
            )
            for operation in data.get("operations", [])
        ],
        query_executions=[],
        seed=data.get("seed"),
        maintenance_method=data.get("maintenance_method"),
        success=str(data.get("status")).upper() == "COMPLETED",
    )


def _reconstruct_power_phase(
    power_data: dict[str, Any], summary_section: dict[str, Any], *, reported: bool
) -> PowerTestPhase:
    tpc_metrics = summary_section.get("tpc_metrics", {})
    timing = summary_section.get("timing", {})
    power_at_size = power_data.get("power_at_size", tpc_metrics.get("power_at_size") if reported else None)
    geometric_mean_ms = timing.get("geometric_mean_ms", 0.0)
    return PowerTestPhase(
        start_time="",
        end_time="",
        duration_ms=power_data.get("duration_ms", 0),
        query_executions=[],
        geometric_mean_time=power_data.get("geometric_mean_time", (geometric_mean_ms or 0.0) / 1000.0),
        power_at_size=power_at_size or 0.0,
        refresh_first_set=power_data.get("refresh_first_set"),
        refresh_functions=power_data.get("refresh_functions"),
        validation=power_data.get("validation"),
        query_count=power_data.get("query_count"),
        success=str(power_data.get("status")).upper() == "COMPLETED",
    )


def _reconstruct_execution_phases(
    phases_section: dict[str, Any], summary_section: dict[str, Any] | None = None
) -> ExecutionPhases | None:
    if not phases_section:
        return None

    summary_section = summary_section or {}
    power = None
    power_data = phases_section.get("power_test")
    if power_data and power_data.get("status") != "NOT_RUN":
        power = _reconstruct_power_phase(power_data, summary_section, reported=True)

    power_2 = None
    power_2_data = phases_section.get("power_test_2")
    if power_2_data and power_2_data.get("status") != "NOT_RUN":
        power_2 = _reconstruct_power_phase(power_2_data, summary_section, reported=False)

    migration = None
    mig = phases_section.get("migration")
    if mig and mig.get("status") != "NOT_RUN":
        migration = MigrationPhase(
            duration_ms=mig.get("duration_ms", 0),
            status=mig.get("status", "UNKNOWN"),
            tables_migrated=mig.get("tables_migrated", 0),
            tables_failed=mig.get("tables_failed", 0),
            storage_before_bytes=mig.get("storage_before_bytes", 0),
            storage_after_bytes=mig.get("storage_after_bytes", 0),
            storage_delta_bytes=mig.get("storage_delta_bytes", 0),
            per_table_stats={},
        )

    throughput = None
    throughput_data = phases_section.get("throughput_test")
    if throughput_data and throughput_data.get("status") != "NOT_RUN":
        throughput = _reconstruct_throughput_phase(throughput_data)

    throughput_2 = None
    throughput_2_data = phases_section.get("throughput_test_2")
    if throughput_2_data and throughput_2_data.get("status") != "NOT_RUN":
        throughput_2 = _reconstruct_throughput_phase(throughput_2_data)

    maintenance = None
    maintenance_data = phases_section.get("maintenance_test")
    if maintenance_data and maintenance_data.get("status") != "NOT_RUN":
        maintenance = _reconstruct_maintenance_phase(maintenance_data)

    maintenance_2 = None
    maintenance_2_data = phases_section.get("maintenance_test_2")
    if maintenance_2_data and maintenance_2_data.get("status") != "NOT_RUN":
        maintenance_2 = _reconstruct_maintenance_phase(maintenance_2_data)

    if (
        power is None
        and migration is None
        and throughput is None
        and maintenance is None
        and throughput_2 is None
        and power_2 is None
        and maintenance_2 is None
    ):
        return None

    return ExecutionPhases(
        setup=SetupPhase(),
        power_test=power,
        migration=migration,
        throughput_test=throughput,
        maintenance_test=maintenance,
        throughput_test_2=throughput_2,
        power_test_2=power_2,
        maintenance_test_2=maintenance_2,
    )


def _reconstruct_native_comparison(comparisons_section: dict[str, Any]) -> NativeComparison | None:
    if not comparisons_section:
        return None

    nd = comparisons_section.get("native_duckdb")
    if not nd:
        return None

    entries = [
        NativeComparisonEntry(
            query_id=q.get("id", ""),
            pg_duckdb_ms=q.get("pg_duckdb_ms", 0.0),
            duckdb_ms=q.get("duckdb_ms", 0.0),
            delta_ms=q.get("delta_ms", 0.0),
        )
        for q in nd.get("queries", [])
    ]

    return NativeComparison(
        generated_at=nd.get("generated_at", ""),
        scale_factor=nd.get("scale_factor", 0.0),
        total_queries=nd.get("total_queries", 0),
        mean_delta_ms=nd.get("mean_delta_ms", 0.0),
        max_delta_ms=nd.get("max_delta_ms", 0.0),
        entries=entries,
    )


__all__ = [
    "find_latest_result",
    "iter_query_results",
    "load_result_file",
    "reconstruct_benchmark_results",
    "ResultLoadError",
    "UnsupportedSchemaError",
]
