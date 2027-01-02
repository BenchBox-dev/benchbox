from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from benchbox.core.benchmark_loader import (
    get_benchmark_instance,
)
from benchbox.core.benchmark_registry import (
    get_benchmark_id_for_class_name,
    get_benchmark_metadata,
    validate_scale_factor,
)
from benchbox.core.constants import (
    GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
    GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
)
from benchbox.core.contracts import (
    as_connection_lifecycle,
    as_dataframe_benchmark_executor,
    as_external_table_loader,
    as_native_table_loader,
    as_sql_benchmark_executor,
    as_statistics_phase_runner,
)
from benchbox.core.data_organization.dataset_format import dataset_table_format
from benchbox.core.generation_estimate import DATA_GENERATION, QUERY_GENERATION, announce_generation_estimate
from benchbox.core.library_synthetic import holds_synthetic_fallback, settle_source_binding
from benchbox.core.loaded_tables import loaded_row_total, require_loaded_tables
from benchbox.core.results.builder import normalize_benchmark_id
from benchbox.core.results.corpus_rule import row_count_reference_exists
from benchbox.core.results.driver_metadata import apply_driver_metadata
from benchbox.core.results.models import (
    BenchmarkResults,
    ExecutionPhases,
    SetupPhase,
)
from benchbox.core.results.platform_options import build_platform_options_capture
from benchbox.core.results.query_status import (
    NO_REFERENCE_VALIDATION_STATUS,
    NOT_VALIDATED_VALIDATION_STATUS,
    qualification_failed,
    row_evidence_roll_up,
)
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.schemas import (
    BenchmarkConfig,
    DatabaseConfig,
    ExecutionContext,
    RunConfig,
    SystemProfile,
)
from benchbox.core.tpch.schema import TABLES as TPCH_TABLES
from benchbox.core.validation import ValidationResult
from benchbox.core.validation.expected_tables import expected_table_names
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE

try:
    from benchbox.monitoring import PerformanceMonitor, ResourceMonitor, attach_snapshot_to_result

    _MONITORING_AVAILABLE = True
except ImportError:
    _MONITORING_AVAILABLE = False
    PerformanceMonitor = None
    ResourceMonitor = None

    def attach_snapshot_to_result(*_args: Any, **_kwargs: Any) -> None:
        pass


from benchbox.core.default_format import refuse_unscannable_external_text, with_default_table_format
from benchbox.core.part_guard import refuse_part_set_rewrite, verified_part_set_in
from benchbox.platforms import get_platform_adapter
from benchbox.platforms.base.runtime_metadata import (
    apply_normalized_result_metadata,
    attach_execution_engine_receipt,
    collect_normalized_result_metadata,
)
from benchbox.platforms.dataframe.benchmark_mixin import (
    DataFramePhases,
    DataFrameRunOptions,
    refuse_insufficient_generation_memory,
)
from benchbox.utils.cloud_storage import CloudStagingPath, create_path_handler, is_cloud_path
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, NATIVE_SYNTHETIC_BENCHMARKS, resolve_bound_backend
from benchbox.utils.datagen_contract import bundle_contract_record
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, layout_requested, load_manifest, read_source_manifest
from benchbox.utils.dialect_utils import (
    SqlTranslationOutcome,
    sql_translation_context,
    summarize_sql_translation_outcomes,
)
from benchbox.utils.file_format import detect_compression
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER, generation_in_progress
from benchbox.utils.native_datagen import (
    DELIMITED_FORMATS,
    bind_requested_output,
    recorded_parquet_output,
    release_parquet_dataset,
    validate_generation_layout,
)
from benchbox.utils.organized_publication import (
    GenerationLeases,
    deferred_converted_table,
    hold_external_generations,
    hold_generations,
    owned_table_paths,
    record_replaceable_files,
    refuse_unowned_files,
    remove_replaced_tables,
    remove_superseded_tables,
)
from benchbox.utils.path_utils import (
    DATASET_LAYOUT_SUFFIX,
    dataset_format_path,
    dataset_format_refusal,
    dataset_path_format,
)
from benchbox.utils.printing import emit
from benchbox.utils.query_generation import resolve_query_generator_provenance
from benchbox.utils.run_deadline import enter_run_phase
from benchbox.utils.toggles import is_probe_requested
from benchbox.utils.verbosity import VerbosityMixin, VerbositySettings

logger = logging.getLogger(__name__)


_STATUS_PRIORITY = {
    "FAILED": 4,
    "WARNINGS": 3,
    "PASSED": 2,
    "NOT_RUN": 1,
    "UNKNOWN": 0,
}


ManifestPresence = Literal["missing", "foreign", "present"]


def _resolve_manifest_allowed_names(benchmark: Any, config: BenchmarkConfig) -> set[str]:

    allowed = {config.name.lower()}

    if getattr(benchmark, "GENERATES_OWN_OUTPUT", False) is True:
        return allowed

    getter = getattr(benchmark, "get_data_source_benchmark", None)
    if callable(getter):
        try:
            alias = getter()
        except NotImplementedError:
            alias = None
        except Exception as exc:
            logger.warning(
                "data sharing alias resolution failed for %s: %s",
                getattr(benchmark, "__class__", type(benchmark)).__name__,
                exc,
            )
            alias = None

        if alias:
            if isinstance(alias, str):
                allowed.add(alias.lower())
            else:
                logger.warning(
                    "Unexpected alias type %s from %s; ignoring.",
                    type(alias),
                    getattr(benchmark, "__class__", type(benchmark)).__name__,
                )

    return allowed


def _resolve_output_dir_handler(benchmark: Any, output_root: str | None) -> Any | None:
    from pathlib import Path

    existing = getattr(benchmark, "output_dir", None)
    target = output_root if output_root else existing
    if target is None:
        return None

    handler = create_path_handler(target)
    if isinstance(handler, Path) and handler == existing:
        return handler
    benchmark.output_dir = handler
    return handler


def _apply_requested_format(
    benchmark: Any, config: BenchmarkConfig, output_dir_handler: Any, output_root: str | None
) -> Any:
    options = getattr(config, "options", None) or {}
    bind_requested_output(benchmark, config.name, options, config.scale_factor)
    if output_dir_handler is None:
        return None
    table_format = dataset_table_format(benchmark, options)
    stored = dataset_path_format(output_dir_handler) if output_root else None
    if stored and (
        table_format is None
        or (stored.endswith(DATASET_LAYOUT_SUFFIX) and not table_format.endswith(DATASET_LAYOUT_SUFFIX))
    ):
        raise RuntimeError(dataset_format_refusal(output_dir_handler, stored, "--table-format"))
    target = dataset_format_path(output_dir_handler, table_format, inside_other_folders=True)
    if target is not output_dir_handler:
        benchmark.output_dir = target
    return target


def _run_preflight_validation(
    benchmark: Any, benchmark_config: BenchmarkConfig, output_dir_handler: Any
) -> ValidationResult:

    benchmark_name = getattr(benchmark_config, "name", getattr(benchmark, "name", "")).lower()
    scale_factor = getattr(benchmark_config, "scale_factor", getattr(benchmark, "scale_factor", 1.0))

    if hasattr(benchmark, "validate_preflight"):
        return benchmark.validate_preflight(output_dir=output_dir_handler, benchmark_name=benchmark_name)

    from benchbox.core.validation import DataValidationEngine

    engine = DataValidationEngine()
    if output_dir_handler is None:
        raise RuntimeError("Output directory is required for preflight validation but was not provided.")
    return engine.validate_preflight_conditions(benchmark_name, scale_factor, output_dir_handler)


def _run_manifest_validation(benchmark: Any, benchmark_config: BenchmarkConfig) -> ValidationResult:

    if hasattr(benchmark, "validate_manifest"):
        return benchmark.validate_manifest(benchmark_name=benchmark_config.name)

    from benchbox.core.validation import DataValidationEngine, ValidationResult

    output_dir = getattr(benchmark, "output_dir", None)
    if output_dir is None or not hasattr(output_dir, "joinpath"):
        return ValidationResult(
            is_valid=False,
            errors=["Benchmark output directory not configured; cannot validate manifest"],
            warnings=[],
            details={"benchmark": benchmark_config.name},
        )

    manifest_path = output_dir.joinpath("_datagen_manifest.json")
    engine = DataValidationEngine()
    return engine.validate_generated_data(manifest_path)


def _validate_external_data(adapter: Any, benchmark: Any, connection: Any) -> ValidationResult | None:
    validate = getattr(type(adapter), "validate_external_data", None)
    if validate is None or adapter.table_mode != "external":
        return None
    return validate(adapter, benchmark, connection)


def _validate_load_only_tables(
    adapter: Any, benchmark: Any, connection: Any, benchmark_config: BenchmarkConfig
) -> ValidationResult:
    if external_result := _validate_external_data(adapter, benchmark, connection):
        return external_result
    if hasattr(benchmark, "validate_loaded_data"):
        return benchmark.validate_loaded_data(connection, benchmark_name=benchmark_config.name)
    from benchbox.core.validation import DatabaseValidationEngine

    return DatabaseValidationEngine().validate_loaded_data(
        connection,
        benchmark_config.name.lower(),
        benchmark_config.scale_factor,
        datagen_backend=resolve_bound_backend(benchmark, benchmark_config.options).name,
    )


def _run_postload_validation(
    adapter: object | None,
    benchmark_config: BenchmarkConfig,
    platform_config: dict[str, Any] | None,
    benchmark: Any = None,
) -> ValidationResult | None:

    if adapter is None:
        return None

    from benchbox.core.validation import DatabaseValidationEngine, ValidationResult

    if not hasattr(adapter, "create_connection") or not hasattr(adapter, "close_connection"):
        return None
    connection_lifecycle = as_connection_lifecycle(adapter)

    connection = None
    try:
        connection = connection_lifecycle.create_connection(**(platform_config or {}))
        if external_result := _validate_external_data(adapter, benchmark, connection):
            return external_result
        engine = DatabaseValidationEngine()
        return engine.validate_loaded_data(
            connection,
            benchmark_config.name.lower(),
            benchmark_config.scale_factor,
            datagen_backend=resolve_bound_backend(benchmark, benchmark_config.options).name,
        )
    except Exception as exc:
        return ValidationResult(
            is_valid=False,
            errors=[f"Post-load validation failed: {exc}"],
            warnings=[],
            details={"benchmark": benchmark_config.name},
        )
    finally:
        if connection is not None:
            try:
                connection_lifecycle.close_connection(connection)
            except Exception:
                pass


def _open_run_connection(adapter: Any, lifecycle: Any, platform_config: dict[str, Any] | None) -> Any:
    connection = lifecycle.create_connection(**(platform_config or {}))
    if begin := getattr(adapter, "begin_task_attempt_count", None):
        begin(connection)
    return connection


def _with_session_facts(adapter: Any, connection: Any, result: BenchmarkResults) -> BenchmarkResults:
    if count := getattr(adapter, "failed_task_attempts", None):
        result.failed_task_attempts = count(connection)
    return result


def _row_count_reference_exists(result: BenchmarkResults) -> bool:
    name = result.benchmark_name
    return isinstance(name, str) and row_count_reference_exists(
        normalize_benchmark_id(name),
        result.scale_factor,
        dataframe=(result.execution_metadata or {}).get("mode") == "dataframe",
    )


def _mark_unvalidated_queries(result: BenchmarkResults) -> BenchmarkResults:
    if getattr(result, "tpcdi", None):
        return result
    status, reason = row_evidence_roll_up(
        result.query_results,
        reference_exists=_row_count_reference_exists(result),
        validation=result.validation_details,
    )
    if qualification_failed(result.validation_details):
        result.validation_status = status
        return result
    if status not in {NO_REFERENCE_VALIDATION_STATUS, NOT_VALIDATED_VALIDATION_STATUS}:
        return result
    if (result.validation_status or "").upper() not in {"PASSED", "WARNINGS"}:
        return result
    result.validation_status = status
    result.validation_details = result.validation_details or {}
    if status == NO_REFERENCE_VALIDATION_STATUS:
        result.validation_details.setdefault("reason", reason)
    warnings = result.validation_details.setdefault("warnings", [])
    if isinstance(warnings, list):
        warnings.append(f"{reason}; row counts were not checked and are not counted as passed.")
    return result


def _attach_qualification(
    result: BenchmarkResults, receipt: dict[str, Any] | None, load_started_at: datetime
) -> BenchmarkResults:
    if receipt is None:
        return result
    from benchbox.core.runner.qualification import attach_qualification

    return _mark_unvalidated_queries(attach_qualification(result, receipt, load_started_at))


def _run_qualification_phase(
    *,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    system_profile: SystemProfile | None,
    platform_config: dict[str, Any] | None,
    adapter: Any | None,
    is_dataframe_adapter: bool,
    validation_opts: ValidationOptions,
    verbosity_settings: VerbositySettings,
    table_mode: str,
) -> dict[str, Any]:
    from benchbox.core.runner import qualification
    from benchbox.utils.native_datagen import bind_datagen_backend

    benchmark_id = qualification.qualification_benchmark_id(benchmark_config.name)
    qualification_config = qualification.qualification_benchmark_config(benchmark_config)
    if benchmark_config.scale_factor == qualification_config.scale_factor:
        qualification_benchmark, data_directory = benchmark, Path(benchmark.output_dir)
    else:
        data_directory = qualification.qualification_data_directory(benchmark, benchmark_config.name)
        qualification_benchmark = get_benchmark_instance(
            qualification_config, system_profile, output_dir=data_directory
        )
        bind_datagen_backend(qualification_benchmark, *qualification.run_generator(benchmark))
        data_directory = _apply_requested_format(qualification_benchmark, qualification_config, data_directory, None)
        _ensure_data_generated(qualification_benchmark, qualification_config)
    if is_dataframe_adapter:
        return qualification.qualify_dataframe(
            benchmark_id=benchmark_id,
            adapter=adapter,
            benchmark=qualification_benchmark,
            data_directory=data_directory,
        )
    if database_config is None:
        raise ValueError("The qualify phase needs a platform to load the qualification database into")
    scratch_config = qualification.qualification_platform_config(platform_config, benchmark_id)
    scratch_adapter, _ = _configure_lifecycle_adapter(
        None,
        database_config,
        scratch_config,
        qualification_benchmark,
        qualification_config,
        validation_opts,
        verbosity_settings,
        table_mode,
    )
    return qualification.qualify_sql(
        benchmark_id=benchmark_id,
        adapter=scratch_adapter,
        benchmark=qualification_benchmark,
        main_identity=qualification.database_identity(adapter),
        connection_config={"database_path": scratch_config.get("database_path")},
    )


def _finalize_validation_metadata(
    result: BenchmarkResults, records: list[tuple[str, ValidationResult]]
) -> BenchmarkResults:
    return _mark_unvalidated_queries(_aggregate_validation_records(result, records))


def _aggregate_validation_records(
    result: BenchmarkResults, records: list[tuple[str, ValidationResult]]
) -> BenchmarkResults:

    if not records:
        current_status = (result.validation_status or "UNKNOWN").upper()
        has_validation_evidence = bool(result.validation_details)
        if current_status in {"", "UNKNOWN", None} or (current_status == "PASSED" and not has_validation_evidence):
            result.validation_status = "NOT_RUN"
        result.validation_details = result.validation_details or {}
        result.validation_details.setdefault("stages", [])
        result.validation_details.setdefault("error_count", 0)
        result.validation_details.setdefault("warning_count", 0)
        return result

    stages = list((result.validation_details or {}).get("stages", []))
    error_count = int((result.validation_details or {}).get("error_count", 0))
    warning_count = int((result.validation_details or {}).get("warning_count", 0))

    aggregate_status = "PASSED"
    for stage_name, record in records:
        stage_status = "FAILED" if not record.is_valid else ("WARNINGS" if record.warnings else "PASSED")
        if stage_status == "FAILED":
            aggregate_status = "FAILED"
        elif stage_status == "WARNINGS" and aggregate_status != "FAILED":
            aggregate_status = "WARNINGS"

        stages.append(
            {
                "stage": stage_name,
                "status": stage_status,
                "errors": list(record.errors),
                "warnings": list(record.warnings),
                "details": record.details,
            }
        )
        error_count += len(record.errors)
        warning_count += len(record.warnings)

    result.validation_details = result.validation_details or {}
    result.validation_details.update(
        {
            "stages": stages,
            "error_count": error_count,
            "warning_count": warning_count,
        }
    )

    current_status = (result.validation_status or "UNKNOWN").upper()
    if _STATUS_PRIORITY.get(aggregate_status, 0) >= _STATUS_PRIORITY.get(current_status, 0):
        result.validation_status = aggregate_status
    else:
        result.validation_status = current_status

    return result


def _coerce_bool_option(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "strict"}
    return bool(value)


def _resolve_strict_translation_mode(options: Mapping[str, Any]) -> bool:
    for key in ("strict_translation", "translation_strict", "sql_translation_strict"):
        if key in options:
            return _coerce_bool_option(options[key])

    platform_options = options.get("platform_options")
    if isinstance(platform_options, Mapping):
        for key in ("strict_translation", "translation_strict", "sql_translation_strict"):
            if key in platform_options:
                return _coerce_bool_option(platform_options[key])

    benchmark_options = options.get("benchmark_options")
    if isinstance(benchmark_options, Mapping):
        for key in ("strict_translation", "translation_strict", "sql_translation_strict"):
            if key in benchmark_options:
                return _coerce_bool_option(benchmark_options[key])

    return False


def _manifest_benchmark_slug(value: Any) -> str | None:
    import re as _re

    if value is None:
        return None
    return _re.sub(r"[^a-z0-9]", "", str(value).lower()) or None


def _collect_manifest_benchmark_slugs(
    result: BenchmarkResults,
    benchmark: Any = None,
    config: Any = None,
) -> set[str]:
    allowed: set[str] = set()

    def _add(value: Any) -> None:
        if not isinstance(value, str) or not value.strip():
            return
        for candidate in (value, normalize_benchmark_id(value)):
            slug = _manifest_benchmark_slug(candidate)
            if slug:
                allowed.add(slug)

    _add(getattr(result, "benchmark_id", None))
    _add(getattr(result, "benchmark_name", None))
    if config is not None:
        _add(getattr(config, "name", None))
    if benchmark is None:
        return allowed

    for attr, skip in (
        ("_get_benchmark_name", False),
        ("get_data_source_benchmark", getattr(benchmark, "GENERATES_OWN_OUTPUT", False) is True),
    ):
        if skip:
            continue
        getter = getattr(benchmark, attr, None)
        if callable(getter):
            try:
                _add(getter())
            except Exception as exc:
                logger.debug("ignoring %s lookup failure: %s", attr, exc)
    return allowed


def _manifest_matches_result(
    manifest: Any,
    result: BenchmarkResults,
    benchmark: Any = None,
    config: Any = None,
) -> bool:
    if not isinstance(manifest, dict):
        return False
    manifest_benchmark = _manifest_benchmark_slug(manifest.get("benchmark"))
    allowed = _collect_manifest_benchmark_slugs(result, benchmark=benchmark, config=config)
    if manifest_benchmark and allowed and manifest_benchmark not in allowed:
        return False
    try:
        manifest_scale = manifest.get("scale_factor")
        result_scale = getattr(result, "scale_factor", None)
        if manifest_scale is not None and result_scale is not None and float(manifest_scale) != float(result_scale):
            return False
    except (TypeError, ValueError):
        return False
    return True


def _adapter_reused_database(adapter: Any) -> bool:
    return bool(getattr(adapter, "database_was_reused", False))


def _collect_reused_table_stats(adapter: Any, benchmark: Any, connection: Any) -> dict[str, int]:
    table_stats: dict[str, int] = {}
    get_schema = getattr(benchmark, "get_schema", None)
    if not callable(get_schema):
        return table_stats
    try:
        schema = get_schema()
    except Exception as exc:
        logger.debug("collecting reused table stats skipped (get_schema failed): %s", exc)
        return table_stats
    if isinstance(schema, dict):
        table_names = list(schema)
    elif isinstance(schema, list):
        table_names = [str(entry.get("name", entry)).lower() for entry in schema if isinstance(entry, dict)]
        table_names += [str(entry).lower() for entry in schema if isinstance(entry, str)]
    else:
        return table_stats
    get_row_count = getattr(adapter, "get_table_row_count", None)
    if not callable(get_row_count):
        return table_stats
    for table_name in table_names:
        try:
            table_stats[table_name] = int(get_row_count(connection, table_name))
        except Exception as exc:
            logger.warning("Could not get row count for reused table %s: %s", table_name, exc)
            table_stats[table_name] = None
    return table_stats


def _resolve_effective_table_format(config_options: Mapping[str, Any], source: Any | None) -> str | None:
    requested = config_options.get("table_format")
    if isinstance(requested, str) and requested.strip():
        return requested.strip().lower()
    selected_formats = set(source.table_formats.values()) if source else set()
    if "parquet" in selected_formats:
        return "parquet"
    if len(selected_formats) == 1:
        return next(iter(selected_formats))
    return None


def _resolve_loader_source(
    benchmark: Any,
    data_dir: Any,
    config_options: Mapping[str, Any],
    platform_name: str | None,
    platform_config: Mapping[str, Any] | None,
    manifest: dict[str, Any] | None = None,
) -> Any | None:
    platform_name = str(platform_name or "").strip().lower()
    if platform_name in {"", "data_only"}:
        return None
    try:
        from benchbox.platforms.base.data_loading import DataSourceResolver

        resolver = DataSourceResolver(
            platform_name=platform_name,
            table_mode=str(config_options.get("table_mode") or "native").strip().lower(),
            platform_config=platform_config,
            requested_format=config_options.get("table_format"),
        )
        return resolver.locate(benchmark, data_dir, manifest)
    except Exception as exc:
        logger.debug("could not resolve the files the platform loads: %s", exc)
        return None


def _loaded_entries_valid(
    manifest: dict[str, Any], output_dir: Any, source: Any | None, requested_format: str | None
) -> bool:
    from benchbox.utils.datagen_manifest import get_table_files

    loaded = set(_loaded_paths(source)) if source else set()
    for table in manifest.get("tables", {}):
        entries = get_table_files(manifest, table, requested_format) or get_table_files(manifest, table)
        for entry in entries:
            if not _validate_manifest_entry(entry, output_dir, table):
                return False
            if loaded:
                loaded.discard(os.path.abspath(str(output_dir.joinpath(entry["path"]))))
    if not loaded:
        return True
    listed = _listed_entries(manifest, output_dir)
    return all(
        _validate_manifest_entry(listed[path][1], output_dir, listed[path][0]) for path in loaded if path in listed
    )


def _listed_entries(manifest: Mapping[str, Any], output_dir: Any) -> dict[str, tuple[str, dict[str, Any]]]:
    return {
        os.path.abspath(str(output_dir.joinpath(entry["path"]))): (table_name, entry)
        for table_name, table_data in (manifest.get("tables") or {}).items()
        for entry in _collect_all_entries(table_data)
    }


def _loaded_paths(source: Any) -> Iterator[str]:
    from benchbox.platforms.base.data_loading import normalize_table_paths

    return (os.path.abspath(path) for paths in source.tables.values() for path in normalize_table_paths(paths))


def _loaded_table_codec(
    benchmark: Any,
    config_options: Mapping[str, Any],
    platform_name: str | None,
    platform_config: Mapping[str, Any] | None,
) -> str | None:
    output_dir = getattr(benchmark, "output_dir", None)
    normalized_platform = str(platform_name or "").strip().lower()
    if output_dir is None or normalized_platform in {"", "data_only"}:
        return None
    try:
        manifest = _load_manifest_data(output_dir, None)
    except (OSError, ValueError) as exc:
        logger.debug("could not read the codec of the loaded data: %s", exc)
        return None
    if manifest is None:
        return None
    source = _resolve_loader_source(benchmark, output_dir, config_options, normalized_platform, platform_config)
    if source is None or "vortex" in source.table_formats.values():
        return None
    listed = _listed_entries(manifest, output_dir)
    codecs = set()
    for path in _loaded_paths(source):
        entry = listed[path][1] if path in listed else {}
        codecs.add((entry.get("metadata") or {}).get("compression", entry.get("compression")))
    return codecs.pop() if len(codecs) == 1 else None


def _manifest_identity_matches(benchmark: Any, manifest: dict[str, Any]) -> bool:
    implementation = getattr(benchmark, "_impl", benchmark)
    generator = getattr(implementation, "data_generator", None)
    for owner in (benchmark, implementation, generator):
        check = getattr(owner, "manifest_matches_datagen_identity", None)
        if callable(check):
            with recorded_parquet_output(benchmark, manifest):
                return bool(check(manifest))
    return True


def _cached_format_unusable(manifest: Mapping[str, Any], config_options: Mapping[str, Any]) -> str | None:
    if "parquet_compression" not in manifest or str(config_options.get("table_format") or "").strip():
        return None
    return "cached Parquet data does not hold the requested delimited files; regenerating them"


def _attach_datagen_version(
    result: BenchmarkResults,
    benchmark: Any = None,
    *,
    config: Any = None,
    platform_config: Mapping[str, Any] | None = None,
    dataset_identity_established: bool = True,
) -> BenchmarkResults:
    try:
        if not dataset_identity_established:
            return result
        if getattr(result, "data_generation_version", None) is not None:
            return result
        from benchbox.utils.datagen_version import manifest_datagen_is_current, resolve_manifest_datagen_hash

        output_dir = getattr(benchmark, "output_dir", None) if benchmark is not None else None
        if output_dir is None:
            return result
        manifest_path = output_dir.joinpath("_datagen_manifest.json")
        if not hasattr(manifest_path, "exists") or not manifest_path.exists():
            return result
        manifest = load_manifest(manifest_path)
        config_options = (getattr(config, "options", None) or {}) if config is not None else {}
        bound_backend = resolve_bound_backend(benchmark, config_options)
        source = None
        if manifest.get("tables") and not config_options.get("table_format"):
            source = _resolve_loader_source(
                benchmark, output_dir, config_options, getattr(result, "platform", None), platform_config
            )
        effective_table_format = _resolve_effective_table_format(config_options, source)
        if not manifest_datagen_is_current(
            manifest,
            expected_backend=bound_backend.name,
            expected_table_format=effective_table_format,
        ):
            return result
        if not _manifest_matches_result(manifest, result, benchmark, config=config):
            return result
        if not _manifest_identity_matches(benchmark, manifest):
            return result
        result.data_generation_version = manifest.get("data_generation_version")
        result.data_generation_hash = resolve_manifest_datagen_hash(
            manifest,
            table_format=effective_table_format,
        )
        source_hash = resolve_manifest_datagen_hash(manifest, table_format="tbl")
        if source_hash != result.data_generation_hash:
            result.data_generation_source_hash = source_hash
        if getattr(result, "benchmark_id", None) == "vector_search":
            result.vector_dimensions = manifest["data_generation_configuration"]["options"]["dimensions"]
            fields = ["data_organization"] if layout_requested(manifest.get("data_organization")) else []
            if result.data_generation_hash == manifest.get("parquet_data_generation_identity_hash"):
                fields.extend(("parquet_writer", "parquet_row_group_size", "parquet_table_layouts"))
            result.vector_layout = {key: manifest[key] for key in fields if key in manifest} or None
        result.data_generator_backend = str(manifest.get("generator_backend") or "legacy")
        generator_version = manifest.get("generator_backend_version")
        result.data_generator_backend_version = str(generator_version) if generator_version is not None else None
        result.data_generator_output_contract = (
            bundle_contract_record(manifest.get("benchmark"), manifest, manifest.get("scale_factor")) or None
        )
        if str(manifest.get("benchmark", "")).lower() == "tpcdi":
            seed = manifest.get("seed")
            if isinstance(seed, int) and not isinstance(seed, bool):
                result.data_generation_seed = seed
        if str(manifest.get("benchmark", "")).lower() == "flightdata":
            result.flightdata_source_provenance = manifest.get("source_provenance")
    except Exception as exc:
        logger.debug("leaving data-generation provenance unset: %s", exc)
    return result


def _pre_run_data_stamp(benchmark: Any, established: bool, table_format: str | None) -> str:
    from benchbox.core.validation.stream_checks import UNESTABLISHED_DATA_STAMP

    if not established:
        return UNESTABLISHED_DATA_STAMP
    try:
        from benchbox.utils.datagen_version import manifest_datagen_is_current

        manifest_path = benchmark.output_dir.joinpath("_datagen_manifest.json")
        manifest = load_manifest(manifest_path)
        pre_run_backend = resolve_bound_backend(benchmark)
        if not manifest_datagen_is_current(
            manifest,
            expected_backend=pre_run_backend.name,
            expected_table_format=table_format,
        ):
            return UNESTABLISHED_DATA_STAMP
        if not _manifest_identity_matches(benchmark, manifest):
            return UNESTABLISHED_DATA_STAMP
        if manifest.get("benchmark") == "tpcds_obt":
            from benchbox.utils.datagen_version import resolve_manifest_datagen_hash

            return resolve_manifest_datagen_hash(manifest, table_format=table_format) or UNESTABLISHED_DATA_STAMP
        source_identity = manifest.get("data_generation_identity_hash") or manifest.get("base_constants_hash")
        return source_identity if isinstance(source_identity, str) else UNESTABLISHED_DATA_STAMP
    except Exception as exc:
        logger.debug("data stamp of the run is not established: %s", exc)
        return UNESTABLISHED_DATA_STAMP


def _attach_power_stream_policy(result: BenchmarkResults, *, official: bool) -> BenchmarkResults:
    from benchbox.core.results.power_stream_policy import current_power_stream_policy

    policy = current_power_stream_policy(result.benchmark_id, official=official)
    if policy is not None:
        result.power_stream_policy = policy
    return result


def _attach_query_revisions(result: BenchmarkResults) -> BenchmarkResults:
    from benchbox.core.results.query_workload_policy import current_query_revisions

    if result.benchmark_id == "tpchavoc" and (result.execution_metadata or {}).get("mode") == "dataframe":
        return result
    optimizations = (result.tunings_applied or {}).get("platform_optimizations") or {}
    revisions = current_query_revisions(
        result.benchmark_id,
        getattr(result, "vector_search", None),
        platform=getattr(result, "platform", None),
        hnsw_settings=optimizations.get("hnsw_settings"),
        mode=(result.execution_metadata or {}).get("mode"),
    )
    if revisions and result.benchmark_id == "tpchavoc":
        from benchbox.core.results.query_normalizer import normalize_query_id

        executed = {
            normalize_query_id(row.get("query_id") or row.get("id") or row.get("query") or "")
            for row in result.query_results
        }
        revisions = {key: value for key, value in revisions.items() if key in executed}
    if revisions:
        result.query_revisions = revisions
    return result


def _attach_run_metadata(
    result: BenchmarkResults,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    translation_outcomes: Any,
    strict_translation: bool,
) -> BenchmarkResults:
    result = _attach_translation_metadata(result, translation_outcomes, strict_mode=strict_translation)
    result = _attach_variant_comparability_metadata(result, benchmark)
    result = _attach_power_stream_policy(result, official=benchmark_config.official)
    return _attach_query_revisions(result)


def _attach_variant_comparability_metadata(result: BenchmarkResults, benchmark: Any) -> BenchmarkResults:
    try:
        info_getter = getattr(benchmark, "get_benchmark_info", None)
        if info_getter is None:
            return result
        summary = (info_getter() or {}).get("variant_comparability")
        if not isinstance(summary, dict) or not summary:
            return result
        if not isinstance(result.execution_metadata, dict):
            result.execution_metadata = {}
        result.execution_metadata["variant_comparability"] = summary
    except Exception as exc:
        logger.debug("leaving variant comparability metadata unset: %s", exc)
    return result


def _attach_translation_metadata(
    result: BenchmarkResults,
    outcomes: list[SqlTranslationOutcome],
    *,
    strict_mode: bool,
) -> BenchmarkResults:
    summary = summarize_sql_translation_outcomes(outcomes, strict_mode=strict_mode)
    if not summary:
        return result

    if not isinstance(result.execution_metadata, dict):
        result.execution_metadata = {}
    result.execution_metadata["translation"] = summary

    if summary.get("status") in {"fallback", "failed"} and (result.validation_status or "").upper() in {
        "PASSED",
        NO_REFERENCE_VALIDATION_STATUS,
    }:
        result.validation_status = "UNCERTAIN"
        result.validation_details = result.validation_details or {}
        warnings = result.validation_details.setdefault("warnings", [])
        if isinstance(warnings, list):
            warnings.append("SQL translation fell back to source SQL; result correctness is uncertain.")

    return result


def _enrich_driver_runtime_metadata(
    result: BenchmarkResults,
    *,
    adapter: Any | None,
    database_config: DatabaseConfig | None,
) -> BenchmarkResults:
    apply_driver_metadata(result, database_config=database_config, platform_adapter=adapter)
    return result


def _enrich_normalized_runtime_metadata(
    result: BenchmarkResults,
    *,
    adapter: Any | None,
    platform_config: Mapping[str, Any] | None = None,
) -> BenchmarkResults:
    if adapter is None:
        return result
    if not _has_adapter_runtime_metadata(result):
        platform_info = result.platform_info if isinstance(result.platform_info, Mapping) else None
        execution_metadata = result.execution_metadata if isinstance(result.execution_metadata, Mapping) else {}
        metadata = collect_normalized_result_metadata(
            adapter,
            platform_info=platform_info,
            platform_config=platform_config,
            execution_mode=str(execution_metadata.get("mode") or execution_metadata.get("execution_mode") or ""),
        )
        apply_normalized_result_metadata(result, metadata)
    return attach_execution_engine_receipt(result, adapter)


def _has_adapter_runtime_metadata(result: BenchmarkResults) -> bool:
    environment = result.execution_environment if isinstance(result.execution_environment, Mapping) else {}
    runtime = environment.get("platform_runtime") if isinstance(environment.get("platform_runtime"), Mapping) else {}
    deployment = result.platform_deployment if isinstance(result.platform_deployment, Mapping) else {}

    has_runtime = bool(
        runtime
        and (
            runtime.get("runtime_type") not in (None, "", "unknown")
            or runtime.get("collection_error_class") not in (None, "")
            or runtime.get("collection_status") not in (None, "", "unavailable")
        )
    )
    has_deployment = bool(deployment and deployment.get("deployment_type") not in (None, "", "unknown"))
    return has_runtime and has_deployment


def _resolve_load_only_tuning(adapter: object, benchmark: object) -> tuple[bool, Any, bool]:
    full_lifecycle = callable(getattr(adapter, "_setup_fresh_database_phases", None))
    get_effective_tuning = getattr(adapter, "get_effective_tuning_configuration", None)
    effective_tuning_config = get_effective_tuning() if callable(get_effective_tuning) else None
    tuned_run = bool(getattr(adapter, "tuning_enabled", False) and effective_tuning_config)
    if tuned_run:
        if not full_lifecycle:
            raise RuntimeError(
                f"Load-only mode cannot run a tuned configuration on platform "
                f"'{getattr(adapter, 'platform_name', type(adapter).__name__)}': the adapter does not "
                "implement the full apply → load → reconcile → export lifecycle. "
                "Run the full lifecycle or use --tuning notuning."
            )
        tuning_errors, tuning_warnings = effective_tuning_config.validate_for_platform_detailed(
            getattr(adapter, "canonical_platform_type", getattr(adapter, "platform_name", "")),
            benchmark_id=get_benchmark_id_for_class_name(type(benchmark).__name__),
        )
        for tuning_warning in tuning_warnings:
            logger.warning("Tuning configuration warning: %s", tuning_warning)
        if tuning_errors:
            raise ValueError(f"Invalid tuning configuration: {'; '.join(tuning_errors)}")
    return full_lifecycle, effective_tuning_config, tuned_run


def _run_load_only_table_phase(
    adapter: object,
    benchmark: Any,
    connection: Any,
    data_dir: Any,
    table_mode: str,
    full_lifecycle: bool,
    effective_tuning_config: Any,
) -> tuple[dict[str, int], float, Any, float, dict[str, Any], str, str | None, bool]:
    table_stats: dict[str, int] = {}
    load_time = 0.0
    schema_time = 0.0
    per_table_timings = None
    tuning_metadata_saved = False
    require_layout = getattr(adapter, "require_loaded_file_layout", None)
    if callable(require_layout) and _adapter_reused_database(adapter):
        require_layout(connection)
    if table_mode == "external":
        if full_lifecycle:
            if _adapter_reused_database(adapter):
                phases = adapter._setup_reused_database_phases(benchmark, connection)
            else:
                phases = adapter._setup_fresh_database_phases(benchmark, connection, effective_tuning_config)
            schema_time, schema, load_time, table_stats, _, tuning_metadata_saved = phases
            schema_phase = {"status": schema.status, "duration_ms": schema.duration_ms}
            per_table_timings = getattr(adapter, "_last_per_table_timings", None)
        else:
            table_stats, load_time, per_table_timings = as_external_table_loader(adapter).create_external_tables(
                benchmark, connection, data_dir
            )
            require_loaded_tables(benchmark, table_stats)
            if callable(record_layout := getattr(adapter, "record_loaded_file_layout", None)):
                record_layout(connection)
            schema_phase = {"status": "SKIPPED", "duration_ms": 0}
        if schema_phase["status"] == "SKIPPED":
            schema_phase["reason"] = "External table mode bypasses native schema+load materialization"
        return (
            table_stats,
            load_time,
            per_table_timings,
            schema_time,
            schema_phase,
            "COMPLETED",
            None,
            tuning_metadata_saved,
        )
    if _adapter_reused_database(adapter):
        logger.info("Database being reused - skipping schema creation and data loading (load-only mode)")
        table_stats = _collect_reused_table_stats(adapter, benchmark, connection)
        schema_phase = {
            "status": "SKIPPED",
            "duration_ms": 0,
            "reason": "Reusing compatible existing database - schema creation skipped",
        }
        return (
            table_stats,
            load_time,
            per_table_timings,
            schema_time,
            schema_phase,
            "SKIPPED",
            "Reusing compatible existing database - data loading skipped",
            False,
        )
    if full_lifecycle:
        (
            schema_time,
            _schema_creation_phase,
            load_time,
            table_stats,
            _data_loading_phase,
            tuning_metadata_saved,
        ) = adapter._setup_fresh_database_phases(benchmark, connection, effective_tuning_config)
        per_table_timings = getattr(adapter, "_last_per_table_timings", None)
    else:
        native_loader = as_native_table_loader(adapter)
        schema_time = native_loader.create_schema(benchmark, connection)
        table_stats, load_time, per_table_timings = native_loader.load_data(benchmark, connection, data_dir)
    require_loaded_tables(benchmark, table_stats)
    schema_phase = {
        "status": "COMPLETED",
        "duration_ms": int(schema_time * 1000),
    }
    return (
        table_stats,
        load_time,
        per_table_timings,
        schema_time,
        schema_phase,
        "COMPLETED",
        None,
        tuning_metadata_saved,
    )


def _load_only_data_dir(benchmark: Any, adapter: object, config: BenchmarkConfig) -> Any:
    data_dir = getattr(benchmark, "output_dir", None)
    if data_dir is None:
        data_dir = _resolve_output_dir_handler(benchmark, None)
    if data_dir is None:
        raise RuntimeError("Benchmark output directory not configured; cannot perform load-only operations")
    options = getattr(config, "options", None) or {}
    if str(options.get("table_mode")).lower() == "external" and getattr(benchmark, "tables", None):
        hold_external_generations(benchmark, benchmark.tables)
    elif isinstance(data_dir, Path) and getattr(benchmark, "_generation_leases", None) is None:
        requested = _requested_table_format(adapter, options)
        hold_generations(benchmark, data_dir, read_source_manifest(data_dir), requested)
    return data_dir


def _execute_load_only_mode(
    *,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    adapter: object,
    platform_config: dict[str, Any] | None,
    validation_opts: ValidationOptions,
    table_mode: str = "native",
    gather_statistics: bool = False,
) -> tuple[BenchmarkResults, ValidationResult | None]:

    connection = None
    postload_result: ValidationResult | None = None

    connection_lifecycle = as_connection_lifecycle(adapter)
    adapter.benchmark = adapter.benchmark_instance = benchmark
    adapter._existing_db_decided = False
    adapter._load_source = None
    full_lifecycle, effective_tuning_config, tuned_run = _resolve_load_only_tuning(adapter, benchmark)
    if full_lifecycle:
        adapter._start_applied_tuning_ledger()
    try:
        connection = _open_run_connection(adapter, connection_lifecycle, platform_config)

        if table_mode == "external":
            if not getattr(adapter, "supports_external_tables", False):
                raise RuntimeError(
                    f"Platform '{getattr(adapter, 'platform_name', type(adapter).__name__)}' "
                    "does not support --table-mode external"
                )
            validate_external = getattr(adapter, "validate_external_table_requirements", None)
            if callable(validate_external):
                validate_external()

        data_dir = _load_only_data_dir(benchmark, adapter, benchmark_config)

        (
            table_stats,
            load_time,
            per_table_timings,
            schema_time,
            schema_phase,
            data_loading_phase_status,
            data_loading_phase_reason,
            tuning_metadata_saved,
        ) = _run_load_only_table_phase(
            adapter, benchmark, connection, data_dir, table_mode, full_lifecycle, effective_tuning_config
        )

        if validation_opts.enable_postload_validation:
            postload_result = _validate_load_only_tables(adapter, benchmark, connection, benchmark_config)

        data_loading_phase: dict[str, Any] = {
            "status": data_loading_phase_status,
            "duration_ms": int(load_time * 1000),
        }
        if data_loading_phase_reason is not None:
            data_loading_phase["reason"] = data_loading_phase_reason

        tunings_applied_dict = None
        requested_config_hash = None
        tuning_validation_status = None
        applied_ledger_payload = None
        applied_ledger_hash = None
        if full_lifecycle:
            (
                tunings_applied_dict,
                requested_config_hash,
                tuning_validation_status,
                applied_ledger_payload,
                applied_ledger_hash,
            ) = adapter._export_load_only_tuning(
                connection,
                getattr(benchmark_config, "benchmark_type", "olap"),
                effective_tuning_config,
                tuned_run,
            )
        attaches = getattr(adapter, "attaches_external_tables", False) is True
        phases = {
            "data_generation": {"status": "SKIPPED" if attaches else "COMPLETED"},
            "schema_creation": schema_phase,
            "data_loading": data_loading_phase,
        }

        statistics_time_seconds = 0.0
        run_statistics_phase = getattr(adapter, "run_statistics_phase", None)
        if gather_statistics and callable(run_statistics_phase):
            statistics_phase = as_statistics_phase_runner(adapter).run_statistics_phase(
                benchmark,
                connection,
                benchmark_name=benchmark_config.name,
                table_names=sorted(table_stats) if table_stats else None,
                reset=getattr(benchmark_config, "stats_reset", None),
                collect_per_table_timing=bool(getattr(benchmark_config, "stats_per_table_timing", False)),
            )
            if statistics_phase is not None:
                phases["statistics"] = {
                    "status": statistics_phase.status,
                    "duration_ms": statistics_phase.duration_ms,
                    "stats_mode": statistics_phase.stats_mode,
                    "tables_analyzed": statistics_phase.tables_analyzed,
                }
                if statistics_phase.stats_lifecycle:
                    phases["statistics"]["stats_lifecycle"] = statistics_phase.stats_lifecycle
                if statistics_phase.per_table_ms:
                    phases["statistics"]["per_table_ms"] = statistics_phase.per_table_ms
                statistics_time_seconds = (statistics_phase.duration_ms or 0) / 1000.0

        total_rows = loaded_row_total(table_stats)
        data_size_mb = 0.0
        if hasattr(adapter, "_calculate_data_size"):
            try:
                data_size_mb = adapter._calculate_data_size(benchmark)
            except Exception:
                data_size_mb = 0.0

        result_obj = benchmark.create_enhanced_benchmark_result(
            platform=getattr(adapter, "platform_name", "load_only"),
            query_results=[],
            duration_seconds=schema_time + load_time + statistics_time_seconds,
            phases=phases,
            execution_metadata={"mode": "load_only"},
            schema_creation_time=schema_time,
            data_loading_time=load_time,
            table_statistics=table_stats,
            per_table_timings=per_table_timings,
            total_rows_loaded=total_rows,
            data_size_mb=data_size_mb,
            tunings_applied=tunings_applied_dict,
            tuning_validation_status=tuning_validation_status,
            tuning_metadata_saved=tuning_metadata_saved,
            tuning_config_hash=requested_config_hash,
            applied_tuning_ledger=applied_ledger_payload,
            applied_ledger_hash=applied_ledger_hash,
            tuning_source_file=getattr(adapter, "tuning_source_file", None),
            tuning_source=getattr(adapter, "tuning_source", None),
        )
        return _with_session_facts(adapter, connection, result_obj), postload_result
    finally:
        if connection is not None:
            connection_lifecycle.close_connection(connection)


def _normalize_table_schema(table_name: str, table_def: Any) -> dict[str, Any]:
    if isinstance(table_def, dict):
        return table_def
    raw_columns = getattr(table_def, "columns", None)
    if raw_columns is None:
        raise RuntimeError(f"Unsupported schema entry for table '{table_name}': {type(table_def)}")
    columns: list[dict[str, Any]] = []
    for col in raw_columns:
        if isinstance(col, dict):
            columns.append(col)
            continue
        sql_type = col.sql_type() if callable(getattr(col, "sql_type", None)) else getattr(col, "type", None)
        if sql_type is None:
            data_type = getattr(col, "data_type", None)
            sql_type = getattr(data_type, "value", data_type)
        columns.append(
            {
                "name": col.name,
                "type": str(sql_type),
                "nullable": bool(getattr(col, "nullable", True)),
            }
        )
    return {"name": getattr(table_def, "name", table_name), "columns": columns}


def get_table_schemas_from_benchmark(benchmark: Any) -> dict[str, dict[str, Any]]:
    if not hasattr(benchmark, "get_schema"):
        raise RuntimeError(f"Benchmark {type(benchmark).__name__} does not provide get_schema() method")

    try:
        schema = benchmark.get_schema()
    except Exception as e:
        raise RuntimeError(f"Failed to get schema from benchmark: {e}") from e

    if isinstance(schema, dict):
        return {name: _normalize_table_schema(name, table_def) for name, table_def in schema.items()}
    elif isinstance(schema, list):
        return {table["name"].lower(): _normalize_table_schema(table["name"].lower(), table) for table in schema}
    else:
        raise RuntimeError(f"Unexpected schema format: {type(schema)}")


def _run_format_conversion(
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
) -> dict[str, Any] | None:
    options_dict = getattr(benchmark_config, "options", {}) or {}
    table_format = options_dict.get("table_format")
    if benchmark_config.name == "semi_structured":
        if table_format and str(table_format).lower() != "parquet":
            raise ValueError("Semi-Structured requires the original Parquet files; conversion changes the layout")
        return None

    if not table_format:
        return None

    allowed_formats = {"parquet", "vortex", "delta", "iceberg"}
    if table_format.lower() not in allowed_formats:
        logger.error(f"Invalid format: {table_format}. Allowed: {allowed_formats}")
        return None

    output_dir = getattr(benchmark, "output_dir", None)
    if output_dir is None:
        logger.warning("Cannot convert format: benchmark output_dir not configured")
        return None

    manifest_path = output_dir / "_datagen_manifest.json"
    if not manifest_path.exists():
        logger.warning(f"Cannot convert format: manifest not found at {manifest_path}")
        return None

    try:
        schemas = get_table_schemas_from_benchmark(benchmark)
    except RuntimeError as e:
        logger.error(f"Format conversion failed: {e}")
        return None

    tf_compression = options_dict.get("table_format_compression", DEFAULT_OUTPUT_COMPRESSION_TYPE)
    tf_partition_cols = options_dict.get("table_format_partition_cols", [])

    options = ConversionOptions(
        compression=tf_compression,
        partition_cols=tf_partition_cols or [],
        merge_shards=True,
        validate_row_count=True,
    )

    table_mode = options_dict.get("table_mode", "native")
    if table_format == "vortex" and str(table_mode).lower() == "external":
        options.metadata["require_duckdb_writer"] = True

    orchestrator = FormatConversionOrchestrator()
    logger.info(f"Converting benchmark data to {table_format} format (compression: {options.compression})")

    try:
        results = orchestrator.convert_benchmark_tables(
            manifest_path=manifest_path,
            output_dir=output_dir,
            target_format=table_format,
            schemas=schemas,
            options=options,
        )
        logger.info(f"✓ Format conversion complete: {len(results)} tables converted")
        kept = orchestrator.kept_codecs
        if not results and kept and options.compression not in kept:
            logger.warning(
                f"The existing {table_format} data is {', '.join(sorted(kept))}-compressed and is used as is. "
                f"Regenerate with --force to write {options.compression}."
            )
        return results
    except Exception as e:
        logger.error(f"Format conversion failed: {e}")
        raise RuntimeError(f"Format conversion to {table_format} failed") from e


@dataclass
class LifecyclePhases:
    generate: bool = True
    load: bool = True
    execute: bool = True
    statistics: bool = False
    qualify: bool = False


@dataclass
class ValidationOptions:
    enable_preflight_validation: bool = False
    enable_postgen_manifest_validation: bool = False
    enable_postload_validation: bool = False


def _resolve_verbosity_settings(
    verbosity: VerbositySettings | None,
    options_map: Any,
) -> VerbositySettings:
    if verbosity is not None:
        return verbosity
    stored = options_map.get("verbosity_settings") if isinstance(options_map, Mapping) else None
    if isinstance(stored, VerbositySettings):
        return stored
    if isinstance(stored, Mapping):
        return VerbositySettings.from_mapping(stored)
    return VerbositySettings.from_mapping(options_map)


def _loaded_file_shapes(source: Any, listed: Mapping[str, tuple[str, dict[str, Any]]]) -> dict[str, list[Any]]:
    from benchbox.platforms.base.data_loading import normalize_table_paths

    shapes = {}
    for table, value in source.tables.items():
        count = 0
        codecs = set()
        for path in normalize_table_paths(value):
            entry = listed.get(os.path.abspath(path), (table, {}))[1]
            metadata = entry.get("metadata") or {}
            if "files" in metadata:
                count += len(metadata["files"])
            elif "directory_files" in metadata:
                count += sum(
                    name.endswith(".parquet") and not name.startswith(("_delta_log/", "metadata/"))
                    for name in metadata["directory_files"]
                )
            else:
                count += 1
            codec = metadata.get("compression", entry.get("compression"))
            codecs.add(str(codec or detect_compression(path)))
        shapes[str(table).lower()] = [source.table_formats.get(table), count, sorted(codecs)]
    return shapes


def _file_layout_identity(
    benchmark: Any,
    options: Mapping[str, Any],
    table_format: str | None,
    platform_name: str | None,
    platform_config: Mapping[str, Any] | None,
) -> str:
    layout: dict[str, Any] = {}
    organization = None
    output_dir = getattr(benchmark, "output_dir", None)
    source = None
    if output_dir is not None:
        try:
            manifest = _load_manifest_data(output_dir, None)
        except (OSError, ValueError) as exc:
            logger.debug("could not read the layout of the loaded data: %s", exc)
            manifest = None
        if manifest:
            organization = manifest.get("data_organization")
            source = _resolve_loader_source(benchmark, output_dir, options, platform_name, platform_config, manifest)
            if source is not None:
                layout["files"] = _loaded_file_shapes(source, _listed_entries(manifest, output_dir))
            else:
                layout["compression"] = manifest.get("compression")
            if source is None or "native_parts" in manifest:
                layout["parts"] = manifest.get("native_parts", 1)
    if not layout_requested(organization):
        organization = {k: v for k, v in (options.get("data_organization") or {}).items() if k != "parts"}
    if organization:
        layout["data_organization"] = organization
    if table_format:
        codec = options.get("table_format_compression") or DEFAULT_OUTPUT_COMPRESSION_TYPE
        shapes = layout.get("files", {})
        if table_format != _resolve_effective_table_format({}, source) or any(
            codecs != [codec] for fmt, _, codecs in shapes.values() if fmt == table_format
        ):
            layout["table_format"] = table_format
            layout["compression"] = codec
    if partition_cols := _parse_partition_cols(options.get("table_format_partition_cols")):
        layout["partition_cols"] = partition_cols
    return hashlib.sha256(json.dumps(layout, sort_keys=True, default=str).encode()).hexdigest()


def _bind_load_file_layout(
    adapter: Any | None,
    benchmark: Any,
    options: Mapping[str, Any],
    table_format: str | None,
    loads: bool,
    platform_config: Mapping[str, Any] | None,
) -> None:
    if adapter is None:
        return
    adapter.load_file_layout = _file_layout_identity(
        benchmark, options, table_format, getattr(adapter, "platform_name", None), platform_config
    )
    requested_format = None if adapter.load_format_defaulted else table_format
    adapter.load_layout_requested = bool(requested_format or options.get("data_organization"))
    adapter.load_layout_checked = adapter.load_layout_requested or (loads and not adapter.load_format_defaulted)
    adapter.loaded_layout_confirmed = False


def _parse_partition_cols(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(part).strip() for part in raw if str(part).strip()]
    return []


def _database_platform_options(database_config: DatabaseConfig | None) -> dict[str, Any]:
    if database_config is None:
        return {}

    collected = dict(getattr(database_config, "options", None) or {})
    if hasattr(database_config, "model_dump"):
        data = database_config.model_dump(exclude_none=True)
    else:
        data = dict(getattr(database_config, "__dict__", {}) or {})

    standard_fields = {
        "type",
        "name",
        "connection_string",
        "options",
    }
    for key, value in data.items():
        if key not in standard_fields:
            collected.setdefault(key, value)
    return collected


def _build_run_config_from_options(
    benchmark_config: BenchmarkConfig,
    options: Mapping[str, Any],
    platform_config: dict[str, Any] | None,
    database_config: DatabaseConfig | None,
    validation_opts: ValidationOptions,
    verbosity_settings: VerbositySettings,
    test_type: str,
    table_format: str | None,
    table_format_compression: str | None = None,
    gather_statistics: bool = False,
) -> RunConfig:
    iterations = int(
        options.get("power_iterations", GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS)
        or GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS
    )
    warmups_raw = options.get("power_warmup_iterations")
    warmups = GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS if warmups_raw is None else int(warmups_raw)
    seed_raw = options.get("seed")
    platform_options, platform_option_sources = build_platform_options_capture(
        requested_options=options.get("platform_options"),
        requested_sources=options.get("platform_option_sources"),
        database_options=_database_platform_options(database_config),
    )
    run_options: dict[str, Any] = {}
    requested_phases = options.get("requested_phases")
    if requested_phases:
        run_options["requested_phases"] = list(requested_phases)
    database_options = _database_platform_options(database_config)
    return RunConfig(
        benchmark=benchmark_config.name,
        query_subset=benchmark_config.queries,
        concurrent_streams=benchmark_config.concurrency,
        test_execution_type=test_type,
        scale_factor=benchmark_config.scale_factor,
        seed=(int(seed_raw) if seed_raw is not None else None),
        official=benchmark_config.official,
        platform_options=platform_options or None,
        platform_option_sources=platform_option_sources or None,
        options=run_options,
        connection={
            "database_path": (platform_config or {}).get("database_path"),
        },
        enable_postload_validation=validation_opts.enable_postload_validation,
        verbose=verbosity_settings.verbose,
        verbose_level=verbosity_settings.level,
        verbose_enabled=verbosity_settings.verbose_enabled,
        very_verbose=verbosity_settings.very_verbose,
        quiet=verbosity_settings.quiet,
        iterations=max(1, iterations),
        warm_up_iterations=max(0, warmups),
        power_fail_fast=bool(options.get("power_fail_fast", False)),
        stream_timeout_seconds=options.get("stream_timeout_seconds"),
        stream_timeout_source=options.get("stream_timeout_source"),
        cancel_on_timeout=bool(options.get("cancel_on_timeout", False)),
        capture_plans=benchmark_config.capture_plans,
        show_query_plans=(
            bool(database_options.get("show_query_plans")) if "show_query_plans" in database_options else None
        ),
        analyze_plans=getattr(benchmark_config, "analyze_plans", None),
        strict_plan_capture=benchmark_config.strict_plan_capture,
        plan_capture_scope=getattr(benchmark_config, "plan_capture_scope", None),
        plan_queries=getattr(benchmark_config, "plan_queries", None),
        normalize_plan_literals=bool(options.get("normalize_plan_literals", False)),
        gather_statistics=gather_statistics,
        stats_reset=getattr(benchmark_config, "stats_reset", None),
        stats_per_table_timing=bool(getattr(benchmark_config, "stats_per_table_timing", False)),
        table_format=table_format,
        table_format_compression=table_format_compression,
        table_format_partition_cols=_parse_partition_cols(options.get("table_format_partition_cols")),
        client_region=getattr(benchmark_config, "client_region", None) or options.get("client_region"),
        client_cloud=getattr(benchmark_config, "client_cloud", None) or options.get("client_cloud"),
        link_probe=is_probe_requested(getattr(benchmark_config, "link_probe", None)),
    )


def _execute_via_adapter(
    adapter: object,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    system_profile: SystemProfile | None,
    run_config: RunConfig,
    options: Mapping[str, Any],
    phases: LifecyclePhases,
    verbosity_settings: VerbositySettings,
    monitor: Any,
    output_root: str | None,
    is_dataframe_adapter: bool,
) -> BenchmarkResults:
    if is_dataframe_adapter:
        from pathlib import Path

        data_dir = getattr(benchmark, "output_dir", None)
        if data_dir is None and output_root:
            data_dir = Path(output_root)
        elif isinstance(data_dir, str):
            data_dir = Path(data_dir)

        requested_phases = set((getattr(benchmark_config, "options", None) or {}).get("requested_phases") or ())
        throughput_requested = "throughput" in requested_phases
        df_phases = DataFramePhases(
            load=True,
            execute=phases.execute,
            power=not throughput_requested or bool(requested_phases & {"power", "warmup"}),
            throughput=throughput_requested,
        )
        df_options = DataFrameRunOptions(
            ignore_memory_warnings=bool(options.get("ignore_memory_warnings", False)),
            force_regenerate=bool(options.get("force_regenerate", False)),
            prefer_parquet=bool(options.get("prefer_parquet", True)),
            cache_dir=options.get("cache_dir"),
            verbose=verbosity_settings.verbose,
            very_verbose=verbosity_settings.very_verbose,
        )
        return as_dataframe_benchmark_executor(adapter).run_benchmark(
            benchmark,
            benchmark_config=benchmark_config,
            system_profile=system_profile,
            data_dir=data_dir,
            phases=df_phases,
            options=df_options,
            monitor=monitor,
        )

    kwargs = {k: v for k, v in run_config.__dict__.items() if k != "benchmark"}
    if run_config.benchmark is not None:
        kwargs.setdefault("benchmark_name", run_config.benchmark)
    return as_sql_benchmark_executor(adapter).run_benchmark(benchmark, **kwargs)


def _run_data_generation_phase(
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    phases: LifecyclePhases,
    validation_opts: ValidationOptions,
    output_dir_handler: Any,
    monitor: Any,
    validation_records: list[tuple[str, ValidationResult]],
    before_generate: Callable[[], None] | None = None,
    platform_name: str | None = None,
    platform_config: Mapping[str, Any] | None = None,
) -> tuple[float, bool, bool]:
    datagen_start = time.monotonic()

    if phases.generate and validation_opts.enable_preflight_validation:
        preflight_result = _run_preflight_validation(benchmark, benchmark_config, output_dir_handler)
        validation_records.append(("preflight", preflight_result))
        if not preflight_result.is_valid:
            error_msg = ", ".join(preflight_result.errors) or "Unknown preflight validation error"
            raise RuntimeError(f"Preflight validation failed: {error_msg}")

    freshly_generated = False
    manifest_reused = False
    if monitor is not None:
        with monitor.time_operation("data_generation"):
            freshly_generated, manifest_reused = _ensure_data_generated(
                benchmark,
                benchmark_config,
                before_generate,
                platform_name=platform_name,
                platform_config=platform_config,
            )
            if freshly_generated:
                monitor.increment_counter("tables_generated", len(getattr(benchmark, "tables", []) or []))
    else:
        freshly_generated, manifest_reused = _ensure_data_generated(
            benchmark,
            benchmark_config,
            before_generate,
            platform_name=platform_name,
            platform_config=platform_config,
        )

    if validation_opts.enable_postgen_manifest_validation:
        manifest_result = _run_manifest_validation(benchmark, benchmark_config)
        validation_records.append(("post_generation_manifest", manifest_result))

    options = getattr(benchmark_config, "options", None) or {}
    table_format = options.get("table_format")
    if not freshly_generated and not manifest_reused and str(options.get("table_mode")).lower() == "external":
        return time.monotonic() - datagen_start, freshly_generated, manifest_reused
    leases = getattr(benchmark, "_generation_leases", None)
    released = False
    if phases.generate and str(table_format).lower() in {"delta", "iceberg"} and isinstance(leases, GenerationLeases):
        released = leases.release_converted()
    converted = _run_format_conversion(benchmark, benchmark_config) if phases.generate or freshly_generated else None
    if table_format and (converted or released):
        snapshot = _validate_load_snapshot(benchmark, benchmark_config, platform_name, platform_config)
        _populate_tables_from_manifest(
            benchmark, snapshot, table_format=str(table_format).lower(), acquire_leases=False
        )

    return time.monotonic() - datagen_start, freshly_generated, manifest_reused


def _build_data_only_result(
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    datagen_duration: float,
    validation_records: list[tuple[str, ValidationResult]],
    execution_context: ExecutionContext | None,
) -> BenchmarkResults:
    execution_id = uuid.uuid4().hex[:8]
    datagen_phase = {
        "status": "COMPLETED",
        "duration_ms": int(datagen_duration * 1000),
    }
    datagen_phase.update(_read_datagen_stats_from_manifest(benchmark))
    result_obj = benchmark.create_enhanced_benchmark_result(
        platform="data_only",
        query_results=[],
        duration_seconds=datagen_duration,
        phases={"data_generation": datagen_phase},
        execution_metadata={
            "mode": "datagen",
            "benchmark_id": benchmark_config.name,
        },
        execution_id=execution_id,
    )
    result_obj._benchmark_id_override = benchmark_config.name
    result_obj = _finalize_validation_metadata(result_obj, validation_records)
    result_obj = _enrich_driver_runtime_metadata(result_obj, adapter=None, database_config=database_config)
    if execution_context is not None:
        result_obj.execution_context = execution_context.model_dump()
    return _attach_datagen_version(result_obj, benchmark, config=benchmark_config)


def _clickhouse_load_failure_details(
    exc: BaseException,
    *,
    adapter: Any,
    platform_config: Mapping[str, Any] | None,
) -> dict[str, Any] | None:

    if type(exc).__name__ != "ClickHouseServerLoadError" or not all(
        hasattr(exc, attribute) for attribute in ("table_name", "source_files", "rows_attempted", "cause")
    ):
        return None

    resolved_config = dict(platform_config or {})
    memory_keys = (
        "max_memory_usage",
        "max_threads",
        "max_execution_time",
        "insert_block_size",
    )
    memory_settings: dict[str, Any] = {}
    for key in memory_keys:
        value = resolved_config.get(key, getattr(adapter, key, None))
        if value is not None:
            memory_settings[key] = value

    driver_timeout = resolved_config.get("send_receive_timeout", getattr(adapter, "send_receive_timeout", None))
    cause = exc.cause
    return {
        "table": exc.table_name,
        "source_files": [str(path) for path in exc.source_files],
        "rows_attempted": int(exc.rows_attempted),
        "memory_settings": memory_settings,
        "driver_timeout_s": driver_timeout,
        "exception": {
            "type": type(cause).__name__,
            "message": str(cause),
        },
        "result_json": None,
    }


def _build_clickhouse_load_failure_result(
    *,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    adapter: Any,
    platform_config: Mapping[str, Any] | None,
    exc: BaseException,
    execution_context: ExecutionContext | None,
) -> BenchmarkResults:

    details = _clickhouse_load_failure_details(exc, adapter=adapter, platform_config=platform_config)
    if details is None:
        raise TypeError("_build_clickhouse_load_failure_result requires ClickHouseServerLoadError")

    result = BenchmarkResults(
        benchmark_name=getattr(benchmark_config, "display_name", benchmark_config.name.upper()),
        platform=getattr(adapter, "platform_name", getattr(database_config, "type", "unknown")),
        scale_factor=benchmark_config.scale_factor,
        execution_id=uuid.uuid4().hex[:8],
        timestamp=datetime.now(),
        duration_seconds=0.0,
        total_queries=0,
        successful_queries=0,
        failed_queries=0,
        query_results=[],
        query_definitions={},
        execution_phases=ExecutionPhases(setup=SetupPhase()),
        validation_status="FAILED",
        validation_details={"error": str(exc), "load_failure": details},
        data_loading_time=0.0,
        schema_creation_time=0.0,
        total_rows_loaded=0,
        data_size_mb=0.0,
        table_statistics={},
        execution_metadata={"mode": "load_failure"},
    )
    if execution_context is not None:
        result.execution_context = execution_context.model_dump()
    return result


def _build_setup_only_result(
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    adapter: Any,
    database_config: DatabaseConfig | None,
    platform_config: Mapping[str, Any] | None,
    phases: LifecyclePhases,
    validation_records: list[tuple[str, ValidationResult]],
    execution_context: ExecutionContext | None,
    dataset_identity_established: bool = True,
) -> BenchmarkResults:
    if phases.execute and adapter is None:
        raise RuntimeError(
            "Cannot execute benchmark: platform adapter not initialized. "
            "This indicates database configuration is missing or adapter creation failed. "
            "Ensure --platform parameter is provided when using execution phases (power/throughput/maintenance)."
        )
    result_obj = benchmark.create_enhanced_benchmark_result(
        platform=(adapter.platform_name if adapter else "unknown"),
        query_results=[],
        duration_seconds=0.0,
        phases={"setup": {"status": "COMPLETED"}},
        execution_metadata={"mode": "setup_only"},
    )
    result_obj = _finalize_lifecycle_result(
        result_obj,
        validation_records,
        adapter=adapter,
        database_config=database_config,
        platform_config=platform_config,
        execution_context=execution_context,
    )
    return _attach_datagen_version(
        result_obj,
        benchmark,
        config=benchmark_config,
        platform_config=platform_config,
        dataset_identity_established=dataset_identity_established,
    )


def _run_load_only_mode(
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    system_profile: SystemProfile | None,
    adapter: object,
    platform_config: dict[str, Any] | None,
    validation_opts: ValidationOptions,
    table_mode: str,
    options: Mapping[str, Any],
    verbosity_settings: VerbositySettings,
    monitor: Any,
    output_root: str | None,
    is_dataframe_adapter: bool,
    validation_records: list[tuple[str, ValidationResult]],
    gather_statistics: bool = False,
) -> BenchmarkResults:
    if adapter is None:
        raise RuntimeError("Load-only mode requires a platform adapter and database configuration")

    if is_dataframe_adapter:
        from pathlib import Path

        data_dir = getattr(benchmark, "output_dir", None)
        if data_dir is None and output_root:
            data_dir = Path(output_root)
        elif isinstance(data_dir, str):
            data_dir = Path(data_dir)

        df_phases = DataFramePhases(load=True, execute=False)
        df_options = DataFrameRunOptions(
            ignore_memory_warnings=bool(options.get("ignore_memory_warnings", False)),
            force_regenerate=bool(options.get("force_regenerate", False)),
            prefer_parquet=bool(options.get("prefer_parquet", True)),
            cache_dir=options.get("cache_dir"),
            verbose=verbosity_settings.verbose,
            very_verbose=verbosity_settings.very_verbose,
        )
        return as_dataframe_benchmark_executor(adapter).run_benchmark(
            benchmark,
            benchmark_config=benchmark_config,
            system_profile=system_profile,
            data_dir=data_dir,
            phases=df_phases,
            options=df_options,
            monitor=monitor,
        )

    result_obj, postload_result = _execute_load_only_mode(
        benchmark=benchmark,
        benchmark_config=benchmark_config,
        adapter=adapter,
        platform_config=platform_config,
        validation_opts=validation_opts,
        table_mode=table_mode,
        gather_statistics=gather_statistics,
    )
    if postload_result is not None:
        validation_records.append(("post_load", postload_result))
    return result_obj


def _setup_lifecycle_monitor(
    monitor: PerformanceMonitor | None,
    enable_resource_monitoring: bool,
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
) -> tuple[PerformanceMonitor | None, ResourceMonitor | None]:
    if monitor is None and _MONITORING_AVAILABLE:
        monitor = PerformanceMonitor()

    resource_monitor: ResourceMonitor | None = None
    if enable_resource_monitoring and monitor is not None:
        resource_monitor = ResourceMonitor(monitor, sample_interval=2.0)
        resource_monitor.start()

    if monitor is not None:
        monitor.set_metadata("benchmark", benchmark_config.name)
        monitor.set_metadata("scale_factor", getattr(benchmark_config, "scale_factor", 1.0))
        monitor.set_metadata("platform", database_config.type if database_config else "data_only")

    return monitor, resource_monitor


def _target_platform_name(
    database_config: DatabaseConfig | None, platform_adapter: Any | None, platform_config: Any
) -> str | None:
    return (
        getattr(database_config, "type", None)
        or getattr(platform_adapter, "platform_name", None)
        or (platform_config.get("name") if isinstance(platform_config, Mapping) else None)
    )


def _configure_lifecycle_adapter(
    adapter: Any | None,
    database_config: DatabaseConfig | None,
    platform_config: dict[str, Any] | None,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    validation_opts: ValidationOptions,
    verbosity_settings: VerbositySettings | None,
    table_mode: str,
) -> tuple[Any | None, bool]:
    if adapter is None and database_config is not None:
        if table_mode == "external":
            platform_config = {**(platform_config or {}), "table_mode": table_mode}
        adapter = get_platform_adapter(database_config.type, **(platform_config or {}))

    if adapter is not None and benchmark:
        adapter.benchmark_instance = benchmark
        adapter.scale_factor = benchmark_config.scale_factor

    if adapter is not None and hasattr(adapter, "allow_greybeam_inline_load"):
        adapter.allow_greybeam_inline_load = bool(
            (benchmark_config.options or {}).get("allow_greybeam_inline_load", False)
        )

    if adapter is not None and validation_opts.enable_postload_validation and hasattr(adapter, "enable_validation"):
        adapter.enable_validation = True

    if adapter is not None and isinstance(adapter, VerbosityMixin):
        adapter.apply_verbosity(verbosity_settings)

    if adapter is not None and hasattr(adapter, "table_mode"):
        adapter.table_mode = table_mode

    if not _is_dataframe_adapter(adapter):
        return adapter, False
    from benchbox.core.run_service import refuse_open_table_layout_for_dataframes

    refuse_open_table_layout_for_dataframes(getattr(adapter, "platform_name", None), benchmark)
    return adapter, True


def _is_dataframe_adapter(adapter: Any | None) -> bool:
    if adapter is None:
        return False
    if getattr(adapter, "is_dataframe_adapter", False) is True:
        return True
    family = getattr(adapter, "family", None)
    return isinstance(family, str) and callable(getattr(adapter, "run_benchmark", None))


def _dataframe_generation_guard(
    adapter: Any | None,
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
) -> Callable[[], None] | None:
    platform_name = getattr(adapter, "platform_name", None)
    if not isinstance(platform_name, str) or not _is_dataframe_adapter(adapter):
        return None
    if (getattr(benchmark_config, "options", None) or {}).get("ignore_memory_warnings"):
        return None
    return lambda: refuse_insufficient_generation_memory(benchmark, benchmark_config, platform_name)


def _requested_table_format(adapter: Any | None, options: Mapping[str, Any]) -> str:
    named = str(options.get("table_format") or "").strip().lower()
    if named or getattr(adapter, "configures_delta_from_layout", False) is not True:
        return named
    organization = options.get("data_organization") or {}
    return "delta" if organization.get("output_format") == "delta" else ""


def _resolve_lifecycle_table_format(adapter: Any | None, options: dict[str, Any], table_mode: str) -> str | None:
    if adapter is None:
        return None
    table_format_raw = options.get("table_format")
    table_format: str | None = None
    if isinstance(table_format_raw, str) and table_format_raw.strip():
        table_format = table_format_raw.strip().lower()

    if table_format:
        from benchbox.platforms.base.format_capabilities import get_supported_formats, unverified_support_note

        platform_name = getattr(adapter, "platform_name", "unknown")
        supported = get_supported_formats(
            platform_name,
            table_mode=table_mode,
            platform_config=getattr(adapter, "__dict__", None),
        )
        if table_format not in supported:
            advice = getattr(adapter, "refused_format_advice", None)
            raise RuntimeError(
                f"Platform '{platform_name}' does not support table format '{table_format}'. "
                f"Supported formats: {supported}" + (f". Run again with {advice}." if advice else "")
            )
        if note := unverified_support_note(platform_name, table_format):
            logger.warning(note)

    return table_format


def _finalize_lifecycle_result(
    result_obj: BenchmarkResults,
    validation_records: list[tuple[str, ValidationResult]],
    *,
    adapter: Any | None,
    database_config: DatabaseConfig | None,
    platform_config: Mapping[str, Any] | None,
    monitor: PerformanceMonitor | None = None,
    resource_monitor: ResourceMonitor | None = None,
    execution_context: ExecutionContext | None,
) -> BenchmarkResults:
    if resource_monitor is not None:
        resource_monitor.stop()

    result_with_validation = _finalize_validation_metadata(result_obj, validation_records)
    result_with_validation = _enrich_driver_runtime_metadata(
        result_with_validation,
        adapter=adapter,
        database_config=database_config,
    )
    result_with_validation = _enrich_normalized_runtime_metadata(
        result_with_validation,
        adapter=adapter,
        platform_config=platform_config,
    )

    if monitor is not None:
        snapshot = monitor.snapshot()
        attach_snapshot_to_result(result_with_validation, snapshot)

    if execution_context is not None:
        result_with_validation.execution_context = execution_context.model_dump()

    return result_with_validation


def _enforce_gateway_lifecycle(
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    platform_adapter: Any | None,
    phases: LifecyclePhases,
) -> None:
    from benchbox.core.gateway import GREYBEAM_INLINE_LOAD_OPTION, enforce_greybeam_lifecycle

    gateway = getattr(database_config, "gateway", None)
    if not gateway:
        gateway = getattr(getattr(platform_adapter, "gateway_endpoint", None), "name", None)
    options = getattr(benchmark_config, "options", None) or {}
    test_type = getattr(benchmark_config, "test_execution_type", "standard")
    enforce_greybeam_lifecycle(
        gateway,
        generate=phases.generate or test_type == "data_only",
        load=phases.load or test_type == "load_only",
        maintenance_requested="maintenance" in (options.get("requested_phases") or []) or test_type == "maintenance",
        allow_inline_load=bool(options.get(GREYBEAM_INLINE_LOAD_OPTION)),
    )


def _refuse_unsupported_run(
    benchmark_config: BenchmarkConfig,
    database_config: Any,
    platform_adapter: Any,
    platform_config: Mapping[str, Any] | None,
) -> None:
    from benchbox.core.run_service import refuse_unsupported_run

    platform = getattr(database_config, "type", None) or getattr(platform_adapter, "platform_name", None)
    refuse_unsupported_run(
        benchmark_config.name,
        platform=platform,
        mode=getattr(database_config, "execution_mode", None),
        table_mode=(benchmark_config.options or {}).get("table_mode"),
    )
    refuse_unscannable_external_text(
        benchmark_config,
        platform,
        mode=getattr(database_config, "execution_mode", None),
        platform_config={
            **(getattr(database_config, "options", None) or {}),
            **(platform_config or {}),
            **getattr(platform_adapter, "__dict__", {}),
        },
    )
    if benchmark_config.name == "tpcdi":
        from benchbox.core.tpcdi.sources.input_layout import refuse_unused_settings

        refuse_unused_settings(compression=False, table_format=(benchmark_config.options or {}).get("table_format"))
    if benchmark_config.name != "semi_structured" or benchmark_config.test_execution_type == "data_only":
        return
    from benchbox.core.semi_structured.run_gate import semi_structured_refusal

    if reason := semi_structured_refusal(platform=platform):
        raise ValueError(reason)
    table_format = (benchmark_config.options or {}).get("table_format")
    if table_format and str(table_format).lower() != "parquet":
        raise ValueError("Semi-Structured requires the original Parquet files")


def _refuse_unsupported_request(
    benchmark: Any, benchmark_config: BenchmarkConfig, platform_name: str | None, options: dict[str, Any]
) -> None:
    from benchbox.core.run_service import refuse_unsupported_pgvector_input

    refuse_unsupported_pgvector_input(platform_name, benchmark, options, getattr(benchmark_config, "queries", None))


def _prepare_lifecycle_adapter(
    benchmark: Any,
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    platform_adapter: Any | None,
    platform_config: dict[str, Any] | None,
    platform_name: str | None,
    validation_opts: ValidationOptions,
    verbosity_settings: VerbositySettings,
    table_mode: str,
) -> tuple[BenchmarkConfig, Any | None, bool, str | None, bool]:
    needs_data = getattr(benchmark_config, "test_execution_type", "standard") != "data_only"
    adapter = platform_adapter
    is_dataframe_adapter = False
    if needs_data:
        _refuse_unsupported_request(benchmark, benchmark_config, platform_name, benchmark_config.options or {})
        adapter, is_dataframe_adapter = _configure_lifecycle_adapter(
            platform_adapter,
            database_config,
            platform_config,
            benchmark,
            benchmark_config,
            validation_opts,
            verbosity_settings,
            table_mode,
        )
    attaches_tables = (
        needs_data and table_mode == "external" and getattr(adapter, "attaches_external_tables", False) is True
    )
    dataframe = (
        is_dataframe_adapter
        or getattr(database_config, "execution_mode", None) == "dataframe"
        or str(platform_name or "").lower().endswith("-df")
    )
    named_format = (benchmark_config.options or {}).get("table_format")
    benchmark_config = with_default_table_format(
        benchmark_config,
        platform_name,
        mode="dataframe" if dataframe else "sql",
        platform_config=getattr(adapter, "__dict__", None),
    )
    if not needs_data:
        return benchmark_config, adapter, is_dataframe_adapter, None, attaches_tables
    options = benchmark_config.options or {}
    requested_format = _requested_table_format(adapter, options)
    if adapter is not None and requested_format:
        adapter.requested_table_format = requested_format
    table_format = _resolve_lifecycle_table_format(adapter, options, table_mode)
    if adapter is not None:
        adapter.load_format_defaulted = bool(table_format) and not named_format
    return benchmark_config, adapter, is_dataframe_adapter, table_format, attaches_tables


def run_benchmark_lifecycle(
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    system_profile: SystemProfile | None,
    *,
    platform_config: dict[str, Any] | None = None,
    platform_adapter: Any | None = None,
    phases: LifecyclePhases | None = None,
    validation_opts: ValidationOptions | None = None,
    output_root: str | None = None,
    benchmark_instance: Any | None = None,
    verbosity: VerbositySettings | None = None,
    monitor: PerformanceMonitor | None = None,
    enable_resource_monitoring: bool = True,
    execution_context: ExecutionContext | None = None,
) -> BenchmarkResults:
    _refuse_unsupported_run(benchmark_config, database_config, platform_adapter, platform_config)
    phases = phases or LifecyclePhases()
    validation_opts = validation_opts or ValidationOptions()
    _enforce_gateway_lifecycle(benchmark_config, database_config, platform_adapter, phases)

    monitor, resource_monitor = _setup_lifecycle_monitor(
        monitor, enable_resource_monitoring, benchmark_config, database_config
    )

    options_map = getattr(benchmark_config, "options", {}) or {}
    verbosity_settings = _resolve_verbosity_settings(verbosity, options_map)
    strict_translation = _resolve_strict_translation_mode(options_map)

    if benchmark_instance is None or get_benchmark_metadata(benchmark_config.name) is not None:
        validate_scale_factor(benchmark_config.name, benchmark_config.scale_factor)
    benchmark = benchmark_instance or get_benchmark_instance(benchmark_config, system_profile)
    if isinstance(benchmark, VerbosityMixin):
        benchmark.apply_verbosity(verbosity_settings)

    output_dir_handler = _resolve_output_dir_handler(benchmark, output_root)
    validation_records: list[tuple[str, ValidationResult]] = []

    test_type = getattr(benchmark_config, "test_execution_type", "standard")
    needs_data = test_type != "data_only"
    datagen_duration, freshly_generated, manifest_reused = 0.0, False, False
    target_platform_name = _target_platform_name(database_config, platform_adapter, platform_config)
    table_mode = str(options_map.get("table_mode", "native") or "native").lower()
    benchmark_config, adapter, is_dataframe_adapter, table_format, attaches_tables = _prepare_lifecycle_adapter(
        benchmark,
        benchmark_config,
        database_config,
        platform_adapter,
        platform_config,
        target_platform_name,
        validation_opts,
        verbosity_settings,
        table_mode,
    )
    options_map = benchmark_config.options or {}
    if (needs_data or phases.generate) and not attaches_tables:
        enter_run_phase("generate")
        datagen_duration, freshly_generated, manifest_reused = _run_data_generation_phase(
            benchmark=benchmark,
            benchmark_config=benchmark_config,
            phases=phases,
            validation_opts=validation_opts,
            output_dir_handler=_apply_requested_format(benchmark, benchmark_config, output_dir_handler, output_root),
            monitor=monitor,
            validation_records=validation_records,
            before_generate=_dataframe_generation_guard(adapter, benchmark, benchmark_config),
            platform_name=target_platform_name,
            platform_config=platform_config,
        )
    dataset_identity_established = freshly_generated or manifest_reused

    if test_type == "data_only":
        return _build_data_only_result(
            benchmark=benchmark,
            benchmark_config=benchmark_config,
            database_config=database_config,
            datagen_duration=datagen_duration,
            validation_records=validation_records,
            execution_context=execution_context,
        )

    qualification = None
    if phases.qualify:
        enter_run_phase("qualify")
        qualification = _run_qualification_phase(
            benchmark=benchmark,
            benchmark_config=benchmark_config,
            database_config=database_config,
            system_profile=system_profile,
            platform_config=platform_config,
            adapter=adapter,
            is_dataframe_adapter=is_dataframe_adapter,
            validation_opts=validation_opts,
            verbosity_settings=verbosity_settings,
            table_mode=table_mode,
        )

    load_started_at = datetime.now().astimezone()
    load_only = test_type == "load_only"
    _bind_load_file_layout(adapter, benchmark, options_map, table_format, phases.load or load_only, platform_config)

    def identity_established() -> bool:
        return dataset_identity_established and not _adapter_reused_database(adapter)

    if load_only or (phases.load and not phases.execute and adapter is not None):
        enter_run_phase("load")
        try:
            with sql_translation_context(strict=strict_translation) as translation_outcomes:
                result_obj = _run_load_only_mode(
                    benchmark=benchmark,
                    benchmark_config=benchmark_config,
                    system_profile=system_profile,
                    adapter=adapter,
                    platform_config=platform_config,
                    validation_opts=validation_opts,
                    table_mode=table_mode,
                    options=options_map,
                    verbosity_settings=verbosity_settings,
                    monitor=monitor,
                    output_root=output_root,
                    is_dataframe_adapter=is_dataframe_adapter,
                    validation_records=validation_records,
                    gather_statistics=phases.statistics,
                )
        except Exception as exc:
            if _clickhouse_load_failure_details(exc, adapter=adapter, platform_config=platform_config) is not None:
                return _build_clickhouse_load_failure_result(
                    benchmark=benchmark,
                    benchmark_config=benchmark_config,
                    database_config=database_config,
                    adapter=adapter,
                    platform_config=platform_config,
                    exc=exc,
                    execution_context=execution_context,
                )
            raise
        result_obj = _attach_qualification(result_obj, qualification, load_started_at)
        result_obj = _finalize_lifecycle_result(
            result_obj,
            validation_records,
            adapter=adapter,
            database_config=database_config,
            platform_config=platform_config,
            execution_context=execution_context,
        )
        result_obj = _attach_run_metadata(
            result_obj, benchmark, benchmark_config, translation_outcomes, strict_translation
        )
        return _attach_datagen_version(
            result_obj,
            benchmark,
            config=benchmark_config,
            platform_config=platform_config,
            dataset_identity_established=identity_established(),
        )

    if adapter is None or (not phases.execute and not phases.load):
        return _attach_qualification(
            _build_setup_only_result(
                benchmark=benchmark,
                benchmark_config=benchmark_config,
                adapter=adapter,
                database_config=database_config,
                platform_config=platform_config,
                phases=phases,
                validation_records=validation_records,
                execution_context=execution_context,
                dataset_identity_established=freshly_generated or manifest_reused,
            ),
            qualification,
            load_started_at,
        )

    run_config = _build_run_config_from_options(
        benchmark_config=benchmark_config,
        options=options_map,
        platform_config=platform_config,
        database_config=database_config,
        validation_opts=validation_opts,
        verbosity_settings=verbosity_settings,
        test_type=test_type,
        table_format=table_format,
        table_format_compression=_loaded_table_codec(
            benchmark, options_map, getattr(adapter, "platform_name", None), platform_config
        ),
        gather_statistics=phases.statistics,
    )

    if phases.execute:
        announce_generation_estimate(QUERY_GENERATION, benchmark_config.name, benchmark_config.scale_factor)

    from benchbox.core.validation import stream_checks

    data_stamp = _pre_run_data_stamp(
        benchmark,
        dataset_identity_established,
        table_format,
    )

    try:
        with (
            sql_translation_context(strict=strict_translation) as translation_outcomes,
            stream_checks.run_data_stamp_context(
                lambda: data_stamp if identity_established() else stream_checks.UNESTABLISHED_DATA_STAMP
            ),
            stream_checks.run_engine_context(getattr(adapter, "canonical_platform_type", None)),
            stream_checks.run_query_backend_context(
                resolve_bound_backend(benchmark, benchmark_config.options),
                lambda: (resolve_query_generator_provenance(benchmark) or {}).get("wrapped_queries", ()),
            ),
        ):
            result_obj = _execute_via_adapter(
                adapter=adapter,
                benchmark=benchmark,
                benchmark_config=benchmark_config,
                system_profile=system_profile,
                run_config=run_config,
                options=options_map,
                phases=phases,
                verbosity_settings=verbosity_settings,
                monitor=monitor,
                output_root=output_root,
                is_dataframe_adapter=is_dataframe_adapter,
            )
    except Exception as exc:
        if _clickhouse_load_failure_details(exc, adapter=adapter, platform_config=platform_config) is not None:
            return _build_clickhouse_load_failure_result(
                benchmark=benchmark,
                benchmark_config=benchmark_config,
                database_config=database_config,
                adapter=adapter,
                platform_config=platform_config,
                exc=exc,
                execution_context=execution_context,
            )
        raise

    result_obj = _attach_qualification(result_obj, qualification, load_started_at)
    if validation_opts.enable_postload_validation and not is_dataframe_adapter:
        postload_result = _run_postload_validation(adapter, benchmark_config, platform_config, benchmark)
        if postload_result is not None:
            validation_records.append(("post_load", postload_result))

    finalized = _finalize_lifecycle_result(
        result_obj,
        validation_records,
        adapter=adapter,
        database_config=database_config,
        platform_config=platform_config,
        monitor=monitor,
        resource_monitor=resource_monitor,
        execution_context=execution_context,
    )
    finalized = _attach_run_metadata(finalized, benchmark, benchmark_config, translation_outcomes, strict_translation)
    return _attach_datagen_version(
        finalized,
        benchmark,
        config=benchmark_config,
        platform_config=platform_config,
        dataset_identity_established=identity_established(),
    )


def _flatten_manifest_v2_entries(table_formats: Any, preferred_formats: list[str] | None = None) -> list[Any]:

    formats = getattr(table_formats, "formats", {}) or {}
    if not isinstance(formats, dict) or not formats:
        return []

    format_order: list[str] = []
    if preferred_formats:
        format_order.extend(preferred_formats)
    format_order.extend(["tbl", "csv", "parquet"])
    format_order.extend(sorted(formats.keys()))

    seen: set[str] = set()
    for format_name in format_order:
        if format_name in seen:
            continue
        seen.add(format_name)
        files = formats.get(format_name)
        if isinstance(files, list) and files:
            return files

    return []


def _read_datagen_stats_from_manifest(benchmark: Any) -> dict[str, int]:

    try:
        output_dir = getattr(benchmark, "output_dir", None)
        if output_dir is None or not hasattr(output_dir, "joinpath"):
            return {}

        manifest_path = output_dir.joinpath("_datagen_manifest.json")
        if not manifest_path.exists():
            return {}

        from benchbox.core.manifest.io import load_manifest

        manifest = load_manifest(manifest_path)
        tables = getattr(manifest, "tables", {}) or {}
        if not isinstance(tables, dict) or not tables:
            return {}
        preferred_formats = list(getattr(manifest, "format_preference", []) or [])

        tables_generated = 0
        total_rows = 0
        total_size_bytes = 0

        for table_data in tables.values():
            if isinstance(table_data, list):
                entries = table_data
            else:
                entries = _flatten_manifest_v2_entries(table_data, preferred_formats)

            if not entries:
                continue

            tables_generated += 1
            for entry in entries:
                total_rows += int(getattr(entry, "row_count", 0) or 0)
                total_size_bytes += int(getattr(entry, "size_bytes", 0) or 0)

        if tables_generated == 0:
            return {}

        return {
            "tables_generated": tables_generated,
            "total_rows": total_rows,
            "total_size_bytes": total_size_bytes,
        }
    except Exception:
        logger.debug("Failed to read datagen stats from manifest", exc_info=True)
        return {}


def _run_ensure_auxiliary_hook(benchmark: Any) -> None:
    ensure_auxiliary = getattr(benchmark, "ensure_auxiliary_data_files", None)
    if not callable(ensure_auxiliary):
        return
    try:
        ensure_auxiliary()
    except (OSError, PermissionError) as e:
        raise RuntimeError(
            f"Failed to generate auxiliary data files due to system error: {e}. "
            "Check disk space, permissions, and file system health."
        ) from e
    except ImportError as e:
        logger = logging.getLogger("benchbox.core.runner")
        logger.warning(
            f"Failed to generate auxiliary data files due to missing dependency: {e}. "
            "Some benchmark operations may not be available."
        )
    except Exception as e:
        logger = logging.getLogger("benchbox.core.runner")
        logger.warning(
            f"Failed to generate auxiliary data files: {type(e).__name__}: {e}. Some benchmark operations may fail."
        )


@contextlib.contextmanager
def _temporary_force_regenerate(benchmark: Any, enabled: bool) -> Iterator[None]:
    if not enabled:
        yield
        return
    targets: list[tuple[Any, Any]] = []
    seen: set[int] = set()
    candidates = [benchmark]
    impl = getattr(benchmark, "_impl", None)
    if impl is not None:
        candidates.append(impl)
    for obj in list(candidates):
        obj_dict = getattr(obj, "__dict__", {})
        for attr in ("data_generator", "_data_generator", "downloader", "tpch_generator", "_tpch_generator"):
            if attr in obj_dict:
                child = obj_dict[attr]
            elif hasattr(type(obj), attr):
                child = getattr(obj, attr, None)
            else:
                continue
            if child is not None:
                candidates.append(child)
    for target in candidates:
        if id(target) in seen:
            continue
        seen.add(id(target))
        if "force_regenerate" in getattr(target, "__dict__", {}) or hasattr(type(target), "force_regenerate"):
            previous = target.force_regenerate
            try:
                target.force_regenerate = True
            except (AttributeError, TypeError):
                continue
            targets.append((target, previous))
    try:
        yield
    finally:
        for target, previous in targets:
            with contextlib.suppress(AttributeError, TypeError):
                target.force_regenerate = previous


@dataclass(frozen=True)
class ReuseDecision:
    valid: bool
    reason: str
    presence: ManifestPresence = "missing"
    manifest: dict[str, Any] | None = None
    resolved_tables: dict[str, Any] | None = None
    summary: dict[str, Any] | None = None


def evaluate_dataset_reuse(
    benchmark: Any,
    config: BenchmarkConfig,
    *,
    quiet: bool = False,
    manifest: dict[str, Any] | None = None,
    platform_name: str | None = None,
    platform_config: Mapping[str, Any] | None = None,
) -> ReuseDecision:
    options = getattr(config, "options", None) or {}
    if options.get("force_regenerate"):
        return ReuseDecision(False, "regeneration requested")
    output_dir = getattr(benchmark, "output_dir", None)
    tables = getattr(benchmark, "tables", None)
    external = str(options.get("table_mode") or "native").lower() == "external"
    if tables:
        if not _table_mapping_paths_exist(tables, allow_cloud_uris=external):
            return ReuseDecision(False, "populated benchmark tables are missing or stale")
        if not output_dir:
            return ReuseDecision(True, "caller supplied tables")
    valid, manifest, presence = _validate_manifest_if_present(
        benchmark,
        config,
        quiet=quiet or bool(tables),
        manifest=manifest,
        platform_name=platform_name,
        platform_config=platform_config,
    )
    probe = SimpleNamespace(output_dir=output_dir, tables=None)
    summary = None
    if valid:
        requested_format = str(options.get("table_format") or "").lower() or None
        summary = _populate_tables_from_manifest(probe, manifest, table_format=requested_format, acquire_leases=False)
    if tables and (not valid or _normalize_table_mapping(tables) != _normalize_table_mapping(probe.tables)):
        if external:
            return ReuseDecision(True, "caller supplied external tables", presence)
        return ReuseDecision(False, "populated benchmark tables are missing or stale", presence)
    if not valid:
        reason = "manifest is missing" if presence == "missing" else "manifest is invalid or stale"
        return ReuseDecision(False, reason, presence)
    return ReuseDecision(True, "current manifest", presence, manifest, probe.tables, summary)


def _validate_load_snapshot(
    benchmark: Any,
    config: BenchmarkConfig,
    platform_name: str | None,
    platform_config: Mapping[str, Any] | None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    output_dir = benchmark.output_dir
    owner = SimpleNamespace(_impl=getattr(benchmark, "_impl", benchmark))
    if isinstance(output_dir, Path):
        selected = snapshot if snapshot is not None else read_source_manifest(output_dir)
        if not selected:
            raise RuntimeError("The dataset changed before loading. Retry with a current manifest.")
        hold_generations(owner, output_dir, selected, _requested_table_format(None, config.options or {}))
        if snapshot is not None and not hasattr(owner, "_generation_leases"):
            return snapshot
        snapshot = selected
    leases = getattr(owner, "_generation_leases", None)
    valid, validated, _ = _validate_manifest_if_present(
        benchmark, config, manifest=snapshot, platform_name=platform_name, platform_config=platform_config
    )
    if not valid or not validated or (leases is not None and read_source_manifest(output_dir) != snapshot):
        if leases is not None:
            leases.close()
        raise RuntimeError("The dataset changed before loading. Retry with a current manifest.")
    if leases is not None:
        benchmark._generation_leases = leases
    return validated


def _ensure_data_generated(
    benchmark: Any,
    config: BenchmarkConfig,
    before_generate: Callable[[], None] | None = None,
    *,
    platform_name: str | None = None,
    platform_config: Mapping[str, Any] | None = None,
) -> tuple[bool, bool]:

    options = getattr(config, "options", {}) or {}

    native_backend = resolve_bound_backend(benchmark, options).is_native
    force_regenerate_flag = bool(options.get("force_regenerate"))
    no_regenerate_flag = bool(options.get("no_regenerate"))
    output_dir = getattr(benchmark, "output_dir", None)
    validate_generation_layout(benchmark)
    recorded = (read_source_manifest(output_dir) or None) if isinstance(output_dir, Path) else None
    part_set = _guard_part_set(output_dir, force_regenerate_flag, recorded)
    if str(options.get("table_mode")).lower() == "external" and getattr(benchmark, "tables", None):
        hold_external_generations(benchmark, benchmark.tables)
    if isinstance(output_dir, Path):
        remove_superseded_tables(output_dir)

    decision = evaluate_dataset_reuse(
        benchmark,
        config,
        quiet=no_regenerate_flag or part_set,
        manifest=recorded,
        platform_name=platform_name,
        platform_config=platform_config,
    )
    populated = bool(getattr(benchmark, "tables", None))
    requested_format = _requested_table_format(None, options)
    if decision.valid:
        if isinstance(output_dir, Path) and decision.manifest:
            _validate_load_snapshot(benchmark, config, platform_name, platform_config, decision.manifest)
        if not populated and decision.resolved_tables:
            target = getattr(benchmark, "__dict__", {}).get("_impl", benchmark)
            target.tables = decision.resolved_tables
            if decision.summary:
                _emit_manifest_reuse_message(benchmark, decision.summary)
        _run_ensure_auxiliary_hook(benchmark)
        return False, decision.manifest is not None

    _forbid_regeneration(output_dir, part_set, no_regenerate_flag and not force_regenerate_flag, decision.reason)
    if populated and not force_regenerate_flag:
        emit("⚠️ Populated benchmark tables are missing or stale; regenerating benchmark data")
    elif decision.presence != "missing":
        emit("⚠️ Manifest validation failed; regenerating benchmark data")

    if before_generate is not None:
        before_generate()
    release_parquet_dataset(benchmark, output_dir)
    replaced = _replaceable_tables(output_dir)
    announce_generation_estimate(DATA_GENERATION, config.name, config.scale_factor)
    emit("Generating benchmark data...")
    _gen_start = time.monotonic()
    missing_manifest_with_files = False
    if output_dir and decision.presence == "missing":
        output_path = Path(output_dir)
        if output_path.is_dir():
            missing_manifest_with_files = any(output_path.iterdir())
    should_force_regen = (
        force_regenerate_flag or populated or decision.presence == "present" or missing_manifest_with_files
    )
    with _temporary_force_regenerate(benchmark, should_force_regen):
        benchmark.generate_data()
    if replaced:
        remove_replaced_tables(
            output_dir,
            replaced,
            load_manifest(output_dir / MANIFEST_FILENAME),
            before_unlink=getattr(getattr(benchmark, "_impl", benchmark), "verify_replaced_file", None),
        )
    generated = read_source_manifest(output_dir) if isinstance(output_dir, Path) else None
    if generated:
        hold_generations(benchmark, output_dir, generated, requested_format)
    if native_backend and config.name == "tpcdi":
        from benchbox.core.tpcdi.phases import check_staging

        check_staging(benchmark.source_staging_dir, scale_factor=config.scale_factor)
    elif native_backend:
        generated_valid, generated, _ = _validate_manifest_if_present(
            benchmark, config, manifest=generated, platform_name=platform_name, platform_config=platform_config
        )
        if not generated_valid:
            raise RuntimeError("Native data generation produced a missing or stale manifest")
    if requested_format and generated:
        _populate_tables_from_manifest(benchmark, generated, table_format=requested_format, acquire_leases=False)
    emit(f"✅ Data generation completed in {time.monotonic() - _gen_start:.2f}s")
    return True, False


def _replaceable_tables(output_dir: Any) -> dict[str, set[str]]:
    if not isinstance(output_dir, Path):
        return {}
    try:
        manifest = load_manifest(output_dir / MANIFEST_FILENAME)
    except (OSError, ValueError):
        manifest = None
    owned = owned_table_paths(output_dir, manifest)
    refuse_unowned_files(output_dir, owned, owned)
    if not any(owned.values()):
        return {}
    record_replaceable_files(output_dir, owned)
    return owned


def _guard_part_set(output_dir: Any, force_regenerate: bool, manifest: dict[str, Any] | None = None) -> bool:
    if not (isinstance(output_dir, Path) and verified_part_set_in(output_dir, manifest=manifest)):
        return False
    if force_regenerate:
        refuse_part_set_rewrite(output_dir, ["--force was requested"])
    return True


def _forbid_regeneration(output_dir: Any, part_set: bool, no_regenerate: bool, reason: str) -> None:
    if part_set:
        refuse_part_set_rewrite(output_dir, [reason])
    if no_regenerate:
        raise RuntimeError(f"no_regenerate is set but {reason}")


def _table_mapping_paths_exist(value: Any, *, allow_cloud_uris: bool = False) -> bool:
    if isinstance(value, Mapping):
        return bool(value) and all(
            _table_mapping_paths_exist(child, allow_cloud_uris=allow_cloud_uris) for child in value.values()
        )
    if isinstance(value, (list, tuple, set)):
        return bool(value) and all(
            _table_mapping_paths_exist(child, allow_cloud_uris=allow_cloud_uris) for child in value
        )
    if isinstance(value, (str, Path)):
        if allow_cloud_uris and is_cloud_path(value):
            return True
        return Path(value).exists()
    exists = getattr(value, "exists", None)
    return bool(exists and exists()) if callable(exists) else False


def _normalize_table_mapping(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _normalize_table_mapping(child) for key, child in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        normalized = [_normalize_table_mapping(child) for child in value]
        return normalized[0] if len(normalized) == 1 else normalized
    if isinstance(value, set):
        normalized = sorted(_normalize_table_mapping(child) for child in value)
        return normalized[0] if len(normalized) == 1 else normalized
    return str(value)


def _populate_tables_from_manifest(
    benchmark: Any, manifest: dict | None = None, *, table_format: str | None = None, acquire_leases: bool = True
) -> dict[str, Any] | None:
    try:
        from benchbox.utils.datagen_manifest import get_table_files

        output_dir = getattr(benchmark, "output_dir", None)
        if not output_dir:
            return None
        manifest_data = _load_manifest_data(output_dir, manifest)
        if manifest_data is None:
            return None
    except Exception:
        return None
    if acquire_leases and isinstance(output_dir, Path):
        hold_generations(benchmark, output_dir, manifest_data, table_format)
    try:
        tbl_map: dict[str, Any] = {}
        total_files = 0
        for table in (manifest_data.get("tables") or {}).keys():
            data = manifest_data["tables"][table]
            formats = data.get("formats") or {} if isinstance(data, dict) else {}
            wanted = table_format or next((name for name in formats if name in DELIMITED_FORMATS), None)
            entries = get_table_files(manifest_data, table, wanted) or get_table_files(manifest_data, table)
            if not entries:
                continue
            total_files += len(entries)
            paths = _resolve_manifest_entry_paths(output_dir, table, entries)
            if not paths:
                continue
            tbl_map[table] = paths if len(paths) > 1 else paths[0]
    except Exception:
        return None
    if tbl_map:
        benchmark.tables = tbl_map
    return {
        "table_count": len(tbl_map),
        "file_count": total_files,
        "created_at": manifest_data.get("created_at"),
    }


def _load_manifest_data(output_dir: Any, manifest: dict | None) -> dict | None:
    if manifest is not None:
        return manifest
    manifest_path = output_dir.joinpath("_datagen_manifest.json")
    if not hasattr(manifest_path, "exists") or not manifest_path.exists():
        return None
    return load_manifest(manifest_path)


def _resolve_manifest_entry_paths(output_dir: Any, table: str, entries: list[dict[str, Any]]) -> list[Any]:
    from pathlib import Path

    paths = []
    for entry in entries:
        rel_path = entry.get("path")
        if not rel_path:
            continue
        full_path = output_dir.joinpath(rel_path)
        if isinstance(full_path, Path) and full_path.is_dir() and not entry.get("is_directory", False):
            logger.warning(
                "Manifest entry for table '%s' path '%s' is a directory but not marked as is_directory.",
                table,
                rel_path,
            )
        paths.append(full_path)
    return paths


def _emit_manifest_reuse_message(benchmark: Any, summary: dict[str, Any]) -> None:

    created_at = summary.get("created_at")
    table_count = summary.get("table_count", 0)
    file_count = summary.get("file_count", 0)
    timestamp = f"created {created_at}" if created_at else "existing manifest"
    table_label = "table" if table_count == 1 else "tables"
    file_label = "file" if file_count == 1 else "files"
    emit(f"🔄 Reusing benchmark data ({timestamp}; {table_count} {table_label}, {file_count} {file_label})")


def _validate_manifest_entry(entry: dict, output_dir: Any, table_name: str) -> bool:
    from pathlib import Path

    from benchbox.utils.datagen_manifest import recorded_size

    rel = entry.get("path")
    size = int(entry.get("size_bytes", -1))
    if rel is None or size < 0:
        return False
    fp = output_dir.joinpath(rel)
    if not hasattr(fp, "exists") or not fp.exists():
        return False
    if isinstance(fp, Path):
        if fp.is_dir() and not entry.get("is_directory", False):
            logger.warning(
                "Manifest entry for table '%s' path '%s' is a directory "
                "but not marked as is_directory. Manifest invalid.",
                table_name,
                rel,
            )
            return False
        return recorded_size(fp, entry) == size
    if hasattr(fp, "is_dir") and fp.is_dir():
        logger.warning("Cloud path %s is a directory; size check may be inaccurate", rel)
    if not hasattr(fp, "stat") or fp.stat().st_size != size:
        return False
    return True


def _collect_all_entries(table_data: Any) -> list[dict]:
    if not isinstance(table_data, dict):
        return []
    formats_dict = table_data.get("formats", {})
    if not isinstance(formats_dict, dict):
        return []
    out: list[dict] = []
    for fmt_entries in formats_dict.values():
        if isinstance(fmt_entries, list):
            out.extend(fmt_entries)
    return out


def _check_table_directory_collisions(output_dir: Any, tables: dict) -> bool:
    from pathlib import Path

    if isinstance(output_dir, CloudStagingPath):
        local_output_dir = Path(str(output_dir))
    elif isinstance(output_dir, Path):
        local_output_dir = output_dir
    else:
        return False
    for table_name, table_data in tables.items():
        table_dir = local_output_dir / table_name
        if not table_dir.is_dir():
            continue
        all_entries = _collect_all_entries(table_data)
        recorded_prefix = f"{table_name}/"
        if not any(
            str(e.get("path", "")).rstrip("/") == table_name or str(e.get("path", "")).startswith(recorded_prefix)
            for e in all_entries
        ) and not deferred_converted_table(table_dir):
            logger.warning(
                "Datagen cache rejected: directory '%s/' collides with table "
                "name but is not recorded in manifest. Regenerating.",
                table_name,
            )
            return True
    return False


_COMPRESSION_TRACKED_BENCHMARKS = frozenset(
    {
        "tpch",
        "tpcds",
        "datavault",
        "write_primitives",
        "transaction_primitives",
        "ssb",
        "tpch_skew",
        "h2odb",
        "vector_search",
        *NATIVE_SYNTHETIC_BENCHMARKS,
    }
)


def _manifest_matches_effective_configuration(
    benchmark: Any, config: BenchmarkConfig, manifest: dict[str, Any]
) -> bool:
    if not _manifest_identity_matches(benchmark, manifest):
        return False
    manifest_benchmark = manifest["benchmark"].lower()
    if manifest_benchmark not in _COMPRESSION_TRACKED_BENCHMARKS:
        return True
    if not {"tbl", "dat"}.intersection(manifest.get("formats") or manifest.get("format_preference") or ("tbl",)):
        return True

    from benchbox.utils.datagen_manifest import manifest_matches_compression, resolve_compression_metadata

    implementation = getattr(benchmark, "_impl", benchmark)
    generator = (
        implementation.etl_transformer
        if manifest_benchmark == "datavault"
        else getattr(implementation, "data_generator", None)
    )
    if generator is not None:
        expected_compression = resolve_compression_metadata(generator)
    else:
        enabled = getattr(config, "compress_data", False)
        expected_compression = {
            "enabled": enabled,
            "type": config.compression_type if enabled else None,
            "level": config.compression_level if enabled else None,
        }
    return manifest_matches_compression(manifest, expected_compression)


def _recorded_selection_is_configured(benchmark: Any, manifest: Mapping[str, Any]) -> bool:
    selection = manifest.get("native_table_selection")
    if not selection:
        return True
    implementation = getattr(benchmark, "_impl", benchmark)
    configured = getattr(implementation, "_get_active_tables", None)
    return callable(configured) and set(selection) == set(configured())


def _absent_requested_tables(benchmark: Any, manifest: Mapping[str, Any], selected: Any = None) -> list[str]:
    if str(manifest.get("benchmark", "")).lower() == "tpcdi":
        return []
    implementation = getattr(benchmark, "_impl", benchmark)
    configured = getattr(implementation, "_get_active_tables", None)
    if isinstance(selected, Mapping) and selected:
        requested = selected
    elif callable(configured):
        requested = configured()
    elif getattr(benchmark, "get_data_source_benchmark", lambda: None)() == "tpch":
        requested = [table.name for table in TPCH_TABLES]
    else:
        requested = expected_table_names(benchmark) or []
    present = {str(name).lower() for name in manifest.get("tables") or {}}
    return sorted({str(name).lower() for name in requested} - present)


def _validate_manifest_if_present(
    benchmark: Any,
    config: BenchmarkConfig,
    *,
    quiet: bool = False,
    platform_name: str | None = None,
    platform_config: Mapping[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
) -> tuple[bool, dict | None, ManifestPresence]:
    try:
        output_dir = getattr(benchmark, "output_dir", None)
        if not output_dir:
            return False, None, "missing"
        manifest_path = output_dir.joinpath("_datagen_manifest.json")
        manifest_found = bool(hasattr(manifest_path, "exists") and manifest_path.exists())
        if not manifest_found:
            return False, None, "missing"
        if generation_in_progress(output_dir):
            logger.warning(
                "Data generation did not finish (%s is present); regenerating", GENERATION_IN_PROGRESS_MARKER
            )
            if not quiet:
                emit("\u26a0\ufe0f Cached data is from a generation that did not finish; regenerating")
            return False, None, "present"
        if manifest is None:
            manifest = load_manifest(manifest_path)

        manifest_benchmark = str(manifest.get("benchmark", "")).lower()
        allowed_names = _resolve_manifest_allowed_names(benchmark, config)
        if manifest_benchmark not in allowed_names:
            return False, None, "foreign"

        if float(manifest.get("scale_factor", -1)) != float(config.scale_factor):
            return False, None, "foreign"

        if not _recorded_selection_is_configured(benchmark, manifest):
            logger.warning("Cached data holds only the tables %s; regenerating", manifest["native_table_selection"])
            return False, None, "present"
        external = str((config.options or {}).get("table_mode") or "").lower() == "external"
        selected = getattr(benchmark, "tables", None) if external else None
        if absent := _absent_requested_tables(benchmark, manifest, selected):
            logger.warning("Cached data lacks the tables %s; regenerating", absent)
            return False, None, "present"

        from benchbox.utils.datagen_version import describe_datagen_staleness

        config_options = getattr(config, "options", None) or {}
        bound_backend = resolve_bound_backend(benchmark, config_options)
        cached_fallback = not config_options.get("datagen_backend_explicit") and holds_synthetic_fallback(manifest)
        probe = SimpleNamespace(output_dir=output_dir, tables=None)
        requested_format = str(config_options.get("table_format") or "").lower() or None
        _populate_tables_from_manifest(probe, manifest, table_format=requested_format, acquire_leases=False)
        source = _resolve_loader_source(probe, output_dir, config_options, platform_name, platform_config, manifest)
        expected_table_format = _resolve_effective_table_format(config_options, source)
        reason = describe_datagen_staleness(
            manifest,
            benchmark=manifest_benchmark,
            expected_backend=NATIVE_BACKEND_NAME if cached_fallback else bound_backend.name,
            expected_table_format=expected_table_format,
        ) or _cached_format_unusable(manifest, config_options)
        if reason is not None:
            logger.warning("Datagen manifest is stale (%s); regenerating benchmark data", reason)
            if not quiet:
                emit(f"\u26a0\ufe0f Cached data is stale ({reason}); regenerating (as if --force datagen)")
            return False, None, "present"

        if not _manifest_matches_effective_configuration(benchmark, config, manifest):
            logger.warning("Datagen manifest does not match the benchmark's effective configuration; regenerating")
            if not quiet:
                emit("Cached data configuration differs from this benchmark; regenerating (as if --force datagen)")
            return False, None, "present"

        if not _loaded_entries_valid(manifest, output_dir, source, requested_format):
            return False, None, "present"
        if _check_table_directory_collisions(output_dir, manifest.get("tables") or {}):
            return False, None, "present"

        if cached_fallback:
            settle_source_binding(getattr(benchmark, "_impl", benchmark), synthetic=True)

        return True, manifest, "present"
    except Exception:
        return False, None, "present" if locals().get("manifest_found") else "missing"
