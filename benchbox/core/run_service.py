from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from benchbox.core.config import BenchmarkConfig, RunConfig
from benchbox.core.config_utils import load_config_file
from benchbox.core.constants import (
    GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
    GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
    NO_COMPRESSION_ENV_VAR,
    QUERY_PHASES,
)
from benchbox.core.results.subscale_policy import normalize_tpc_benchmark_id
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE

TPC_ALLOWED_SCALE_FACTORS: frozenset[int | float] = frozenset({1, 10, 30, 100, 300, 1000, 3000, 10000, 30000, 100000})


class RunRefusedError(RuntimeError):
    pass


def require_vector_search_route(
    platform: str, mode: str | None = None, *, table_mode: str | None = None
) -> VectorSearchAdmission:
    from benchbox.sql_compat.rules.benchmark_gate.vector_search_gate import vector_search_admission

    admission = vector_search_admission(platform, mode, table_mode=table_mode)
    if not admission.executable:
        raise RunRefusedError(f"vector_search is unavailable on {admission.platform}: {admission.reason}")
    return admission


_DECIMAL_TYPE = re.compile(r"\b(?:DECIMAL|NUMERIC|MONEY|NUMBER)\b", re.I)


def _schema_declares_decimals(schema: Any) -> bool:
    from benchbox.core.dataframe.schema_utils import column_sql_type, iter_schema_columns

    if isinstance(schema, str):
        return bool(_DECIMAL_TYPE.search(schema))
    tables = schema.values() if isinstance(schema, Mapping) else schema
    return any(
        _DECIMAL_TYPE.match(column_sql_type(column)) for table in tables for column in iter_schema_columns(table)
    )


@cache
def _registered_decimal_schema(key: str) -> bool:
    from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids

    benchmark_id = next((name for name in list_benchmark_ids() if normalize_tpc_benchmark_id(name) == key), None)
    if benchmark_id is None:
        return False
    if benchmark_id == "tpcdi":
        from benchbox.core.tpcdi.schema import TABLES

        return _schema_declares_decimals(TABLES)
    return _schema_declares_decimals(get_benchmark_class(benchmark_id)(output_dir=Path.cwd()).get_schema())


def decimal_refusal(platform: str | None, benchmark: Any) -> str | None:
    selector = str(platform or "").lower().removesuffix("-df")
    if selector not in {"sqlite", "sqlite3", "cudf"}:
        return None
    if callable(getattr(benchmark, "get_schema", None)):
        declares = _schema_declares_decimals(benchmark.get_schema())
    else:
        declares = _registered_decimal_schema(normalize_tpc_benchmark_id(benchmark))
    if not declares:
        return None
    reason = (
        "SQLite has no exact decimal type" if selector != "cudf" else "cuDF has no verified exact decimal arithmetic"
    )
    return f"{reason} for DECIMAL columns. Use DuckDB instead (--platform duckdb)."


def refuse_unsupported_run(
    benchmark_id: object,
    *,
    platform: str | None = None,
    phases: str | Iterable[str] | None = None,
    iterations: int | None = None,
    official: bool = False,
    mode: str | None = None,
    table_mode: str | None = None,
) -> None:
    key = normalize_tpc_benchmark_id(benchmark_id)
    if key == "vectorsearch" and platform:
        require_vector_search_route(platform, mode, table_mode=table_mode)
    message = None
    if key == "tpcdi":
        from benchbox.core.tpcdi.run_gate import tpcdi_refusal

        message = tpcdi_refusal(platform=platform, phases=phases, iterations=iterations, official=official, mode=mode)
    reason = decimal_refusal(platform, benchmark_id) or message
    if reason:
        raise RunRefusedError(reason)


_INEXACT_DECIMAL_DATAFRAMES = {"polars": "Polars", "pandas": "Pandas"}


def refuse_organized_parquet(
    platform: object, benchmark: Any, data_paths: Iterable[object] = (), *, requested_format: str | None = None
) -> None:
    from benchbox.core.benchmark_registry import get_benchmark_id_for_class_name

    label = _INEXACT_DECIMAL_DATAFRAMES.get(str(platform or "").lower().removesuffix("-df"))
    if label is None:
        return
    if get_benchmark_id_for_class_name(type(benchmark).__name__.removesuffix("Benchmark")) == "tpcdi":
        return
    organized = _organization_requested(benchmark)
    if not organized and str(requested_format or "").lower() == "parquet" and _declares_decimals(benchmark):
        raise RunRefusedError(
            f"{label} DataFrame cannot run with --table-format parquet on this dataset: exact decimal arithmetic "
            "is not supported yet on this platform. Omit --table-format parquet or use a SQL platform."
        )
    plain_parquet = str(getattr(getattr(benchmark, "_impl", benchmark), "output_format", "")).lower() == "parquet"
    if (organized and _declares_decimals(benchmark)) or (
        (organized or not plain_parquet) and _holds_decimal_parquet(data_paths)
    ):
        raise RunRefusedError(
            f"{label} DataFrame cannot run on sorted or organized Parquet data: exact decimal arithmetic is not "
            "supported yet on this platform. Run without the layout option (--presort, --file-layout, or sort, "
            "cluster and partition keys in a tuning file), or use a SQL platform. If Parquet files from an earlier "
            "run are still in the data folder, add --force datagen to regenerate them."
        )


def refuse_unsupported_pgvector_input(
    platform: str | None, benchmark: Any, options: Mapping[str, Any], queries: Sequence[str] | None
) -> None:
    from benchbox.core.benchmark_registry import get_benchmark_id_for_class_name
    from benchbox.core.vector_search.pgvector import pgvector_refusal
    from benchbox.sql_compat.rules.benchmark_gate.vector_search_gate import vector_search_admission

    if platform is None or get_benchmark_id_for_class_name(type(benchmark).__name__) != "vector_search":
        return
    if vector_search_admission(platform, "sql").platform != "postgresql":
        return
    message = pgvector_refusal(
        getattr(benchmark, "_impl", benchmark).dimensions,
        only_indexed={str(query).upper().removeprefix("Q") for query in queries or ()} == {"5"},
        parquet=bool(options.get("table_format")) or _organization_requested(benchmark),
    )
    if message is not None:
        raise RunRefusedError(message)


def _declares_decimals(benchmark: Any) -> bool:
    return _schema_declares_decimals(benchmark.get_schema())


def _organization_requested(benchmark: Any) -> bool:
    from benchbox.core.data_organization.config import DataOrganizationConfig
    from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV, native_organization_configs

    def ordered(config: Any) -> bool:
        if isinstance(config, dict):
            config = DataOrganizationConfig.from_dict(config)
        return config is not None and config.has_sorting

    for target in (benchmark, getattr(benchmark, "_impl", None)):
        if ordered(getattr(target, "__dict__", {}).get("_data_organization")):
            return True
        if any(ordered(config) for config in native_organization_configs(target)):
            return True
    if payload := os.getenv(DATA_ORGANIZATION_ENV):
        import json

        return ordered(json.loads(payload))
    return False


def _holds_decimal_parquet(data_paths: Iterable[object]) -> bool:
    import pyarrow as pa
    import pyarrow.parquet as pq

    for entry in data_paths:
        for path in map(Path, entry if isinstance(entry, list) else [entry]):
            files = path.rglob("*.parquet") if path.is_dir() else [path] if path.suffix == ".parquet" else []
            first = next((file for file in files if file.is_file()), None)
            if first is not None and any(pa.types.is_decimal(field.type) for field in pq.read_schema(first)):
                return True
    return False


def official_scale_points(benchmark_id: str | None) -> frozenset[int | float]:
    if benchmark_id == "tpch":
        from benchbox.core.tpch.compliance import OFFICIAL_SCALE_POINTS as tpch_points

        return tpch_points
    if benchmark_id == "tpcds":
        from benchbox.core.tpcds.compliance import OFFICIAL_SCALE_POINTS as tpcds_points

        return tpcds_points
    return TPC_ALLOWED_SCALE_FACTORS


def begin_run() -> None:
    from benchbox.core.option_notices import begin_run as reset_option_notices

    reset_option_notices()


def validate_tpc_scale_factor(scale: float) -> None:
    if scale not in TPC_ALLOWED_SCALE_FACTORS:
        raise ValueError(
            f"Scale factor {scale} is not a TPC-specified scale factor. Allowed: {sorted(TPC_ALLOWED_SCALE_FACTORS)}"
        )


def validate_stream_count(
    streams: int | None,
    phases: str | None = None,
    *,
    benchmark: str | None = None,
    scale_factor: float | None = None,
) -> None:
    phase_set: set[str] = set()
    if phases:
        phase_set = {p.strip().lower() for p in phases.split(",")}

    if "throughput" in phase_set and streams is None:
        raise ValueError("--streams is required for throughput test")
    if streams is not None and streams < 2 and "throughput" in phase_set:
        raise ValueError(f"--streams must be >= 2 (TPC throughput minimum); got: {streams}")
    if streams is not None and "throughput" in phase_set and benchmark and scale_factor is not None:
        minimum = min_streams_for_scale(benchmark, scale_factor)
        if minimum is not None and streams < minimum:
            raise ValueError(
                f"--streams must be >= {minimum} for {benchmark.upper()} scale factor {scale_factor:g} "
                f"(TPC throughput minimum); got: {streams}"
            )


def reject_unsupported_dataframe_benchmark(
    execution_mode: str | None, phases_to_run: list[str] | None, benchmark: str | None
) -> None:
    if execution_mode != "dataframe" or not phases_to_run or "throughput" not in phases_to_run:
        return
    if benchmark is not None and benchmark.lower() != "tpch":
        raise ValueError(
            f"The DataFrame throughput phase is implemented for TPC-H only; {benchmark} has no DataFrame "
            "stream runner. Use --phases power, or run the throughput phase on a SQL platform."
        )


def reject_unqualifiable_dataframe_official_run(
    execution_mode: str | None, benchmark: str | None, official: bool, phases_to_run: list[str] | None
) -> None:
    if (
        execution_mode == "dataframe"
        and official_run_needs_qualification(benchmark, official, phases_to_run)
        and (benchmark or "").lower() != "tpch"
    ):
        raise ValueError(
            f"An official {benchmark} run needs a passing qualification receipt, and the qualify phase on a "
            "DataFrame platform is defined for TPC-H only. Run it on a SQL platform."
        )


def reject_unsupported_dataframe_phases(
    execution_mode: str | None, phases_to_run: list[str] | None, adapter: Any = None
) -> None:
    if execution_mode != "dataframe" or not phases_to_run or "throughput" not in phases_to_run:
        return
    if getattr(adapter, "supports_dataframe_throughput", False) is True:
        return
    platform_name = getattr(adapter, "platform_name", None) or "this DataFrame platform"
    raise ValueError(
        f"The throughput phase is not supported by {platform_name} in DataFrame mode. It declares no "
        "concurrent query-stream support, so a throughput request would only repeat the power-test "
        "iterations under a throughput label and ignore --streams. Use --phases power for "
        "this platform, or run the throughput phase on a SQL platform or on a DataFrame platform "
        "that supports it (polars-df, datafusion-df)."
    )


from benchbox.core.exceptions import RunTimeoutError
from benchbox.core.execution_engine import reject_engine_bypassing_benchmark
from benchbox.core.platform_manifest import DEFAULT_EXECUTION_ENGINE
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.driver_metadata import apply_driver_metadata
from benchbox.core.runner.runner import (
    LifecyclePhases,
    ValidationOptions,
    run_benchmark_lifecycle,
)
from benchbox.core.schemas import reject_single_stream_throughput
from benchbox.core.tpc_spec import (
    min_streams_for_scale,
    official_run_needs_qualification,
    refresh_functions_enabled,
    require_full_spec,
    with_official_power_options,
)
from benchbox.utils.compression import CompressionManager
from benchbox.utils.disk_guard import ensure_run_output_space
from benchbox.utils.run_deadline import (
    RUN_TIMEOUT_OPTION_KEY,
    TIMED_OUT_VALIDATION_STATUS,
    RunDeadline,
    active_run_deadline,
    current_run_deadline,
    mark_timed_out,
    register_remote_cleanup,
    timeout_details,
    validate_timeout_seconds,
)
from benchbox.utils.toggles import is_probe_requested

if TYPE_CHECKING:
    from benchbox.core.results.models import BenchmarkResults
    from benchbox.core.schemas import ExecutionContext
    from benchbox.sql_compat.rules.benchmark_gate.vector_search_gate import VectorSearchAdmission

_logger = logging.getLogger(__name__)


class VerbosityLike(Protocol):
    @property
    def verbose(self) -> bool: ...

    @property
    def level(self) -> int: ...

    @property
    def verbose_enabled(self) -> bool: ...

    @property
    def very_verbose(self) -> bool: ...

    @property
    def quiet(self) -> bool: ...


@dataclass(frozen=True)
class SilentVerbosity:
    verbose: bool = False
    level: int = 0
    verbose_enabled: bool = False
    very_verbose: bool = False
    quiet: bool = True


@dataclass(frozen=True)
class UnsupportedExecutionMode:
    platform: str
    mode: str
    supported: tuple[str, ...]


def resolve_run_config(
    config: BenchmarkConfig,
    *,
    database_path: str | Path,
    verbosity: VerbosityLike,
) -> RunConfig:
    options = config.options or {}
    iterations = int(
        options.get("power_iterations", GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS)
        or GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS
    )
    warmups_raw = options.get("power_warmup_iterations")
    warmups = GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS if warmups_raw is None else int(warmups_raw)
    fail_fast = bool(options.get("power_fail_fast", False))

    return RunConfig(
        query_subset=config.queries,
        concurrent_streams=config.concurrency,
        test_execution_type=getattr(config, "test_execution_type", "standard"),
        scale_factor=config.scale_factor,
        capture_plans=config.capture_plans,
        analyze_plans=getattr(config, "analyze_plans", None),
        strict_plan_capture=config.strict_plan_capture,
        plan_capture_scope=getattr(config, "plan_capture_scope", None),
        seed=int(options.get("seed")) if options.get("seed") is not None else None,
        official=getattr(config, "official", False),
        connection={"database_path": str(database_path)},
        verbose=verbosity.verbose,
        verbose_level=verbosity.level,
        verbose_enabled=verbosity.verbose_enabled,
        very_verbose=verbosity.very_verbose,
        quiet=verbosity.quiet,
        iterations=max(1, iterations),
        warm_up_iterations=max(0, warmups),
        power_fail_fast=fail_fast,
        stream_timeout_seconds=options.get("stream_timeout_seconds"),
        stream_timeout_source=options.get("stream_timeout_source"),
        cancel_on_timeout=bool(options.get("cancel_on_timeout", False)),
        client_region=getattr(config, "client_region", None) or options.get("client_region"),
        client_cloud=getattr(config, "client_cloud", None) or options.get("client_cloud"),
        link_probe=is_probe_requested(getattr(config, "link_probe", None)),
    )


class AdapterFactory(Protocol):
    def __call__(
        self,
        *,
        execution_mode: str | None,
        output_root: Any,
        phases: LifecyclePhases,
    ) -> Any | None: ...


def resolve_lifecycle_phases(phases_to_run: list[str] | None) -> LifecyclePhases:
    if not phases_to_run:
        return LifecyclePhases(generate=True, load=True, execute=True)

    return LifecyclePhases(
        generate="generate" in phases_to_run,
        load="load" in phases_to_run,
        execute=any(phase in phases_to_run for phase in ("warmup", *QUERY_PHASES)),
        statistics="statistics" in phases_to_run,
        qualify="qualify" in phases_to_run,
    )


def resolve_validation_options(options: Mapping[str, Any] | None) -> ValidationOptions:
    opts = options or {}
    return ValidationOptions(
        enable_preflight_validation=bool(opts.get("enable_preflight_validation")),
        enable_postgen_manifest_validation=bool(opts.get("enable_postgen_manifest_validation", False)),
        enable_postload_validation=bool(opts.get("enable_postload_validation", False)),
    )


def resolve_execution_mode(database_config: Any) -> str | None:
    if database_config is None:
        return None

    execution_mode = getattr(database_config, "execution_mode", None)
    if execution_mode is not None:
        return execution_mode

    execution_mode = PlatformRegistry.get_default_mode(database_config.type)
    if is_dataframe_execution(database_config):
        execution_mode = "dataframe"
    return execution_mode


def is_dataframe_execution(database_config: Any) -> bool:
    if database_config is None:
        return False

    platform_type = getattr(database_config, "type", "")
    explicit_mode = getattr(database_config, "mode", None)
    if explicit_mode is not None:
        return explicit_mode == "dataframe"

    platform_lower = platform_type.lower()
    if ":" in platform_lower:
        platform_lower = platform_lower.rsplit(":", 1)[0]
    if platform_lower.endswith("-df"):
        return True
    return PlatformRegistry.get_default_mode(platform_lower) == "dataframe"


def get_execution_mode(database_config: Any) -> str:
    return "dataframe" if is_dataframe_execution(database_config) else "sql"


def stamp_requested_phases(config: BenchmarkConfig, phases_to_run: list[str] | None) -> None:
    if not phases_to_run:
        return
    options = dict(getattr(config, "options", {}) or {})
    options["requested_phases"] = list(phases_to_run)
    config.options = options


def build_unfinished_result(
    config: BenchmarkConfig,
    *,
    platform: str,
    validation_status: str,
    validation_details: dict[str, Any],
    query_results: list[dict[str, Any]] | None = None,
) -> BenchmarkResults:
    import uuid
    from datetime import datetime

    from benchbox.core.results.models import BenchmarkResults, ExecutionPhases, SetupPhase

    rows = list(query_results or [])
    successful = len([row for row in rows if row.get("status") == "SUCCESS"])
    return BenchmarkResults(
        benchmark_name=getattr(config, "display_name", config.name.upper()),
        platform=platform,
        scale_factor=config.scale_factor,
        execution_id=uuid.uuid4().hex[:8],
        timestamp=datetime.now(),
        duration_seconds=0.0,
        total_queries=len(rows),
        successful_queries=successful,
        failed_queries=len(rows) - successful,
        total_execution_time=0.0,
        average_query_time=0.0,
        query_results=rows,
        query_definitions={},
        execution_phases=ExecutionPhases(setup=SetupPhase()),
        validation_status=validation_status,
        validation_details=validation_details,
        data_loading_time=0.0,
        schema_creation_time=0.0,
        total_rows_loaded=0,
        data_size_mb=0.0,
        table_statistics={},
    )


def build_timed_out_result(config: BenchmarkConfig, database_config: Any, deadline: RunDeadline) -> BenchmarkResults:
    result = build_unfinished_result(
        config,
        platform=str(getattr(database_config, "type", None) or "unknown"),
        validation_status=TIMED_OUT_VALIDATION_STATUS,
        validation_details={"timeout": timeout_details(deadline)},
        query_results=deadline.partial_query_results,
    )
    if deadline.stamp_partial_result is not None:
        deadline.stamp_partial_result(result)
    return result


def execute_run(
    *,
    config: BenchmarkConfig,
    benchmark_instance: Any,
    database_config: Any,
    system_profile: Any,
    platform_config: Mapping[str, Any] | None,
    output_root: Any,
    phases_to_run: list[str] | None,
    adapter_factory: AdapterFactory,
    verbosity: VerbosityLike,
    monitor: Any = None,
    execution_context: ExecutionContext | None = None,
) -> BenchmarkResults:
    refuse_unsupported_run(
        config.name,
        platform=getattr(database_config, "type", None),
        phases=phases_to_run,
        mode=getattr(database_config, "execution_mode", None),
        table_mode=(config.options or {}).get("table_mode"),
    )
    run = partial(
        _execute_run,
        config=config,
        benchmark_instance=benchmark_instance,
        database_config=database_config,
        system_profile=system_profile,
        platform_config=platform_config,
        output_root=output_root,
        phases_to_run=phases_to_run,
        adapter_factory=adapter_factory,
        verbosity=verbosity,
        monitor=monitor,
        execution_context=execution_context,
    )
    deadline = current_run_deadline()
    if deadline is None:
        timeout_seconds = validate_timeout_seconds((getattr(config, "options", None) or {}).get(RUN_TIMEOUT_OPTION_KEY))
        if timeout_seconds is None:
            return run()
        deadline = RunDeadline(timeout_seconds)

    with active_run_deadline(deadline):
        try:
            try:
                result = run()
            except RunTimeoutError:
                result = build_timed_out_result(config, database_config, deadline)
            deadline.record_overrun()
        finally:
            if deadline.timeout is not None or deadline.expired:
                for error in deadline.cancel_remote_work():
                    _logger.warning(f"Remote cleanup failed: {error}")
    if deadline.timeout is not None:
        mark_timed_out(result, deadline)
    return result


def _execute_run(
    *,
    config: BenchmarkConfig,
    benchmark_instance: Any,
    database_config: Any,
    system_profile: Any,
    platform_config: Mapping[str, Any] | None,
    output_root: Any,
    phases_to_run: list[str] | None,
    adapter_factory: AdapterFactory,
    verbosity: VerbosityLike,
    monitor: Any = None,
    execution_context: ExecutionContext | None = None,
) -> BenchmarkResults:
    reject_single_stream_throughput(getattr(config, "concurrency", None), phases_to_run)
    if getattr(config, "official", False):
        config_options = getattr(config, "options", None) or {}
        if phases_to_run is None or set(QUERY_PHASES).intersection(phases_to_run):
            require_full_spec(
                config.name,
                config.scale_factor,
                seed=config_options.get("seed"),
                phases=phases_to_run,
                streams=getattr(config, "concurrency", None),
                query_subset=getattr(config, "queries", None),
                refresh_functions=refresh_functions_enabled(config_options, benchmark_instance),
                power_options=config_options,
            )
            config.options = with_official_power_options(config.name, config_options)
    stamp_requested_phases(config, phases_to_run)

    phases = resolve_lifecycle_phases(phases_to_run)
    phases.qualify = phases.qualify or official_run_needs_qualification(
        config.name, getattr(config, "official", False), phases_to_run
    )
    validation = resolve_validation_options(getattr(config, "options", None))
    execution_mode = resolve_execution_mode(database_config)
    reject_unsupported_dataframe_benchmark(execution_mode, phases_to_run, config.name)
    reject_unqualifiable_dataframe_official_run(
        execution_mode, config.name, getattr(config, "official", False), phases_to_run
    )
    ensure_run_output_space(output_root)

    adapter = adapter_factory(execution_mode=execution_mode, output_root=output_root, phases=phases)
    cleanup = getattr(adapter, "cancel_remote_work", None)
    if callable(cleanup):
        register_remote_cleanup(adapter, cleanup, type(adapter).__name__)
    reject_unsupported_dataframe_phases(execution_mode, phases_to_run, adapter)
    try:
        if execution_mode == "dataframe" and adapter is not None:
            reject_engine_bypassing_benchmark(
                benchmark_instance,
                config.name,
                database_config.type,
                getattr(adapter, "requested_execution_engine", DEFAULT_EXECUTION_ENGINE),
            )

        result = run_benchmark_lifecycle(
            benchmark_config=config,
            database_config=database_config,
            system_profile=system_profile,
            platform_config=platform_config,
            phases=phases,
            validation_opts=validation,
            output_root=output_root,
            benchmark_instance=benchmark_instance,
            platform_adapter=adapter,
            verbosity=verbosity,
            monitor=monitor,
            enable_resource_monitoring=False,
            execution_context=execution_context,
        )

        apply_driver_metadata(result, database_config=database_config, platform_adapter=adapter)
        return result
    finally:
        if getattr(adapter, "closes_after_run", False) is True:
            adapter.close()


def translate_platform_options_for_adapter(platform: str, options: dict) -> dict:
    normalized = dict(options)
    platform_name = platform.lower().removesuffix("-df")
    if platform_name == "duckdb" and "threads" in normalized:
        normalized["thread_limit"] = normalized.pop("threads")
    if platform_name == "databricks":
        tuning_config = build_databricks_clustering_intent(normalized)
        if tuning_config is not None:
            normalized.pop("databricks_clustering_strategy", None)
            normalized.pop("liquid_clustering_columns", None)
            normalized["tuning_config"] = tuning_config
            normalized["tuning_enabled"] = True
    return normalized


def _saved_compression_settings() -> Mapping[str, Any]:
    config_path = Path("benchbox.yaml")
    if not config_path.exists():
        config_path = Path.home() / ".benchbox" / "config.yaml"
    try:
        saved = load_config_file(config_path)
    except (FileNotFoundError, ValueError):
        return {}
    output = saved.get("output") if isinstance(saved, dict) else None
    compression = output.get("compression") if isinstance(output, dict) else None
    return compression if isinstance(compression, dict) else {}


def resolve_configured_compression() -> tuple[bool, str, int | None]:
    saved = _saved_compression_settings()
    compression_type = str(saved.get("type", DEFAULT_OUTPUT_COMPRESSION_TYPE))
    disabled = os.getenv(NO_COMPRESSION_ENV_VAR, "").lower() in {"true", "1", "yes", "on"}
    usable = (
        bool(saved.get("enabled", True))
        and compression_type != "none"
        and compression_type in CompressionManager().get_available_compressors()
    )
    if disabled or not usable:
        return False, "none", None
    return True, compression_type, saved.get("level")


def build_databricks_clustering_intent(options: dict[str, object]):
    strategy = options.get("databricks_clustering_strategy")
    columns = options.get("liquid_clustering_columns")
    if strategy is None and columns is None:
        return None

    from benchbox.core.tuning.interface import UnifiedTuningConfiguration

    tuning_config = UnifiedTuningConfiguration()
    platform_optimizations = tuning_config.platform_optimizations
    if strategy is not None:
        strategy = str(strategy).lower()
        platform_optimizations.databricks_clustering_strategy = strategy
        platform_optimizations.liquid_clustering_enabled = strategy in {
            "liquid_clustering",
            "liquid_clustering_auto",
        }
        platform_optimizations.physical_rendering_id = None
    if columns is not None:
        parsed_columns = [column.strip() for column in str(columns).split(",") if column.strip()]
        platform_optimizations.liquid_clustering_columns = parsed_columns
        platform_optimizations.liquid_clustering_enabled = bool(parsed_columns)
        if parsed_columns and strategy is None:
            platform_optimizations.databricks_clustering_strategy = "liquid_clustering"

    platform_optimizations.__post_init__()
    return tuning_config


def resolve_mode_with_registry(platform: str, mode: str | None):
    if mode is not None:
        mode = mode.lower()
        if mode in ("datagen", "generate"):
            mode = "data_only"
    if mode == "data_only":
        return "data_only", None
    platform_lower = platform.lower()
    base_platform = platform_lower.replace("-df", "")
    caps = PlatformRegistry.get_platform_capabilities(base_platform)
    if caps is None:
        return mode or "sql", None
    supported = []
    if caps.supports_sql:
        supported.append("sql")
    if caps.supports_dataframe:
        supported.append("dataframe")
    supported.append("data_only")
    if mode is not None:
        if not PlatformRegistry.supports_mode(base_platform, mode):
            return mode, UnsupportedExecutionMode(platform, mode, tuple(supported))
        return mode, None
    if platform_lower.endswith("-df"):
        return "dataframe", None
    return caps.default_mode, None


def map_phases_to_execution_type(phases: list[str]) -> str:
    phases_set = set(phases)
    query_phases = set(QUERY_PHASES)
    selected_query_phases = phases_set & query_phases
    if selected_query_phases:
        if len(selected_query_phases) > 1:
            return "combined"
        if "power" in selected_query_phases:
            return "power"
        if "throughput" in selected_query_phases:
            return "throughput"
        if "maintenance" in selected_query_phases:
            return "maintenance"
        return "standard"
    elif phases == ["load"] or ("load" in phases_set and not phases_set & query_phases):
        return "load_only"
    elif phases == ["generate"] or ("generate" in phases_set and not phases_set & ({"load", "qualify"} | query_phases)):
        return "data_only"
    else:
        return "standard"


__all__ = [
    "RunRefusedError",
    "decimal_refusal",
    "refuse_unsupported_run",
    "refuse_organized_parquet",
    "refuse_unsupported_pgvector_input",
    "require_vector_search_route",
    "AdapterFactory",
    "begin_run",
    "build_databricks_clustering_intent",
    "build_timed_out_result",
    "build_unfinished_result",
    "execute_run",
    "get_execution_mode",
    "is_dataframe_execution",
    "map_phases_to_execution_type",
    "official_scale_points",
    "reject_unqualifiable_dataframe_official_run",
    "reject_unsupported_dataframe_benchmark",
    "reject_unsupported_dataframe_phases",
    "resolve_configured_compression",
    "resolve_execution_mode",
    "resolve_lifecycle_phases",
    "resolve_mode_with_registry",
    "resolve_run_config",
    "resolve_validation_options",
    "SilentVerbosity",
    "stamp_requested_phases",
    "TPC_ALLOWED_SCALE_FACTORS",
    "translate_platform_options_for_adapter",
    "UnsupportedExecutionMode",
    "validate_stream_count",
    "validate_tpc_scale_factor",
    "VerbosityLike",
]
