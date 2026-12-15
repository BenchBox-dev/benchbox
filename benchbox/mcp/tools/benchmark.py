# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from benchbox.core.benchmark_registry import (
    get_all_benchmarks,
    get_benchmark_surface,
    get_public_benchmark_class,
    nonstandard_scale_note,
)
from benchbox.core.billable_platforms import ACKNOWLEDGEMENT_ENV_VAR, refusal_message
from benchbox.core.constants import VALID_PHASES
from benchbox.core.hooks.benchmark_hooks import BenchmarkHookRegistry
from benchbox.core.hooks.platform_hooks import PlatformHookRegistry
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.integrity_validator import ResultIntegrityValidator, report_payload
from benchbox.core.results.schema import build_result_payload
from benchbox.core.run_cleanup_warning import cloud_cleanup_warning
from benchbox.core.run_selection import RunSelection, resolve_run_selection
from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run
from benchbox.core.runner.qualification import assign_execution_id
from benchbox.core.tuning import modes as tuning_modes
from benchbox.mcp.errors import (
    ErrorCode,
    make_benchmark_load_error,
    make_error,
    make_execution_error,
    make_not_found_error,
    make_unsupported_mode_error,
    scrub_secret_material,
)
from benchbox.mcp.schemas import (
    MCPValidationError,
    resolve_clickhouse_connection_profile,
    validate_execution_engine,
    validate_iterations,
    validate_phases,
    validate_platform_options,
    validate_seed,
)
from benchbox.mcp.security import LocalPlatformPolicy, PathProvider, resolve_path_provider
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import get_default_datagen_backend
from benchbox.utils.datagen_manifest import get_table_files, read_source_manifest
from benchbox.utils.dependencies import BENCHMARK_LOAD_ERRORS
from benchbox.utils.path_utils import get_benchmark_runs_datagen_path
from benchbox.utils.printing import get_quiet_console, silence_output
from benchbox.utils.run_deadline import (
    RUN_TIMEOUT_OPTION_KEY,
    TIMED_OUT_VALIDATION_STATUS,
    validate_timeout_seconds,
)

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_PLATFORM_POLICY = LocalPlatformPolicy()

INACTIVE_RUN_FLAGS: Mapping[str, object] = {
    "force_recreate": False,
    "force_upload": False,
    "show_query_plans": False,
    "normalize_plan_literals": False,
}

RUN_BENCHMARK_ANNOTATIONS = ToolAnnotations(
    title="Execute benchmark",
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)

QUERY_DETAILS_ANNOTATIONS = ToolAnnotations(
    title="Get query details",
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _build_query_details_benchmark_info(benchmark: str, meta: dict[str, Any]) -> dict[str, Any]:
    info = {
        "display_name": meta.get("display_name", benchmark),
        "category": meta.get("category", "unknown"),
    }
    if get_benchmark_surface(benchmark) == "public":
        info["support_status"] = meta["support_status"]
    return info


def _get_platform_adapter(platform: str, mode: str | None = None, **config):
    from benchbox.platforms import get_dataframe_adapter, get_platform_adapter, is_dataframe_platform

    platform_lower = platform.lower()
    use_dataframe = mode == "dataframe" or is_dataframe_platform(platform_lower)

    if use_dataframe:
        df_config = {k: v for k, v in config.items() if k not in ("benchmark", "scale_factor")}
        return get_dataframe_adapter(platform_lower, **df_config)
    else:
        return get_platform_adapter(platform_lower, **config)


@dataclass(frozen=True, kw_only=True)
class MCPRunRequest:
    platform: str
    benchmark: str
    scale_factor: float
    queries: str | None = None
    phases: str | None = None
    mode: str | None = None
    capture_plans: bool = False
    link_probe: bool = True
    execution_engine: str = "default"
    platform_options: Mapping[str, object] | None = None
    seed: int | None = None
    iterations: int | None = None
    timeout_seconds: int | None = None
    results_dir: Path
    anonymize: bool


@dataclass(frozen=True, kw_only=True)
class MCPResolvedRun:
    benchmark_class: Any
    phases: list[str]
    resolved_mode: str
    execution_engine: str = "default"
    platform_options: Mapping[str, object]
    execution_id: str
    start_time: float
    billable_acknowledgement: Mapping[str, object] | None = None


def register_benchmark_tools(
    mcp: MCPServer,
    *,
    results_dir: PathProvider,
    allow_synchronous_execution: bool = True,
    anonymize_results: bool = False,
    platform_policy: LocalPlatformPolicy = DEFAULT_LOCAL_PLATFORM_POLICY,
) -> None:
    @mcp.tool(
        description="Run a benchmark on a database platform.\n\n        Args:\n            platform: Target platform (duckdb, polars-df, snowflake, etc.)\n            benchmark: Benchmark to run (tpch, tpcds, tpcds_obt, ssb, joinorder, clickbench, nyctaxi, tsbs_devops, h2odb, amplab, coffeeshop, tpch_skew, datavault, write_primitives, read_primitives, and more)\n            scale_factor: Data scale factor (0.01 for testing, 1+ for production; joinorder uses canonical IMDb 2013 data and only accepts 1.0)\n            queries: Comma-separated query IDs to run (e.g., \"1,3,6\")\n            phases: Comma-separated phases (default: \"load,power\")\n            mode: Execution mode: 'sql', 'dataframe', or 'data_only'\n            capture_plans: Capture query execution plans (3-8%% overhead). Supported: DuckDB, PostgreSQL, DataFusion.\n            dry_run: Preview execution plan without running\n            validate_only: Validate configuration without running\n            link_probe: Measure post-benchmark statement overhead (6 metered SELECT 1 statements on billable warehouses). Set false to skip; equivalent to the CLI --no-link-probe flag.\n            platform_options: Bounded, non-secret platform settings approved for the selected platform.\n            seed: RNG seed for query parameter generation, 0 to 2147483646 on the default benchbox-datagen backend (TPC-H and TPC-DS reserve room for per-stream and per-query seed offsets; the legacy backend accepts up to 2147483647) (default: unset; same as the CLI --seed). The effective value is reported in mcp_metadata.\n            iterations: Power test measurement iterations, at least 1 (default: 3; power or standard phase only; same as the CLI --iterations). The effective value is reported in mcp_metadata.\n            timeout_seconds: Stop the whole run (generate, load and execute) after this many seconds (default: unset, no limit; 0 also means no limit; same as the CLI --timeout). A run stopped at its limit returns mcp_metadata.status 'timed_out' with a partial result that must not be published or compared; do not retry it unchanged.\n\n        Returns:\n            Benchmark results, dry-run preview, or validation status.\n\n        Before reporting a run, call validate_results on its result file and report the WARN and FAIL findings. A completed run also carries that validator's verdict in its integrity field (overall_status PASS, WARN or FAIL, with the non-passing checks). A run that ends without a result file returns an MCP error (is_error true) with the cause. Compare two results only when their benchmark, scale, phase, configuration, tuning, hardware and evidence are compatible; a shared benchmark name alone is not enough.\n\n        Platform options are a deliberately smaller MCP contract than the CLI\n        ``--platform-option`` surface. Only bounded, non-secret execution\n        settings are accepted; credentials, endpoints, paths, and package\n        installation controls must remain server configuration.\n\n        JoinOrder note:\n            The public joinorder benchmark downloads and verifies the canonical IMDb 2013\n            Parquet archive on first use, then reuses BENCHBOX_OUTPUT_DIR/benchmark_runs/datagen/joinorder_sf1/.\n        ",
        annotations=RUN_BENCHMARK_ANNOTATIONS,
    )
    def run_benchmark(
        platform: str,
        benchmark: str,
        scale_factor: float = 0.01,
        queries: str | None = None,
        phases: str | None = None,
        mode: str | None = None,
        execution_engine: str = "default",
        capture_plans: bool = False,
        dry_run: bool = False,
        validate_only: bool = False,
        link_probe: bool = True,
        platform_options: dict[str, object] | None = None,
        seed: int | None = None,
        iterations: int | None = None,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        try:
            normalized_platform_options = validate_platform_options(platform, platform_options)
            resolved_execution_engine = validate_execution_engine(platform, execution_engine)
            selection = resolve_run_selection(platform, resolved_execution_engine, normalized_platform_options)
            validate_seed(seed, benchmark, scale_factor)
            validate_iterations(iterations)
            validate_timeout_seconds(timeout_seconds)
        except ValueError as exc:
            response = make_error(ErrorCode.VALIDATION_ERROR, str(exc), details={"platform": platform})
            response["status"] = "failed"
            return response

        try:
            phases = validate_phases(phases)
        except MCPValidationError as exc:
            response = make_error(
                ErrorCode.VALIDATION_INVALID_PHASE, str(exc), details={"valid_phases": list(VALID_PHASES)}
            )
            response["status"] = "failed"
            return response

        if (refused := _run_refusal_response(benchmark, platform, phases, iterations)) is not None:
            return refused

        if validate_only or dry_run:
            scale_note, scale_message = _check_scale_factor(benchmark, scale_factor)
            if validate_only:
                response = _validate_config_impl(selection, benchmark, scale_factor, mode, normalized_platform_options)
                if scale_message:
                    response["valid"] = False
                    response["errors"].append(scale_message)
                elif scale_note:
                    response["warnings"].append(scale_note)
                return response
            if scale_message:
                response = make_error(
                    ErrorCode.VALIDATION_INVALID_SCALE_FACTOR,
                    scale_message,
                    details={"benchmark": benchmark, "scale_factor": scale_factor},
                )
                response["status"] = "error"
                return response
            response = _dry_run_impl(selection, benchmark, scale_factor, queries, mode, normalized_platform_options)
            if scale_note and response.get("status") != "error":
                response.setdefault("warnings", []).append(scale_note)
            return response

        if not allow_synchronous_execution:
            response = make_error(
                ErrorCode.VALIDATION_ERROR,
                "Remote benchmark execution requires start_benchmark",
                details={"replacement_tool": "start_benchmark"},
            )
            response["status"] = "failed"
            return response

        return _as_tool_result(
            _run_under_platform_policy(
                platform_policy,
                selection,
                MCPRunRequest(
                    platform=platform,
                    benchmark=benchmark,
                    scale_factor=scale_factor,
                    queries=queries,
                    phases=phases,
                    mode=mode,
                    capture_plans=capture_plans,
                    link_probe=link_probe,
                    execution_engine=resolved_execution_engine,
                    platform_options=normalized_platform_options,
                    seed=seed,
                    iterations=iterations,
                    timeout_seconds=timeout_seconds,
                    results_dir=resolve_path_provider(results_dir),
                    anonymize=anonymize_results,
                ),
            )
        )

    @mcp.tool(
        description="Get detailed information about a specific query.\n\n        Args:\n            benchmark: Benchmark name (tpch, tpcds, ssb, clickbench, nyctaxi, tsbs_devops, h2odb, amplab, coffeeshop, tpch_skew, datavault, and more)\n            query_id: Query identifier (e.g., '1', 'Q1', '17')\n            platform: Target platform for dialect translation\n            mode: Execution mode: 'sql' or 'dataframe'\n\n        Returns:\n            Query details including SQL text or DataFrame source code.\n        ",
        annotations=QUERY_DETAILS_ANNOTATIONS,
    )
    def get_query_details(
        benchmark: str,
        query_id: str,
        platform: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        benchmark_lower = benchmark.lower()
        all_benchmarks = get_all_benchmarks()

        if (refusal := _query_details_refusal(benchmark, all_benchmarks)) is not None:
            return refusal

        try:
            resolved_mode = _resolve_query_details_mode(platform, mode)
            normalized_id = query_id.upper().lstrip("Q")
            if not normalized_id.isdigit():
                normalized_id = query_id

            meta = all_benchmarks[benchmark_lower]

            response: dict[str, Any] = {
                "benchmark": benchmark_lower,
                "query_id": query_id,
                "normalized_id": normalized_id,
                "execution_mode": resolved_mode,
            }

            if platform:
                response["platform"] = platform.lower()

            if resolved_mode == "dataframe":
                _populate_dataframe_query_details(response, benchmark_lower, normalized_id, platform)
            else:
                _populate_sql_query_details(response, benchmark_lower, normalized_id, platform)

            from benchbox.core.query_hints import get_query_complexity_hints as _core_hints

            response["complexity_hints"] = _core_hints(benchmark_lower, normalized_id)
            response["benchmark_info"] = _build_query_details_benchmark_info(benchmark_lower, meta)

            return response

        except Exception as e:
            return make_error(
                ErrorCode.INTERNAL_ERROR,
                f"Failed to get query details: {e}",
                details={"benchmark": benchmark, "query_id": query_id, "exception_type": type(e).__name__},
            )


def _run_under_platform_policy(
    policy: LocalPlatformPolicy, selection: RunSelection, request: MCPRunRequest
) -> dict[str, Any]:
    refused, acknowledgement = _apply_platform_policy(policy, selection, request.platform, request.mode)
    if refused is not None:
        return refused
    scale_note, _ = _check_scale_factor(request.benchmark, request.scale_factor)
    response = _run_benchmark_impl(request, billable_acknowledgement=acknowledgement)
    if scale_note and response.get("status") not in ("error", "failed"):
        response.setdefault("warnings", []).append(scale_note)
    limit_warning = run_limit_warning(request.platform, request.timeout_seconds, request.mode)
    if limit_warning:
        response.setdefault("warnings", []).append(limit_warning)
    return response


def run_limit_warning(platform: str, timeout_seconds: int | None, mode: str | None = None) -> str | None:
    if validate_timeout_seconds(timeout_seconds) is None:
        return None
    return cloud_cleanup_warning(platform, mode)


def _apply_platform_policy(
    policy: LocalPlatformPolicy,
    selection: RunSelection,
    platform: str,
    mode: str | None,
) -> tuple[dict[str, Any] | None, dict[str, object] | None]:
    if mode == "data_only":
        return None, None
    denied = policy.refusal(selection.platform, selection.deployment)
    if denied is not None:
        response = make_error(
            ErrorCode.RESOURCE_ACCESS_DENIED,
            refusal_message(denied),
            details={"platform": platform, "billable_reasons": list(denied.reasons)},
            suggestion=(
                f"The operator must start the MCP server with {ACKNOWLEDGEMENT_ENV_VAR}=1; "
                "no tool argument can grant this."
            ),
        )
        response["status"] = "failed"
        return response, None
    return None, policy.acknowledgement_record(selection.platform, selection.deployment)


_RUN_ERROR_STATUSES = frozenset({"incomplete", "no_results", "timed_out"})


def _as_tool_result(response: dict[str, Any]) -> dict[str, Any]:
    response = response
    metadata = response.get("mcp_metadata")
    status = metadata.get("status") if isinstance(metadata, Mapping) else None
    ended_without_result = status in _RUN_ERROR_STATUSES or (
        response.get("status") == "failed" and response.get("error_code") == ErrorCode.BENCHMARK_EXECUTION_FAILED.value
    )
    if not ended_without_result:
        return response
    text = json.dumps(response, default=str)
    return cast(
        "dict[str, Any]",
        CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=json.loads(text),
            is_error=True,
        ),
    )


def _query_details_refusal(benchmark: str, all_benchmarks: Mapping[str, Any]) -> dict[str, Any] | None:
    if benchmark.lower() not in all_benchmarks:
        return make_not_found_error("benchmark", benchmark, available=list(all_benchmarks.keys()))
    return None


def _run_refusal_response(
    benchmark: str, platform: str, phases: str | list[str] | None, iterations: int | None
) -> dict[str, Any] | None:
    try:
        refuse_unsupported_run(benchmark, platform=platform, phases=phases, iterations=iterations)
    except RunRefusedError as exc:
        metadata = get_all_benchmarks().get(benchmark.lower().replace("-", "").replace("_", ""), {})
        response = make_error(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            details={
                "benchmark": benchmark,
                "platform": platform,
                "support_status": metadata.get("support_status"),
            },
        )
        response["status"] = "failed"
        return response
    return None


def _make_failed_response(error_response: dict[str, Any], execution_id: str) -> dict[str, Any]:
    error_response["execution_id"] = execution_id
    error_response["status"] = "failed"
    return error_response


def _resolve_mcp_mode_with_registry(platform: str, mode: str | None):
    from benchbox.core.run_service import resolve_mode_with_registry

    resolved_mode, mode_error = resolve_mode_with_registry(platform, mode)
    if mode_error is None:
        return resolved_mode, None
    return resolved_mode, make_unsupported_mode_error(platform, mode_error.mode, list(mode_error.supported))


def _export_and_build_payload(
    result: Any,
    execution_id: str,
    results_dir: Path,
    *,
    anonymize: bool,
) -> tuple[str | None, dict[str, Any] | None, Exception | None]:
    result_file_path = None
    result_payload: dict[str, Any] | None = None
    export_error: Exception | None = None
    try:
        assign_execution_id(result, execution_id)
        exporter = ResultExporter(
            output_dir=results_dir,
            anonymize=anonymize,
            console=get_quiet_console(),
        )
        exported_files = exporter.export_result(result, formats=["json"])
        if "json" in exported_files:
            result_file_path = str(exported_files["json"])
            with open(result_file_path, encoding="utf-8") as handle:
                result_payload = json.load(handle)
    except Exception as export_err:
        export_error = export_err
        logger.warning("Failed to export benchmark results (%s)", type(export_err).__name__)
        try:
            result_payload = build_result_payload(result)
        except Exception as payload_err:
            logger.warning("Failed to build benchmark payload (%s)", type(payload_err).__name__)
    return result_file_path, result_payload, export_error


def _integrity_verdict(result_payload: dict[str, Any]) -> dict[str, Any]:
    try:
        verdict = report_payload(ResultIntegrityValidator().validate(result_payload))
        verdict.pop("file", None)
        return verdict
    except Exception as validator_err:
        logger.warning("Result integrity validation failed (%s)", type(validator_err).__name__)
        return {"overall_status": "UNAVAILABLE", "error": type(validator_err).__name__}


def _attach_summary_charts(response: dict[str, Any], result: Any) -> None:
    if not result or not result.query_results:
        return
    try:
        from benchbox.core.visualization.post_run_summary import generate_post_run_summary

        summary = generate_post_run_summary(result)
        if summary.charts:
            response["summary_charts"] = {
                "summary_box": summary.summary_box,
                "query_histogram": summary.query_histogram,
            }
    except Exception:
        logger.debug("Failed to generate post-run summary charts", exc_info=True)


def _resolve_adapter_options(
    request: MCPRunRequest, resolved: MCPResolvedRun, selection: RunSelection
) -> dict[str, object]:
    from benchbox.core.run_service import translate_platform_options_for_adapter

    platform_key = selection.platform
    adapter_input = dict(resolved.platform_options)
    platform_name = platform_key.removesuffix("-df")
    if platform_name in {"clickhouse", "clickhouse-server"} and "connection_profile" in resolved.platform_options:
        profile = resolve_clickhouse_connection_profile(str(resolved.platform_options["connection_profile"]))
        adapter_input["port"] = profile["port"]
        adapter_input["secure"] = profile["secure"]
        adapter_input.pop("connection_profile", None)
    adapter_options: dict[str, object] = {
        **PlatformHookRegistry.get_applied_default_options(platform_key),
        **translate_platform_options_for_adapter(platform_key, adapter_input),
    }
    if selection.selector_deployment is not None:
        adapter_options["_deployment_selector"] = selection.selector_deployment
    return adapter_options


def _build_benchmark_instance(
    request: MCPRunRequest,
    resolved: MCPResolvedRun,
    benchmark: str,
    data_dir: Path | None,
    compression: tuple[bool, str, int | None],
) -> Any:
    compression_enabled, compression_type, compression_level = compression
    compression_kwargs = {
        "compress_data": compression_enabled,
        "compression_type": compression_type,
        "compression_level": compression_level,
    }
    seed_kwargs = _benchmark_seed_kwargs(benchmark, request.seed)
    if data_dir is not None:
        return resolved.benchmark_class(
            scale_factor=request.scale_factor, output_dir=data_dir, **compression_kwargs, **seed_kwargs
        )
    return resolved.benchmark_class(scale_factor=request.scale_factor, **compression_kwargs, **seed_kwargs)


def _build_run_configs(
    request: MCPRunRequest,
    resolved: MCPResolvedRun,
    benchmark: str,
    compression: tuple[bool, str, int | None],
) -> tuple[Any, Any]:
    from benchbox.core.run_service import map_phases_to_execution_type
    from benchbox.core.schemas import BenchmarkConfig, ExecutionContext

    compression_enabled, compression_type, compression_level = compression
    phases = resolved.phases
    query_subset = [query.strip() for query in request.queries.split(",")] if request.queries else None
    acknowledgement = resolved.billable_acknowledgement
    execution_context = ExecutionContext(
        entry_point="mcp",
        phases=phases,
        seed=request.seed,
        compression_enabled=compression_enabled,
        compression_type=compression_type,
        compression_level=compression_level,
        query_subset=query_subset,
        mode=resolved.resolved_mode if resolved.resolved_mode in ("sql", "dataframe") else "sql",
        billable_platform_acknowledgement=dict(acknowledgement) if acknowledgement else None,
    )
    metadata = get_all_benchmarks()[benchmark]
    benchmark_config = BenchmarkConfig(
        name=benchmark,
        display_name=metadata.get("display_name", benchmark.upper()),
        scale_factor=request.scale_factor,
        queries=query_subset,
        capture_plans=request.capture_plans,
        link_probe=request.link_probe,
        compress_data=compression_enabled,
        compression_type=compression_type,
        compression_level=compression_level,
        options={
            **({"seed": request.seed} if request.seed is not None else {}),
            **({"power_iterations": request.iterations} if request.iterations is not None else {}),
            **({RUN_TIMEOUT_OPTION_KEY: request.timeout_seconds} if request.timeout_seconds else {}),
        },
    )
    benchmark_config.test_execution_type = map_phases_to_execution_type(phases)
    if "statistics" in phases:
        benchmark_config.options = dict(benchmark_config.options or {})
        benchmark_config.options["gather_statistics"] = True
        benchmark_config.options["statistics_benchmark_name"] = benchmark
    return execution_context, benchmark_config


def _make_adapter_factory(
    database_config: Any,
    benchmark_config: Any,
    adapter_options: Mapping[str, object],
    platform_config: Any,
    benchmark_instance: Any,
    benchmark: str,
):
    scale_factor = benchmark_config.scale_factor

    def adapter_factory(*, execution_mode, output_root, phases):
        if database_config is None:
            return None
        if not (phases.load or phases.execute or phases.qualify):
            return None
        if execution_mode == "dataframe":
            registered = PlatformHookRegistry.list_option_specs(database_config.type)
            dataframe_options = (
                {key: value for key, value in adapter_options.items() if key in registered}
                if registered
                else dict(adapter_options)
            )
            from benchbox.platforms import get_adapter

            return get_adapter(
                database_config.type,
                mode="dataframe",
                working_dir=output_root,
                verbose=False,
                very_verbose=False,
                tuning_config=benchmark_config.options.get("df_tuning_config") if benchmark_config.options else None,
                execution_engine=database_config.execution_engine,
                **dataframe_options,
            )

        adapter_kwargs = dict(platform_config or {})
        adapter_kwargs.update(adapter_options)
        adapter_kwargs.pop("benchmark", None)
        adapter_kwargs.pop("scale_factor", None)
        adapter = _get_platform_adapter(
            database_config.type,
            mode=execution_mode,
            benchmark=benchmark,
            scale_factor=scale_factor,
            **adapter_kwargs,
        )
        if adapter is not None:
            adapter.benchmark_instance = benchmark_instance
            adapter.scale_factor = scale_factor
        return adapter

    return adapter_factory


def _shape_run_response(
    request: MCPRunRequest,
    resolved: MCPResolvedRun,
    benchmark: str,
    result: Any,
    data_dir: Path | None,
    tables: Any,
) -> dict[str, Any]:
    if resolved.resolved_mode == "data_only" and result is not None and data_dir is not None:
        return _build_data_only_response(
            benchmark=benchmark,
            scale_factor=request.scale_factor,
            execution_id=resolved.execution_id,
            start_time=resolved.start_time,
            data_dir=data_dir,
            tables=tables,
        )

    response = _build_run_response(
        result,
        execution_id=resolved.execution_id,
        results_dir=request.results_dir,
        anonymize=request.anonymize,
        start_time=resolved.start_time,
        platform=request.platform,
        benchmark=benchmark,
        scale_factor=request.scale_factor,
        resolved_mode=resolved.resolved_mode,
        seed=request.seed,
    )
    if request.iterations is not None and not {"power", "standard"} & set(resolved.phases):
        response.setdefault("warnings", []).append("iterations has no effect without a power or standard phase")
    return response


def _execute_mcp_run_via_core(request: MCPRunRequest, resolved: MCPResolvedRun) -> dict[str, Any]:
    from benchbox.core.run_service import SilentVerbosity, execute_run, resolve_configured_compression
    from benchbox.core.schemas import DatabaseConfig
    from benchbox.core.system import SystemProfiler

    platform = request.platform
    execution_id = resolved.execution_id
    try:
        selection = resolve_run_selection(platform, resolved.execution_engine, resolved.platform_options)
    except ValueError as exc:
        return _make_failed_response(
            make_error(ErrorCode.VALIDATION_ERROR, str(exc), details={"platform": platform}),
            execution_id,
        )
    platform_key = selection.platform
    benchmark = request.benchmark.lower()

    data_only = resolved.resolved_mode == "data_only"
    data_dir = (
        get_benchmark_runs_datagen_path(benchmark, request.scale_factor, request.results_dir / "datagen")
        if data_only
        else None
    )
    compression = resolve_configured_compression()
    if get_default_datagen_backend(benchmark, scale_factor=request.scale_factor) == "native":
        compression = (False, "none", None)
    benchmark_instance = _build_benchmark_instance(request, resolved, benchmark, data_dir, compression)

    adapter_options: dict[str, object] = {}
    if not data_only:
        try:
            adapter_options = _resolve_adapter_options(request, resolved, selection)
        except MCPValidationError as exc:
            return _make_failed_response(
                make_error(ErrorCode.VALIDATION_ERROR, str(exc), details={"platform": platform}),
                execution_id,
            )

    execution_context, benchmark_config = _build_run_configs(request, resolved, benchmark, compression)
    database_config = None
    if not data_only:
        database_config = DatabaseConfig(
            type=platform_key,
            name=f"mcp_{platform_key}",
            execution_mode=resolved.resolved_mode,
            execution_engine=selection.execution_engine,
            options={**adapter_options, **INACTIVE_RUN_FLAGS},
            tuning_source=None if adapter_options.get("tuning_enabled") else tuning_modes.BASELINE_SOURCE,
        )
    system_profile = SystemProfiler().get_system_profile()
    from benchbox.core.platform_config import get_platform_config

    platform_config = None
    if database_config is not None:
        platform_config = get_platform_config(
            database_config,
            system_profile,
            benchmark_name=benchmark,
            scale_factor=request.scale_factor,
            tuning_config=benchmark_config.options.get("unified_tuning_configuration")
            if benchmark_config.options
            else None,
        )
    adapter_factory = _make_adapter_factory(
        database_config, benchmark_config, adapter_options, platform_config, benchmark_instance, benchmark
    )

    with silence_output(enabled=True):
        result = execute_run(
            config=benchmark_config,
            benchmark_instance=benchmark_instance,
            database_config=database_config,
            system_profile=system_profile,
            platform_config=platform_config,
            output_root=benchmark_instance.output_dir,
            phases_to_run=resolved.phases,
            adapter_factory=adapter_factory,
            verbosity=SilentVerbosity(),
            monitor=None,
            execution_context=execution_context,
        )
    if result is not None:
        result.execution_context = execution_context.model_dump()
    return _shape_run_response(
        request, resolved, benchmark, result, data_dir, getattr(benchmark_instance, "tables", None)
    )


def _benchmark_seed_kwargs(benchmark: str, seed: int | None) -> dict[str, int]:
    if seed is not None and "seed" in BenchmarkHookRegistry.list_option_specs(benchmark):
        return {"seed": seed}
    return {}


def _result_outstanding_work(result: Any) -> dict[str, Any] | None:
    throughput = getattr(getattr(result, "execution_phases", None), "throughput_test", None)
    outstanding_work = getattr(throughput, "outstanding_work", None)
    return dict(outstanding_work) if isinstance(outstanding_work, Mapping) and outstanding_work else None


def _build_run_response(
    result: Any,
    *,
    execution_id: str,
    results_dir: Path,
    anonymize: bool,
    start_time: float,
    platform: str,
    benchmark: str,
    scale_factor: float,
    resolved_mode: str,
    seed: int | None,
) -> dict[str, Any]:
    execution_time = elapsed_seconds(start_time)
    result_file_path, result_payload, export_error = (
        _export_and_build_payload(result, execution_id, results_dir, anonymize=anonymize)
        if result
        else (None, None, None)
    )
    response: dict[str, Any] = result_payload or {}
    export_failed = bool(result) and (result_file_path is None or export_error is not None)
    if export_failed:
        outstanding_work = _result_outstanding_work(result)
        if outstanding_work is not None:
            response["phases"] = {"throughput_test": {"outstanding_work": outstanding_work}}
        details: dict[str, Any] = {"execution_id": execution_id, "result_file": None}
        if export_error is not None:
            details["exception_type"] = type(export_error).__name__
            details["exception_message"] = scrub_secret_material(str(export_error))
        response.update(
            make_error(
                ErrorCode.BENCHMARK_EXECUTION_FAILED,
                "The run finished but its result file was not written; the run is incomplete and has no result file",
                details=details,
            )
        )
    elif not result:
        response.update(
            make_error(
                ErrorCode.BENCHMARK_EXECUTION_FAILED,
                "The run ended without producing a result",
                details={"execution_id": execution_id},
            )
        )
    elif result_payload:
        response["integrity"] = _integrity_verdict(result_payload)
    timed_out = bool(result) and getattr(result, "validation_status", None) == TIMED_OUT_VALIDATION_STATUS
    response["mcp_metadata"] = {
        "execution_id": execution_id,
        "status": "incomplete"
        if export_failed
        else ("timed_out" if timed_out else ("completed" if result else "no_results")),
        **({"timeout": (result.validation_details or {}).get("timeout")} if timed_out else {}),
        "platform_requested": platform,
        "benchmark_requested": benchmark,
        "scale_factor_requested": scale_factor,
        "execution_mode": resolved_mode,
        "seed": seed,
        "iterations": (response.get("run") or {}).get("iterations"),
        "execution_time_seconds": round(execution_time, 2),
        "result_file": result_file_path,
    }
    _attach_summary_charts(response, result)
    return response


def _run_benchmark_impl(
    request: MCPRunRequest,
    execution_id: str | None = None,
    billable_acknowledgement: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    platform = request.platform
    benchmark = request.benchmark
    execution_id = execution_id or f"mcp_{uuid.uuid4().hex[:8]}"
    start_time = mono_time()

    try:
        normalized_platform_options = validate_platform_options(platform, request.platform_options)
        resolved_execution_engine = validate_execution_engine(platform, request.execution_engine)
        selection = resolve_run_selection(platform, resolved_execution_engine, normalized_platform_options)
        benchmark_lower = benchmark.lower()
        all_benchmarks = get_all_benchmarks()

        if benchmark_lower not in all_benchmarks:
            return _make_failed_response(
                make_not_found_error("benchmark", benchmark, available=list(all_benchmarks.keys())), execution_id
            )

        try:
            benchmark_class = get_public_benchmark_class(benchmark_lower)
        except BENCHMARK_LOAD_ERRORS as load_error:
            return _make_failed_response(make_benchmark_load_error(benchmark, load_error), execution_id)

        resolved_mode, mode_error = _resolve_mcp_mode_with_registry(selection.platform, request.mode)
        if mode_error:
            return _make_failed_response(mode_error, execution_id)

        phases_list = (
            ["generate"]
            if resolved_mode == "data_only"
            else [phase.strip() for phase in (request.phases or "load,power").split(",")]
        )
        if (refused := _run_refusal_response(benchmark, platform, phases_list, request.iterations)) is not None:
            return _make_failed_response(refused, execution_id)
        return _execute_mcp_run_via_core(
            request,
            MCPResolvedRun(
                benchmark_class=benchmark_class,
                phases=phases_list,
                resolved_mode=resolved_mode,
                execution_engine=resolved_execution_engine,
                platform_options=normalized_platform_options,
                execution_id=execution_id,
                start_time=start_time,
                billable_acknowledgement=billable_acknowledgement,
            ),
        )

    except Exception as e:
        logger.error("Benchmark execution failed (%s)", type(e).__name__)
        error_response = make_execution_error(
            f"Benchmark execution failed: {e}",
            execution_id=execution_id,
            exception=e,
            retry_hint=False,
        )
        error_response["status"] = "failed"
        error_response["platform"] = platform
        error_response["benchmark"] = benchmark
        error_response["execution_time_seconds"] = round(elapsed_seconds(start_time), 2)
        return error_response


def _generated_files(root: Path, tables: Any) -> list[Path]:
    from benchbox.utils.table_inventory import grouped_source_paths

    if isinstance(tables, Mapping) and tables:
        paths = [path for parts in grouped_source_paths(tables).values() for path in parts]
    elif manifest := read_source_manifest(root):
        paths = [root / entry["path"] for name in manifest["tables"] for entry in get_table_files(manifest, name)]
    else:
        from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
        from benchbox.utils.dataset_generation import is_dataset_generation_artifact

        if (root / MANIFEST_FILENAME).exists():
            return []
        paths = list(root.glob("*.parquet")) or [
            path for path in root.glob("*.*") if not is_dataset_generation_artifact(path, MANIFEST_FILENAME)
        ]
    files = []
    for path in paths:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            continue
        if resolved.is_file():
            files.append(resolved)
        elif resolved.is_dir() and not resolved.name.startswith("."):
            files.extend(
                file
                for file in sorted(resolved.rglob("*.parquet"))
                if file.is_file() and file.resolve().is_relative_to(root)
            )
    return files


def _build_data_only_response(
    *,
    benchmark: str,
    scale_factor: float,
    execution_id: str,
    start_time: float,
    data_dir: Path,
    tables: Any = None,
) -> dict[str, Any]:
    root = data_dir.resolve()
    generated_files = _generated_files(root, tables)
    total_size = sum(f.stat().st_size for f in generated_files)
    execution_time = elapsed_seconds(start_time)

    return {
        "mcp_metadata": {
            "execution_id": execution_id,
            "status": "completed",
            "execution_mode": "data_only",
            "execution_time_seconds": round(execution_time, 2),
            "result_file": None,
        },
        "data_generation": {
            "status": "generated",
            "benchmark": benchmark,
            "scale_factor": scale_factor,
            "data_path": str(data_dir),
            "file_count": len(generated_files),
            "total_size_mb": round(total_size / (1024 * 1024), 2),
            "files": [f.relative_to(root).as_posix() for f in generated_files[:20]],
            "files_truncated": len(generated_files) > 20,
        },
    }


def _selection_preview(selection: RunSelection, platform_options: Mapping[str, object]) -> dict[str, Any]:
    return {
        "execution_engine": selection.execution_engine,
        "deployment": selection.deployment,
        "platform_options": dict(platform_options),
    }


def _dry_run_impl(
    selection: RunSelection,
    benchmark: str,
    scale_factor: float,
    queries: str | None,
    mode: str | None,
    platform_options: Mapping[str, object],
) -> dict[str, Any]:
    result = _preview_dry_run(selection.platform, benchmark, scale_factor, queries, mode)
    if result.get("status") == "dry_run":
        result.update(_selection_preview(selection, platform_options))
    return result


def _preview_dry_run(
    platform: str,
    benchmark: str,
    scale_factor: float,
    queries: str | None,
    mode: str | None,
) -> dict[str, Any]:
    from benchbox.core.dryrun import preview_benchmark_run

    result = preview_benchmark_run(platform, benchmark, scale_factor, queries, mode)

    if result.get("status") == "error" and "not found" in str(result.get("error", "")).lower():
        benchmark_lower = benchmark.lower()
        all_benchmarks = get_all_benchmarks()
        if benchmark_lower not in all_benchmarks:
            error_response = make_not_found_error("benchmark", benchmark, available=list(all_benchmarks.keys()))
            error_response["status"] = "error"
            return error_response

    if result.get("error_code") == "VALIDATION_UNSUPPORTED_MODE":
        details = result.get("details", {})
        error_response = make_unsupported_mode_error(
            details.get("platform", platform),
            details.get("requested_mode", mode or "unknown"),
            details.get("supported_modes", []),
        )
        error_response["status"] = "error"
        return error_response

    if result.get("status") == "error" and result.get("error_code") == "INTERNAL_ERROR":
        if "error" in result and "not found" not in str(result["error"]).lower():
            error_response = make_error(
                ErrorCode.INTERNAL_ERROR,
                result.get("error", "Dry run failed"),
                details=result.get("details", {}),
            )
            error_response["status"] = "error"
            return error_response

    return result


def _check_scale_factor(benchmark: str, scale_factor: float) -> tuple[str | None, str | None]:
    benchmark_lower = benchmark.lower()
    if benchmark_lower not in get_all_benchmarks():
        return None, None
    try:
        return nonstandard_scale_note(benchmark_lower, scale_factor), None
    except ValueError as exc:
        return None, str(exc)


def _validate_config_impl(
    selection: RunSelection,
    benchmark: str,
    scale_factor: float,
    mode: str | None,
    platform_options: Mapping[str, object],
) -> dict[str, Any]:
    from benchbox.core.validation.config import validate_config as _core_validate

    result = _core_validate(selection.platform, benchmark, scale_factor, mode)
    result.update(_selection_preview(selection, platform_options))
    return result


def _resolve_query_details_mode(platform: str | None, mode: str | None) -> str:
    if mode is not None:
        return mode.lower()

    if platform is not None:
        from benchbox.platforms import is_dataframe_platform

        if is_dataframe_platform(platform.lower()):
            return "dataframe"

    return "sql"


def _get_dataframe_family_for_platform(platform: str | None) -> str | None:
    if platform is None:
        return None

    from benchbox import DATAFRAME_PLATFORMS

    base = platform.lower().replace("-df", "")
    info = DATAFRAME_PLATFORMS.get(base)
    if info is not None:
        return info.family.value
    return None


def _resolve_dataframe_impl(df_query: Any, family: str | None) -> tuple[Any | None, str | None]:
    if family == "expression" and df_query.expression_impl is not None:
        return df_query.expression_impl, None
    if family == "pandas" and df_query.pandas_impl is not None:
        return df_query.pandas_impl, None
    if df_query.expression_impl is not None:
        return df_query.expression_impl, "expression" if family is None else None
    if df_query.pandas_impl is not None:
        return df_query.pandas_impl, "pandas" if family is None else None
    return None, None


def _populate_dataframe_query_details(
    response: dict[str, Any],
    benchmark: str,
    normalized_id: str,
    platform: str | None,
) -> None:
    import inspect

    from benchbox.core.query_catalog import get_dataframe_query

    family = _get_dataframe_family_for_platform(platform)
    if family:
        response["dataframe_family"] = family

    df_query = get_dataframe_query(benchmark, normalized_id)
    if df_query is None:
        response["error"] = f"No DataFrame query found for {benchmark} Q{normalized_id}"
        return

    response["query_name"] = df_query.query_name
    response["description"] = df_query.description
    response["has_expression_impl"] = df_query.has_expression_impl()
    response["has_pandas_impl"] = df_query.has_pandas_impl()

    impl, resolved_family = _resolve_dataframe_impl(df_query, family)
    if resolved_family:
        response["dataframe_family"] = resolved_family

    if impl is not None:
        try:
            source = inspect.getsource(impl)
            if len(source) > 5000:
                response["source_code"] = source[:5000]
                response["source_truncated"] = True
            else:
                response["source_code"] = source
                response["source_truncated"] = False
        except OSError:
            response["source_code"] = None
            response["source_truncated"] = False


def _populate_sql_query_details(
    response: dict[str, Any],
    benchmark: str,
    normalized_id: str,
    platform: str | None,
) -> None:
    from benchbox.core.query_catalog import get_sql_render

    try:
        get_public_benchmark_class(benchmark)
    except BENCHMARK_LOAD_ERRORS as load_error:
        response["error"] = str(load_error)
        return

    dialect = None
    if platform is not None:
        from benchbox.core.config_inheritance import get_platform_family_dialect

        platform_lower = platform.lower().replace("-df", "")
        try:
            dialect = get_platform_family_dialect(platform_lower)
        except Exception:
            pass

    render = get_sql_render(benchmark, normalized_id, dialect=dialect)
    if render is None:
        return

    if len(render.sql) > 2000:
        response["sql"] = render.sql[:2000]
        response["sql_truncated"] = True
    else:
        response["sql"] = render.sql
        response["sql_truncated"] = False
