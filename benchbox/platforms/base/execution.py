from __future__ import annotations

import contextlib
import dataclasses
import logging
import signal
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from benchbox.core.constants import (
    GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
    GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
)
from benchbox.core.errors import PlanCaptureError
from benchbox.core.execution_engine import statements_are_unmeasured, unmeasured_statements
from benchbox.core.gateway import is_greybeam_gateway, raise_greybeam_maintenance_unsupported
from benchbox.core.operations import OperationExecutor
from benchbox.core.plan_capture_phase import (
    propagate_query_execution_metadata,
)
from benchbox.core.power_harnesses import (
    resolve_combined_harness,
    resolve_maintenance_harness,
    resolve_power_harness,
    resolve_throughput_harness,
)
from benchbox.core.results.builder import benchmark_family, normalize_benchmark_id
from benchbox.core.results.models import QUERY_RUN_TYPE_MEASUREMENT, QUERY_RUN_TYPE_WARMUP
from benchbox.core.results.plans_companion import PLAN_CAPTURE_SCOPE_POWER
from benchbox.core.results.platform_timing import platform_timing_collections
from benchbox.core.results.power_stream_policy import current_power_stream_policy
from benchbox.core.results.query_status import maintenance_row_count_validation
from benchbox.core.throughput.containment import await_quiescence, check_phase_boundary
from benchbox.core.throughput.entrypoints import (
    finalize_throughput_metrics,
    requested_stream_count,
    warn_legacy_throughput_api,
)
from benchbox.core.throughput.result import throughput_round_stream_ids, timed_out_query_rows
from benchbox.core.tpch.platform_power import _power_query_result, _power_test_error_result
from benchbox.core.validation.query_validation import get_validation_mode_context, set_validation_mode_context
from benchbox.platforms.base.connection_wrappers import (
    PlatformAdapterConnection,
    _make_stream_cursor,
    open_stream_connection,
    require_throughput_stream_capability,
)
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import resolve_bound_backend
from benchbox.utils.dialect_utils import SQLTranslationError, UnknownSqlDialectError, expand_multi_statement_queries
from benchbox.utils.printing import diagnostic, quiet_console
from benchbox.utils.run_deadline import (
    TIMED_OUT_QUERY_STATUS,
    failed_query_status,
    mark_cut_short_query,
    run_stop_requested,
    share_partial_query_results,
    stop_requested_before_query,
)

__all__ = ["TestDriversMixin", "_power_query_result", "_power_test_error_result"]

_STATEMENT_SUFFIXES = frozenset("abcdefghijklmnopqrstuvwxyz")


_COMBINED_BASE_SEQUENCE = ("power", "throughput", "maintenance")


def _combined_phase_plan(
    combined: Any, requested_phases: set[str], *, spec_order: bool, official: bool = False
) -> list[tuple[str, int | None]]:
    spec_sequence = tuple(getattr(combined, "spec_sequence", ()) or ())
    official_sequence = tuple(getattr(combined, "official_sequence", ()) or ())
    if official and official_sequence and set(official_sequence) <= requested_phases:
        spec_sequence = official_sequence
    elif spec_sequence and not (spec_order and set(spec_sequence) <= requested_phases):
        spec_sequence = ()
    if spec_order and spec_sequence:
        counts: dict[str, int] = {}
        plan: list[tuple[str, int | None]] = []
        for phase_key in spec_sequence:
            counts[phase_key] = counts.get(phase_key, 0) + 1
            plan.append((phase_key, counts[phase_key]))
        return plan
    return [(phase_key, None) for phase_key in _COMBINED_BASE_SEQUENCE if phase_key in requested_phases]


def _official_combined_plan(combined: Any, run_config: dict, requested_phases: set[str], *, spec_order: bool) -> bool:
    official_sequence = tuple(getattr(combined, "official_sequence", ()) or ())
    if not (spec_order and official_sequence and run_config.get("official")):
        return False
    if (run_config.get("options") or {}).get("requested_phases") and "maintenance" in requested_phases:
        raise ValueError(
            f"Official {combined.label} runs have no separate maintenance phase; "
            "refresh functions run inside the power and throughput tests"
        )
    return set(official_sequence) <= requested_phases


def _tpch_run_refresh_first_set(run_config: dict, benchmark: Any, run_number: int) -> int:
    first_set = run_config.get("tpch_refresh_first_set", getattr(benchmark, "tpch_refresh_first_set", 1))
    return first_set + (run_number - 1) * (requested_stream_count(run_config) + 1)


def _round_phase_config(run_config: dict, benchmark: Any, phase_round: int, official_plan: bool) -> dict:
    phase_config = {**run_config, "_phase_round": phase_round}
    if official_plan:
        phase_config["_tpch_run"] = phase_round
    if official_plan and phase_round > 1:
        phase_config["tpch_refresh_first_set"] = _tpch_run_refresh_first_set(run_config, benchmark, phase_round)
    return phase_config


def _phase_waits_for_throughput(phase_key: str, phase_round: int | None, official_plan: bool) -> bool:
    later_round = bool(phase_round and phase_round > 1)
    return phase_key == "maintenance" or (later_round and (phase_key == "throughput" or official_plan))


def _refresh_window(run_config: dict, benchmark: Any) -> tuple[int, int]:
    base_first_set = run_config.get("tpcds_refresh_first_set", getattr(benchmark, "tpcds_refresh_first_set", 1))
    phase_round = run_config.get("_phase_round")
    if phase_round is None:
        return run_config.get("tpcds_refresh_runs", 1), base_first_set
    refresh_runs = max(requested_stream_count(run_config) // 2, 1)
    requested_runs = run_config.get("tpcds_refresh_runs")
    if requested_runs is not None and requested_runs != refresh_runs:
        logging.getLogger(__name__).warning(
            "tpcds_refresh_runs=%s ignored in spec order: each Data Maintenance Test runs S/2 = %s refresh runs",
            requested_runs,
            refresh_runs,
        )
    return refresh_runs, base_first_set + (phase_round - 1) * refresh_runs


def _throughput_benchmark_id(benchmark: Any) -> str:
    name = getattr(benchmark, "benchmark_name", None)
    return normalize_benchmark_id(name) if isinstance(name, str) else ""


def _legacy_throughput_run_config(benchmark: Any, benchmark_id: str, options: dict[str, Any]) -> dict[str, Any]:
    run_config = dict(options)
    for legacy, current in (("base_seed", "seed"), ("stream_timeout", "stream_timeout_seconds")):
        if legacy in run_config:
            run_config.setdefault(current, run_config.pop(legacy))
    if run_config.pop("enable_validation", True) is False:
        run_config.setdefault("validation_mode", "disabled")
    run_config.setdefault("scale_factor", getattr(benchmark, "scale_factor", 1.0))
    run_config["benchmark_name"] = benchmark_id
    return run_config


def _public_power_run_config(benchmark_id: str, fixed: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    run_config = dict(options)
    fixed = {**fixed, "benchmark_name": benchmark_id, "test_execution_type": "power"}
    for name, value in fixed.items():
        if run_config.get(name, value) != value:
            raise ValueError(f"run_power_test uses {name}={value!r}; got {run_config[name]!r}")
    if run_config.get("official"):
        raise ValueError("run_power_test does not make official runs; use `benchbox run --official`")
    if run_config.pop("warm_up", True) is False:
        run_config.setdefault("warm_up_iterations", 0)
    if run_config.pop("validation", True) is False:
        run_config.setdefault("validation_mode", "disabled")
    run_config.update(fixed)
    del run_config["dialect"]
    return run_config


def _row_count_validation_requested(run_config: dict) -> bool:
    from benchbox.core.expected_results.models import ValidationMode
    from benchbox.core.expected_results.tpcds_results import parse_validation_mode

    return parse_validation_mode(run_config.get("validation_mode")) is not ValidationMode.SKIP


def _power_row_count_validation_requested(run_config: dict) -> bool:
    from benchbox.core.expected_results import has_row_count_provider
    from benchbox.core.validation.stream_checks import canonical_benchmark, reference_registry_key

    benchmark_name = run_config.get("benchmark_name") or ""
    provider_key = canonical_benchmark(benchmark_name) or reference_registry_key(benchmark_name)
    return _row_count_validation_requested(run_config) and has_row_count_provider(provider_key)


def _format_throughput_metric(result: Any) -> str:
    if result.throughput_at_size is None:
        return "Throughput@Size not reported (query_subset runs are not TPC-compliant)"
    return f"Throughput@Size = {result.throughput_at_size:.2f}"


def _describe_stream_timeout(cfg: Any, run_config: dict) -> str:
    if cfg.stream_timeout == 0 and run_config.get("stream_timeout_seconds") is None:
        return "Stream timeout: no timeout (not set)"
    timeout = "no timeout" if cfg.stream_timeout == 0 else f"{cfg.stream_timeout}s"
    source = run_config.get("stream_timeout_source") or "run option"
    return f"Stream timeout: {timeout} ({source})"


def _throughput_row_status(query_result: dict[str, Any]) -> str:
    if query_result.get("timed_out"):
        return TIMED_OUT_QUERY_STATUS
    return "SUCCESS" if query_result.get("success") else "FAILED"


def _throughput_config_options(run_config: dict) -> dict[str, Any]:
    options: dict[str, Any] = {
        "verbose": run_config.get("verbose", False),
        "cancel_on_timeout": bool(run_config.get("cancel_on_timeout", False)),
    }
    timeout = run_config.get("stream_timeout_seconds")
    if timeout is not None:
        if int(timeout) < 0:
            raise ValueError(f"stream_timeout_seconds must be >= 0 (0 disables the timeout); got {timeout}")
        options["stream_timeout"] = int(timeout)
    query_subset = run_config.get("query_subset")
    if query_subset:
        options["query_subset"] = [str(query_id) for query_id in query_subset]
    seed = run_config.get("seed")
    if seed is not None:
        options["base_seed"] = int(seed)
    return options


def _greybeam_routed(adapter: Any) -> bool:
    return is_greybeam_gateway(getattr(getattr(adapter, "gateway_endpoint", None), "name", None))


def _enter_plan_phase(adapter: Any, phase_key: str, labels: dict[str, Any]) -> Any:
    adapter._plan_capture_phase = phase_key
    return labels[phase_key]


class _CapturedPlan(NamedTuple):
    plan: Any
    fingerprint: str | None
    capture_ms: float | None
    normalized_fingerprint: str | None = None


class TestDriversMixin:
    def _make_power_connection_adapter(self, connection: Any, benchmark_id: str, scale_factor: float):
        connection_adapter = PlatformAdapterConnection(_make_stream_cursor(connection), self)
        connection_adapter.benchmark_type = benchmark_id
        connection_adapter.scale_factor = scale_factor
        return connection_adapter

    def _make_borrowed_power_connection_adapter(self, connection: Any, benchmark_id: str, scale_factor: float):
        connection_adapter = self._make_power_connection_adapter(connection, benchmark_id, scale_factor)
        if connection_adapter.connection is connection:
            connection_adapter.close = lambda: None
        return connection_adapter

    def _make_direct_power_connection_adapter(self, connection: Any, benchmark_id: str, scale_factor: float):
        connection_adapter = PlatformAdapterConnection(connection, self)
        connection_adapter.benchmark_type = benchmark_id
        connection_adapter.scale_factor = scale_factor
        return connection_adapter

    def _make_tpch_refresh_connection_adapter(self, connection: Any, scale_factor: float):
        stream_connection = open_stream_connection(self, connection, "olap")
        if stream_connection is connection:
            raise RuntimeError("TPC-H refresh functions require a separate database session")
        connection_adapter = PlatformAdapterConnection(stream_connection, self, maintenance_mode=True)
        connection_adapter.benchmark_type = "tpch"
        connection_adapter.scale_factor = scale_factor
        return connection_adapter

    def _execute_tpch_power_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        from benchbox.core.tpch.platform_power import execute_tpch_power_test

        return execute_tpch_power_test(
            self,
            benchmark,
            connection,
            run_config,
            make_connection_adapter=self._make_direct_power_connection_adapter,
            make_refresh_connection_adapter=self._make_tpch_refresh_connection_adapter,
            console=quiet_console,
        )

    def _execute_generic_power_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        console = quiet_console

        iterations = run_config.get("iterations", GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS)
        warm_up_iterations = run_config.get("warm_up_iterations", GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS)
        fail_fast = run_config.get("power_fail_fast", False)
        run_config.get("verbose", False)

        benchmark_name = run_config.get("benchmark_name", "")
        scale_factor = run_config.get("scale_factor", getattr(benchmark, "scale_factor", 1.0))

        console.print(f"[green]Running {benchmark_name} Power Test (Scale Factor: {scale_factor})[/green]")
        console.print(f"[green]Warm-up runs: {warm_up_iterations}, Measurement runs: {iterations}[/green]")

        all_measurement_results = []
        dialect_queries = self._get_dialect_queries(
            benchmark,
            benchmark_slug=benchmark_name,
            connection=connection,
        )

        for i in range(warm_up_iterations):
            if run_stop_requested():
                break
            console.print(f"[cyan]--- Warm-up Run {i + 1}/{warm_up_iterations} ---[/cyan]")
            with unmeasured_statements():
                warmup_results = self._execute_all_queries(benchmark, connection, run_config, dialect_queries)
            for result in warmup_results:
                result["iteration"] = 0
                result["stream_id"] = 0
                result["run_type"] = "warmup"
                all_measurement_results.append(result)

        for i in range(iterations):
            if run_stop_requested():
                break
            console.print(f"[cyan]--- Measurement Run {i + 1}/{iterations} ---[/cyan]")
            iteration_results = self._execute_all_queries(benchmark, connection, run_config, dialect_queries)

            for result in iteration_results:
                result["iteration"] = i + 1
                result["stream_id"] = i + 1
                result["run_type"] = "measurement"

            all_measurement_results.extend(iteration_results)

            successful = sum(1 for r in iteration_results if r.get("status") == "SUCCESS")
            if iteration_results and successful == 0:
                console.print("[yellow]⚠️  All queries failed - aborting remaining measurement runs[/yellow]")
                break
            if fail_fast and successful < len(iteration_results):
                console.print(
                    "[yellow]⚠️  Query failures detected (fail_fast enabled) - aborting remaining runs[/yellow]"
                )
                break

        if all_measurement_results:
            total_queries = len([r for r in all_measurement_results if r.get("iteration") == 1])
            successful = len([r for r in all_measurement_results if r.get("status") == "SUCCESS"])
            total_exec = len(all_measurement_results)
            success_rate = (successful / total_exec * 100) if total_exec > 0 else 0

            console.print("[green]✅ Power Test completed[/green]")
            console.print(f"  Queries: {total_queries}, Iterations: {iterations}")
            console.print(f"  Total executions: {total_exec}, Successful: {successful}")
            console.print(f"  Success rate: {success_rate:.1f}%")

        return all_measurement_results

    def _execute_tpcds_power_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        from benchbox.core.tpcds.platform_power import execute_tpcds_power_test

        return execute_tpcds_power_test(
            self,
            benchmark,
            connection,
            run_config,
            make_connection_adapter=self._make_borrowed_power_connection_adapter,
            console=quiet_console,
        )

    def _execute_tpcdi_power_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        from benchbox.core.tpcdi.platform_power import execute_tpcdi_power_test

        return execute_tpcdi_power_test(self, benchmark, connection, run_config, console=quiet_console)

    def _throughput_start_boundary(self, run_config: dict) -> tuple[float, str] | None:
        if run_config.get("_phase_round", 1) != 2 or not self._last_maintenance_test_result:
            return None
        operations = self._last_maintenance_test_result["operations"]
        last = max(operations, key=lambda operation: operation.end_time, default=None)
        return (last.end_time, last.ended_at) if last and last.end_time else None

    def _execute_tpcds_throughput_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        from benchbox.core.expected_results.tpcds_results import parse_validation_mode, set_config_validation_mode
        from benchbox.core.tpcds.throughput_test import TPCDSThroughputTest, TPCDSThroughputTestConfig

        console = quiet_console

        try:
            scale_factor = run_config.get("scale_factor", 1.0)
            validation_mode = run_config.get("validation_mode")
            num_streams = requested_stream_count(run_config)
            verbose = run_config.get("verbose", False)

            run_validation_mode = parse_validation_mode(validation_mode)
            set_config_validation_mode(validation_mode)

            console.print(
                f"[green]Running TPC-DS Throughput Test (Scale Factor: {scale_factor}, Streams: {num_streams})[/green]"
            )

            require_throughput_stream_capability(self, platform_name=self.platform_name, connection=connection)

            def connection_factory():
                stream_connection = open_stream_connection(self, connection, run_config.get("benchmark_type", "olap"))
                conn_wrapper = PlatformAdapterConnection(
                    stream_connection,
                    self,
                    validation_mode=run_validation_mode,
                )
                conn_wrapper.benchmark_type = "tpcds"
                conn_wrapper.scale_factor = scale_factor
                return conn_wrapper

            throughput_test = TPCDSThroughputTest(
                benchmark=benchmark,
                connection_factory=connection_factory,
                scale_factor=scale_factor,
                num_streams=num_streams,
                verbose=verbose,
                dialect=self._query_target("tpcds"),
            )

            cfg = TPCDSThroughputTestConfig(
                scale_factor=scale_factor,
                num_streams=num_streams,
                first_stream_id=throughput_round_stream_ids(num_streams, run_config.get("_phase_round", 1)).start,
                start_boundary=self._throughput_start_boundary(run_config),
                data_refreshed=bool(run_config.get("_data_refreshed")),
                official=bool(run_config.get("official")),
                **_throughput_config_options(run_config),
            )
            console.print(f"[dim]{_describe_stream_timeout(cfg, run_config)}[/dim]")
            throughput_test_result = throughput_test.run(config=cfg)

            finalize_throughput_metrics(throughput_test_result, num_streams, cfg.query_subset)

            if self.very_verbose:
                with contextlib.suppress(Exception):
                    console.print(
                        f"[dim]Target dialect: {getattr(self, 'get_target_dialect', lambda: 'standard')()} | Detailed per-query results:[/dim]"
                    )
                for stream_result in throughput_test_result.stream_results:
                    for qr in stream_result.query_results:
                        qname = f"q{qr.get('query_id')}"
                        dur = qr.get("execution_time_seconds", 0.0)
                        status = "SUCCESS" if qr.get("success") else "FAILED"
                        rows = qr.get("result_count", 0)
                        console.print(
                            f"  • {qname} [stream {stream_result.stream_id}]: {dur:.2f}s, {status}, rows={rows}"
                        )

            self._last_throughput_test_result = throughput_test_result

            if throughput_test_result.success:
                console.print(
                    f"[green]✅ TPC-DS Throughput Test completed: {_format_throughput_metric(throughput_test_result)}[/green]"
                )
                console.print(
                    f"  Streams executed: {throughput_test_result.streams_executed}, Successful: {throughput_test_result.streams_successful}"
                )
                console.print(f"  Total execution time: {throughput_test_result.total_time:.2f}s")

                for stream_result in throughput_test_result.stream_results:
                    success_rate = stream_result.queries_successful / max(stream_result.queries_executed, 1)
                    console.print(
                        f"  Stream {stream_result.stream_id}: {stream_result.queries_successful}/{stream_result.queries_executed} queries ({success_rate:.1%})"
                    )

            else:
                console.print("[red]❌ TPC-DS Throughput Test failed[/red]")
                for error in throughput_test_result.errors:
                    console.print(f"  Error: {error}")

            query_results = []
            for stream_result in throughput_test_result.stream_results:
                for query_result in stream_result.query_results:
                    platform_result = {
                        "query_id": query_result["query_id"],
                        "execution_time_seconds": query_result["execution_time_seconds"],
                        "status": _throughput_row_status(query_result),
                        "rows_returned": query_result.get("result_count", 0),
                        "test_type": "throughput",
                        "stream_id": stream_result.stream_id,
                    }
                    if not query_result["success"]:
                        platform_result["error"] = query_result.get("error", "Unknown error")
                    propagate_query_execution_metadata(query_result, platform_result)
                    query_results.append(platform_result)

            query_results.extend(timed_out_query_rows(throughput_test_result))
            return query_results

        except Exception as e:
            console.print(f"[red]❌ TPC-DS Throughput Test failed: {e}[/red]")
            self._last_throughput_test_result = None
            return [
                {
                    "query_id": "throughput_test_error",
                    "execution_time_seconds": 0.0,
                    "status": "FAILED",
                    "rows_returned": 0,
                    "error": str(e),
                    "test_type": "throughput",
                }
            ]

    def _execute_tpch_throughput_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        from benchbox.core.tpch.throughput_test import (
            TPCHThroughputTest,
            TPCHThroughputTestConfig,
        )

        console = quiet_console

        try:
            scale_factor = run_config.get("scale_factor", 1.0)
            tpch_run = run_config.get("_tpch_run", 1)
            num_streams = requested_stream_count(run_config)
            verbose = run_config.get("verbose", False)

            console.print(
                f"[green]Running TPC-H Throughput Test (Scale Factor: {scale_factor}, Streams: {num_streams})[/green]"
            )

            require_throughput_stream_capability(self, platform_name=self.platform_name, connection=connection)
            benchmark_type = run_config.get("benchmark_type", "olap")

            validate_row_counts = _row_count_validation_requested(run_config)

            def connection_factory():
                stream_connection = open_stream_connection(self, connection, benchmark_type)
                conn_wrapper = PlatformAdapterConnection(stream_connection, self)
                conn_wrapper._validate_row_count = validate_row_counts
                conn_wrapper.benchmark_type = "tpch"
                conn_wrapper.scale_factor = scale_factor
                return conn_wrapper

            refresh_enabled = (
                run_config.get("tpch_refresh_functions", getattr(benchmark, "tpch_refresh_functions", False)) is True
            )
            refresh_connection_factory = None
            if refresh_enabled:
                from benchbox.core.tpch.refresh import require_refresh_support

                require_refresh_support(self)

                def refresh_connection_factory():
                    stream_connection = open_stream_connection(self, connection, benchmark_type)
                    if stream_connection is connection:
                        raise RuntimeError("TPC-H refresh functions require a separate database session")
                    connection_wrapper = PlatformAdapterConnection(stream_connection, self, maintenance_mode=True)
                    connection_wrapper.benchmark_type = "tpch"
                    connection_wrapper.scale_factor = scale_factor
                    return connection_wrapper

            throughput_test = TPCHThroughputTest(
                benchmark=benchmark,
                connection_factory=connection_factory,
                scale_factor=scale_factor,
                num_streams=num_streams,
                verbose=verbose,
                dialect=self.get_target_dialect(),
                refresh_enabled=refresh_enabled,
                refresh_first_set=run_config.get(
                    "tpch_refresh_first_set", getattr(benchmark, "tpch_refresh_first_set", 1)
                ),
                refresh_connection_factory=refresh_connection_factory,
            )

            cfg = TPCHThroughputTestConfig(
                scale_factor=scale_factor,
                num_streams=num_streams,
                refresh_functions=refresh_enabled,
                refresh_first_set=run_config.get(
                    "tpch_refresh_first_set", getattr(benchmark, "tpch_refresh_first_set", 1)
                ),
                official=bool(run_config.get("official")),
                first_stream_id=throughput_round_stream_ids(num_streams, tpch_run).start,
                run=tpch_run,
                **_throughput_config_options(run_config),
            )
            console.print(f"[dim]{_describe_stream_timeout(cfg, run_config)}[/dim]")
            throughput_test_result = throughput_test.run(config=cfg)

            finalize_throughput_metrics(throughput_test_result, num_streams, cfg.query_subset)
            self._last_throughput_test_result = throughput_test_result

            if throughput_test_result.success:
                console.print(
                    f"[green]✅ TPC-H Throughput Test completed: {_format_throughput_metric(throughput_test_result)}[/green]"
                )
                console.print(
                    f"  Streams executed: {throughput_test_result.streams_executed}, Successful: {throughput_test_result.streams_successful}"
                )
                console.print(f"  Total execution time: {throughput_test_result.total_time:.2f}s")
            else:
                console.print("[red]❌ TPC-H Throughput Test failed[/red]")
                for error in throughput_test_result.errors:
                    console.print(f"  Error: {error}")

            query_results = []
            for stream_result in throughput_test_result.stream_results:
                for qr in stream_result.query_results:
                    platform_result = {
                        "query_id": qr.get("query_id"),
                        "execution_time_seconds": qr.get("execution_time_seconds", 0.0),
                        "status": _throughput_row_status(qr),
                        "rows_returned": qr.get("result_count", 0),
                        "test_type": "throughput",
                        "stream_id": stream_result.stream_id,
                    }
                    if not qr.get("success"):
                        platform_result["error"] = qr.get("error", "Unknown error")
                    propagate_query_execution_metadata(qr, platform_result)
                    query_results.append(platform_result)

            query_results.extend(timed_out_query_rows(throughput_test_result))
            if tpch_run == 2:
                for row in query_results:
                    row["run"] = 2
            return query_results

        except Exception as e:
            console.print(f"[red]❌ TPC-H Throughput Test failed: {e}[/red]")
            self._last_throughput_test_result = None
            return [
                {
                    "query_id": "throughput_test_error",
                    "execution_time_seconds": 0.0,
                    "status": "FAILED",
                    "rows_returned": 0,
                    "error": str(e),
                    "test_type": "throughput",
                    **({"run": 2} if run_config.get("_tpch_run", 1) == 2 else {}),
                }
            ]

    def _execute_tpcds_maintenance_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:

        from benchbox.core.results.maintenance_method import MAINTENANCE_METHOD
        from benchbox.core.tpcds.maintenance_test import (
            TPCDSMaintenanceTest,
            TPCDSMaintenanceTestConfig,
            maintenance_unsupported_reason,
        )

        console = quiet_console

        unsupported_reason = maintenance_unsupported_reason(self)
        if unsupported_reason is not None:
            console.print(f"[yellow]TPC-DS Maintenance Test skipped: {unsupported_reason}[/yellow]")
            return [
                {
                    "query_id": "maintenance_not_supported",
                    "execution_time_seconds": 0.0,
                    "status": "SKIPPED",
                    "rows_returned": 0,
                    "error": unsupported_reason,
                    "test_type": "maintenance",
                }
            ]

        self._last_maintenance_test_result = None
        self._plan_capture_checkpoint(connection)

        try:
            scale_factor = run_config.get("scale_factor", 1.0)
            verbose = run_config.get("verbose", False)
            output_dir = run_config.get("output_dir", Path.cwd() / "tpcds_maintenance_test")

            console.print(f"[green]Running TPC-DS Maintenance Test (Scale Factor: {scale_factor})[/green]")

            benchmark_type = run_config.get("benchmark_type", "olap")

            def connection_factory():
                stream_connection = open_stream_connection(self, connection, benchmark_type)
                conn_wrapper = PlatformAdapterConnection(stream_connection, self, maintenance_mode=True)
                conn_wrapper.benchmark_type = "tpcds"
                conn_wrapper.scale_factor = scale_factor
                return conn_wrapper

            maintenance_test = TPCDSMaintenanceTest(
                benchmark=benchmark,
                connection_factory=connection_factory,
                scale_factor=scale_factor,
                output_dir=Path(output_dir),
                verbose=verbose,
                dialect=self.get_target_dialect(),
            )

            refresh_runs, first_refresh_set = _refresh_window(run_config, benchmark)
            maintenance_test_result = maintenance_test.run(
                TPCDSMaintenanceTestConfig(
                    scale_factor=scale_factor,
                    refresh_runs=refresh_runs,
                    first_refresh_set=first_refresh_set,
                    validate_integrity=run_config.get("validate_integrity", True),
                    verbose=verbose,
                    output_dir=maintenance_test.output_dir,
                    seed=run_config.get("seed"),
                )
            )

            self._last_maintenance_test_result = maintenance_test_result
            if maintenance_test_result["success"]:
                console.print("[green]✅ TPC-DS Maintenance Test completed[/green]")
                console.print(f"  Maintenance method: {MAINTENANCE_METHOD}")
                console.print(f"  Insert functions: {maintenance_test_result['insert_operations']}")
                console.print(f"  Delete functions: {maintenance_test_result['delete_operations']}")
                console.print(
                    f"  Total functions: {maintenance_test_result['total_operations']}, Successful: {maintenance_test_result['successful_operations']}"
                )
                console.print(f"  Total execution time: {maintenance_test_result['total_time']:.2f}s")
                console.print(f"  Throughput: {maintenance_test_result['overall_throughput']:.2f} ops/sec")

            else:
                console.print("[red]❌ TPC-DS Maintenance Test failed[/red]")
                for error in maintenance_test_result["errors"]:
                    console.print(f"  Error: {error}")

            query_results = []
            for operation in maintenance_test_result["operations"]:
                platform_result = {
                    "query_id": operation.function,
                    "execution_time_seconds": operation.duration,
                    "status": TIMED_OUT_QUERY_STATUS
                    if operation.timed_out
                    else ("SUCCESS" if operation.success else "FAILED"),
                    "rows_returned": operation.rows_affected,
                    "test_type": "maintenance",
                    "operation_type": operation.operation_type,
                    "table_name": operation.table_name,
                    "row_count_validation": maintenance_row_count_validation(operation.rows_affected),
                }
                if not operation.success:
                    platform_result["error"] = operation.error or "Unknown error"
                query_results.append(platform_result)

            if (
                not maintenance_test_result["success"]
                and not maintenance_test_result.get("stopped_at_time_limit")
                and not any(row["status"] in {"FAILED", TIMED_OUT_QUERY_STATUS} for row in query_results)
            ):
                query_results.append(
                    {
                        "query_id": "maintenance_test_error",
                        "execution_time_seconds": 0.0,
                        "status": "FAILED",
                        "rows_returned": 0,
                        "error": "; ".join(maintenance_test_result["errors"]) or "Maintenance Test failed",
                        "test_type": "maintenance",
                    }
                )

            maintenance_test_result["query_row_count"] = len(query_results)
            return query_results

        except Exception as e:
            console.print(f"[red]❌ TPC-DS Maintenance Test failed: {e}[/red]")
            return [
                {
                    "query_id": "maintenance_test_error",
                    "execution_time_seconds": 0.0,
                    "status": "FAILED",
                    "rows_returned": 0,
                    "error": str(e),
                    "test_type": "maintenance",
                }
            ]

    def _execute_tpch_maintenance_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:

        from benchbox.core.tpch.maintenance_test import TPCHMaintenanceTest
        from benchbox.core.tpch.refresh import refresh_unsupported_reason

        console = quiet_console

        unsupported_reason = refresh_unsupported_reason(self)
        if unsupported_reason is not None:
            console.print(f"[yellow]TPC-H Maintenance Test skipped: {unsupported_reason}[/yellow]")
            return [
                {
                    "query_id": "maintenance_not_supported",
                    "execution_time_seconds": 0.0,
                    "status": "SKIPPED",
                    "rows_returned": 0,
                    "error": unsupported_reason,
                    "test_type": "maintenance",
                }
            ]

        self._plan_capture_checkpoint(connection)

        try:
            scale_factor = run_config.get("scale_factor", 1.0)
            verbose = run_config.get("verbose", False)
            maintenance_pairs = run_config.get("maintenance_pairs", 1)
            rf1_interval = run_config.get("rf1_interval", 0.0)
            rf2_interval = run_config.get("rf2_interval", 0.0)
            validate_integrity = run_config.get("validate_integrity", True)
            first_set = run_config.get("tpch_refresh_first_set", getattr(benchmark, "tpch_refresh_first_set", 1))
            output_dir = run_config.get("output_dir", Path.cwd() / "tpch_maintenance_test")

            console.print(f"[green]Running TPC-H Maintenance Test (Scale Factor: {scale_factor})[/green]")

            benchmark_type = run_config.get("benchmark_type", "olap")

            def connection_factory():
                stream_connection = open_stream_connection(self, connection, benchmark_type)
                conn_wrapper = PlatformAdapterConnection(stream_connection, self, maintenance_mode=True)
                conn_wrapper.benchmark_type = "tpch"
                conn_wrapper.scale_factor = scale_factor
                return conn_wrapper

            maintenance_test = TPCHMaintenanceTest(
                connection_factory=connection_factory,
                scale_factor=scale_factor,
                output_dir=Path(output_dir) if isinstance(output_dir, str) else output_dir,
                verbose=verbose,
                first_set=first_set,
                backend=resolve_bound_backend(benchmark, run_config),
            )

            result = maintenance_test.run_maintenance_test(
                maintenance_pairs=maintenance_pairs,
                concurrent_with_queries=False,
                rf1_interval=rf1_interval,
                rf2_interval=rf2_interval,
                validate_integrity=validate_integrity,
            )

            if result.success:
                console.print("[green]✅ TPC-H Maintenance Test completed[/green]")
                console.print(
                    f"  Operations: {result.total_operations}, Successful: {result.successful_operations}, Failed: {result.failed_operations}"
                )
                console.print(
                    f"  Total time: {result.total_time:.2f}s, Overall throughput: {result.overall_throughput:.2f} ops/s"
                )
            else:
                console.print("[red]❌ TPC-H Maintenance Test failed[/red]")
                for err in result.errors:
                    console.print(f"  Error: {err}")

            query_results = []
            for op in result.operations:
                query_results.append(
                    {
                        "query_id": op.operation_type,
                        "execution_time_seconds": op.duration,
                        "status": TIMED_OUT_QUERY_STATUS if op.timed_out else ("SUCCESS" if op.success else "FAILED"),
                        "rows_returned": op.rows_affected,
                        "test_type": "maintenance",
                        "row_count_validation": maintenance_row_count_validation(op.rows_affected),
                        **({} if op.success else {"error": getattr(op, "error", None) or "Unknown error"}),
                    }
                )

            return query_results

        except Exception as e:
            console.print(f"[red]❌ TPC-H Maintenance Test failed: {e}[/red]")
            return [
                {
                    "query_id": "maintenance_test_error",
                    "execution_time_seconds": 0.0,
                    "status": "FAILED",
                    "rows_returned": 0,
                    "error": str(e),
                    "test_type": "maintenance",
                }
            ]

    def _execute_queries_by_type(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        results = self._execute_benchmark_phases(benchmark, connection, run_config)
        if not callable(getattr(type(benchmark), "complete_power_test", None)):
            return results
        timing = benchmark.complete_power_test(self, connection)
        if timing is not None:
            self._last_power_workload_timing = timing
        return results

    def _execute_benchmark_phases(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        phase_eligible = (
            bool(getattr(self, "capture_plans", False))
            and getattr(self, "plan_capture_phase_eligible", False)
            and not getattr(self, "dry_run_mode", False)
        )
        self._last_power_workload_timing = None
        if phase_eligible:
            self._plan_capture_phase_active = True
            self._phase_recorded_queries = {}
            self._phase_recorded_frames = {}
            self._captured_plans = {}
        workload_start_time = datetime.now().isoformat()
        workload_start = mono_time()
        try:
            with platform_timing_collections() as collections:
                results = self._dispatch_queries_by_type(benchmark, connection, run_config)
        except BaseException:
            self._phase_recorded_frames = {}
            raise
        finally:
            self._plan_capture_phase = None
            if phase_eligible:
                self._plan_capture_phase_active = False
        workload_duration_ms = int((elapsed_seconds(workload_start) - sum(collections)) * 1000)
        workload_end_time = datetime.now().isoformat()
        effective_type = run_config.get("_effective_execution_type") or run_config.get(
            "test_execution_type", "standard"
        )
        if effective_type in {"standard", "power"} and not results and not self.is_dry_run:
            benchmark_label = run_config.get("benchmark_name") or type(benchmark).__name__
            raise RuntimeError(
                f"{benchmark_label} executed no queries on {self.platform_name}: "
                "the benchmark has no runnable queries for this platform or selection"
            )
        if effective_type in {"standard", "power"} and not self.is_dry_run:
            self._last_power_workload_timing = (workload_start_time, workload_end_time, workload_duration_ms)

        try:
            if not self._contain_outstanding_throughput_work(run_config):
                return results
            if phase_eligible:
                self._capture_plans_post_measurement(connection, dict(self._phase_recorded_queries), results)
        finally:
            self._phase_recorded_frames = {}
        return results

    def _contain_outstanding_throughput_work(self, run_config: dict[str, Any]) -> bool:
        for attribute in ("_last_throughput_test_result", "_second_throughput_test_result"):
            if not self._contain_throughput_result(getattr(self, attribute, None), run_config):
                return False
        return True

    def _contain_throughput_result(self, result: Any, run_config: dict[str, Any]) -> bool:
        if not getattr(result, "outstanding_stream_ids", None):
            return True

        try:
            cleanup_timeout = float(run_config.get("stream_cleanup_timeout_seconds", 5.0))
        except (TypeError, ValueError):
            cleanup_timeout = 5.0
        cleanup_timeout = max(0.0, cleanup_timeout)

        if await_quiescence(result, timeout=cleanup_timeout):
            return True

        self._post_measurement_contained = True
        self._contained_throughput_result = result
        return False

    def _dispatch_queries_by_type(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        test_execution_type = run_config.get("test_execution_type", "standard")
        if normalize_benchmark_id(self._resolve_benchmark_slug(benchmark, run_config)) == "tpcds_obt":
            from benchbox.core.tpc_spec import require_obt_sql_power

            require_obt_sql_power(test_execution_type, run_config.get("options"))
        self._plan_capture_phase = "power" if test_execution_type == "standard" else test_execution_type

        if test_execution_type == "power":
            return self._ensure_query_results_run_type(
                self._label_power_rows(self._execute_power_test(benchmark, connection, run_config))
            )
        elif test_execution_type == "throughput":
            return self._ensure_query_results_run_type(self._execute_throughput_test(benchmark, connection, run_config))
        elif test_execution_type == "maintenance":
            return self._ensure_query_results_run_type(
                self._execute_maintenance_test(benchmark, connection, run_config)
            )
        elif test_execution_type == "combined":
            return self._ensure_query_results_run_type(self._execute_combined_test(benchmark, connection, run_config))
        else:
            return self._ensure_query_results_run_type(self._execute_power_fallback(benchmark, connection, run_config))

    def _execute_power_fallback(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        self._plan_capture_phase = "power"
        with self._power_generation_context(benchmark, run_config):
            return self._label_power_rows(self._execute_all_queries(benchmark, connection, run_config))

    def _power_generation_context(self, benchmark, run_config: dict):
        if normalize_benchmark_id(self._resolve_benchmark_slug(benchmark, run_config)) != "tpcds_obt":
            return contextlib.nullcontext()
        from benchbox.core.validation.stream_checks import QueryGeneration, query_generation_context

        return query_generation_context(QueryGeneration(seed=run_config.get("seed")))

    @staticmethod
    def _label_power_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for row in rows:
            if isinstance(row, dict):
                row.setdefault("test_type", "power")
        return rows

    @staticmethod
    def _infer_query_result_run_type(result: dict[str, Any]) -> str:
        explicit_run_type = result.get("run_type")
        if explicit_run_type:
            return str(explicit_run_type)

        if result.get("is_warmup"):
            return QUERY_RUN_TYPE_WARMUP

        iteration = result.get("iteration")
        if iteration is not None:
            with contextlib.suppress(TypeError, ValueError):
                if int(iteration) == 0:
                    return QUERY_RUN_TYPE_WARMUP

        return QUERY_RUN_TYPE_MEASUREMENT

    @staticmethod
    def _ensure_query_results_run_type(query_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for result in query_results:
            if isinstance(result, dict) and ("run_type" not in result or not result.get("run_type")):
                result["run_type"] = TestDriversMixin._infer_query_result_run_type(result)
        return query_results

    @staticmethod
    def _resolve_benchmark_slug(benchmark, run_config: dict) -> str:
        return run_config.get("benchmark_name") or ""

    def _execute_power_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        benchmark_name = self._resolve_benchmark_slug(benchmark, run_config)
        benchmark_id = normalize_benchmark_id(benchmark_name)

        harness = resolve_power_harness(benchmark_id)
        if harness is not None:
            return getattr(self, harness.adapter_method)(benchmark, connection, run_config)
        with self._power_generation_context(benchmark, run_config):
            return self._execute_generic_power_test(benchmark, connection, run_config)

    def _unsupported_sql_mode(
        self, benchmark: Any, connection: Any, run_config: dict, benchmark_name: str, mode: str
    ) -> list[dict[str, Any]]:
        if normalize_benchmark_id(benchmark_name) == "tpcds_obt":
            raise ValueError(f"TPC-DS OBT does not support SQL {mode} tests; request power instead")
        quiet_console.print(f"[yellow]⚠️ {mode.title()} test not supported for benchmark: {benchmark_name}[/yellow]")
        quiet_console.print("[yellow]  Falling back to standard query execution[/yellow]")
        run_config["_effective_execution_type"] = "power"
        return self._execute_power_fallback(benchmark, connection, run_config)

    def _execute_throughput_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        benchmark_name = self._resolve_benchmark_slug(benchmark, run_config)
        benchmark_id = normalize_benchmark_id(benchmark_name)

        harness = resolve_throughput_harness(benchmark_id)
        if harness is not None:
            return getattr(self, harness.adapter_method)(benchmark, connection, run_config)
        return self._unsupported_sql_mode(benchmark, connection, run_config, benchmark_name, "throughput")

    def _execute_maintenance_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        if _greybeam_routed(self):
            raise_greybeam_maintenance_unsupported()

        benchmark_name = self._resolve_benchmark_slug(benchmark, run_config)
        benchmark_id = normalize_benchmark_id(benchmark_name)

        harness = resolve_maintenance_harness(benchmark_id)
        if harness is not None:
            return getattr(self, harness.adapter_method)(benchmark, connection, run_config)
        return self._unsupported_sql_mode(benchmark, connection, run_config, benchmark_name, "maintenance")

    def _execute_combined_test(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        console = quiet_console
        requested_phases = set((run_config.get("options") or {}).get("requested_phases") or [])
        if not requested_phases:
            requested_phases = {"power", "throughput", "maintenance"}
        skip_maintenance = _greybeam_routed(self) and "maintenance" in requested_phases
        if skip_maintenance and (run_config.get("options") or {}).get("requested_phases"):
            raise_greybeam_maintenance_unsupported()

        benchmark_name = self._resolve_benchmark_slug(benchmark, run_config)
        benchmark_id = normalize_benchmark_id(benchmark_name)

        combined = resolve_combined_harness(benchmark_id)
        if combined is None:
            return self._unsupported_sql_mode(benchmark, connection, run_config, benchmark_name, "combined")

        console.print(f"[blue]Running combined {combined.label} test[/blue]")

        all_results: list[dict[str, Any]] = []
        labels = {
            "power": ("Power Test", combined.power_method),
            "throughput": ("Throughput Test", combined.throughput_method),
            "maintenance": ("Maintenance Test", combined.maintenance_method),
        }
        official_plan = _official_combined_plan(combined, run_config, requested_phases, spec_order=not skip_maintenance)
        plan = _combined_phase_plan(combined, requested_phases, spec_order=not skip_maintenance, official=official_plan)
        result_attrs = {
            "throughput": "_last_throughput_test_result",
            "maintenance": "_last_maintenance_test_result",
            **({"power": "_last_power_test_result"} if official_plan else {}),
        }
        recorded: dict[tuple[str, int], Any] = {}
        data_refreshed = False
        for phase_key, phase_round in plan:
            if run_stop_requested():
                break
            phase_label, method_name = _enter_plan_phase(self, phase_key, labels)
            phase_config = run_config
            if phase_round is not None:
                phase_label = f"{phase_label} {phase_round}"
                phase_config = _round_phase_config(run_config, benchmark, phase_round, official_plan)
            if data_refreshed:
                phase_config = {**phase_config, "_data_refreshed": True}
            if phase_key == "maintenance" and skip_maintenance:
                warning = (
                    "Maintenance Test skipped: the greybeam gateway does not reflect refresh writes in its "
                    "CDC-fed Iceberg replica; pass --phases without maintenance to silence this warning"
                )
                console.print(f"[bold red]WARNING: {warning}[/bold red]")
                self.logger.warning(warning)
                all_results.append(
                    {
                        "query_id": "maintenance_skipped",
                        "execution_time_seconds": 0.0,
                        "status": "SKIPPED",
                        "rows_returned": 0,
                        "error": warning,
                        "test_type": "maintenance",
                        "maintenance_skipped": True,
                    }
                )
                continue
            gated = _phase_waits_for_throughput(phase_key, phase_round, official_plan)
            if gated:
                prior = [
                    recorded[key] for key in sorted(recorded) if key[0] == "throughput" and recorded[key] is not None
                ]
                current = getattr(self, "_last_throughput_test_result", None)
                if current is not None and all(current is not result for result in prior):
                    prior.append(current)
                boundary = next(
                    (decision for decision in map(check_phase_boundary, prior) if not decision.proceed),
                    check_phase_boundary(None),
                )
                if not boundary.proceed:
                    phase_name = labels[phase_key][0]
                    refusal = f"{phase_name} refused: {boundary.reason}"
                    console.print(f"[red]❌ {refusal}[/red]")
                    all_results.append(
                        {
                            "query_id": f"{phase_key}_test_contained",
                            "execution_time_seconds": 0.0,
                            "status": "FAILED",
                            "rows_returned": 0,
                            "error": refusal,
                            "test_type": phase_key,
                            "contained": True,
                            "outstanding_stream_ids": list(boundary.outstanding_stream_ids),
                            **({"run": 2} if official_plan and phase_round == 2 else {}),
                        }
                    )
                    continue
            if phase_round is not None and phase_key in result_attrs:
                setattr(self, result_attrs[phase_key], None)
            console.print(f"[cyan]Phase: {phase_label}[/cyan]")
            phase_results = getattr(self, method_name)(benchmark, connection, phase_config)
            all_results.extend(phase_results)
            if phase_key == "maintenance" and any(
                result.get("test_type") == "maintenance" and result.get("query_id") != "maintenance_not_supported"
                for result in phase_results
            ):
                data_refreshed = True
            if phase_round is not None and phase_key in result_attrs:
                recorded[(phase_key, phase_round)] = getattr(self, result_attrs[phase_key], None)
        if recorded:
            self._second_throughput_test_result = recorded.get(("throughput", 2))
            self._second_maintenance_test_result = recorded.get(("maintenance", 2))
            self._last_throughput_test_result = recorded.get(("throughput", 1))
            self._last_maintenance_test_result = recorded.get(("maintenance", 1))
            self._second_power_test_result = recorded.get(
                ("power", 2), getattr(self, "_second_power_test_result", None)
            )
            self._last_power_test_result = recorded.get(("power", 1), getattr(self, "_last_power_test_result", None))
        return all_results

    def _get_runtime_platform_version(self, connection: Any | None) -> str | None:
        if connection is None:
            return None
        try:
            platform_info = self.get_platform_info(connection)
        except Exception:
            return None

        version = platform_info.get("platform_version")
        if version in (None, "", "unknown"):
            return None
        return str(version)

    def _get_dialect_queries(
        self,
        benchmark,
        benchmark_slug: str,
        connection: Any | None = None,
        *,
        strict_translation: bool = False,
    ) -> dict:
        if hasattr(self, "get_target_dialect") and hasattr(benchmark, "get_queries"):
            try:
                import inspect

                sig = inspect.signature(benchmark.get_queries)
                params = sig.parameters
                bench_family_id = normalize_benchmark_id(benchmark_slug) if benchmark_slug else "generic"
                target = self._query_target(bench_family_id)
                bench_family = benchmark_family(bench_family_id)
                base = self.get_tpc_base_dialect(bench_family)
                platform_version = self._get_runtime_platform_version(connection)

                if "dialect" in params and "base_dialect" in params:
                    query_kwargs: dict[str, Any] = {"dialect": target, "base_dialect": base}
                    if "platform_version" in params:
                        query_kwargs["platform_version"] = platform_version
                    return benchmark.get_queries(**query_kwargs)
                elif "dialect" in params:
                    query_kwargs = {"dialect": target}
                    if "platform_version" in params:
                        query_kwargs["platform_version"] = platform_version
                    return benchmark.get_queries(**query_kwargs)
                else:
                    return benchmark.get_queries()
            except (SQLTranslationError, UnknownSqlDialectError):
                raise
            except Exception as exc:
                if strict_translation:
                    raise RuntimeError(
                        f"Dialect query extraction failed for benchmark {benchmark_slug or 'generic'}"
                    ) from exc
                return benchmark.get_queries()
        return benchmark.get_queries()

    def _filter_queries(self, queries: dict, benchmark, benchmark_name: str, run_config: dict) -> dict:
        query_subset = run_config.get("query_subset")
        categories = run_config.get("categories")

        if not isinstance(benchmark, OperationExecutor):
            split_dialect = self.get_target_dialect() if hasattr(self, "get_target_dialect") else "duckdb"
            queries = expand_multi_statement_queries(queries, split_dialect)

        if query_subset and categories:
            raise ValueError(
                "Cannot specify both 'query_subset' and 'categories'. "
                "Use query_subset to select specific queries by ID, or categories to select by category, but not both."
            )

        try:
            if query_subset:
                queries = self._apply_query_subset(queries, query_subset, benchmark_name)
            elif categories:
                filtered_queries = {}
                for category in categories:
                    if hasattr(benchmark, "get_queries_by_category"):
                        cat_queries = benchmark.get_queries_by_category(category)
                        filtered_queries.update((qid, queries[qid]) for qid in cat_queries if qid in queries)
                queries = filtered_queries
        except ValueError as e:
            raise RuntimeError(f"Query filtering failed: {e}") from e

        if hasattr(benchmark, "get_platform_skip_queries"):
            platform_skip = {str(s).strip().lower() for s in benchmark.get_platform_skip_queries(self.platform_name)}
            if platform_skip:
                queries = {qid: sql for qid, sql in queries.items() if str(qid).strip().lower() not in platform_skip}

        if hasattr(benchmark, "get_platform_query_rewrites"):
            for query_id, rewrite in benchmark.get_platform_query_rewrites(self.platform_name).items():
                if query_id in queries:
                    queries = {**queries, query_id: rewrite(queries[query_id])}

        return queries

    def _apply_query_subset(self, queries: dict, query_subset: list, benchmark_name: str) -> dict:

        def _resolve(qid: object) -> list[object]:
            if qid in queries:
                return [qid]
            qid_str = str(qid)
            if qid_str in queries:
                return [qid_str]
            if len(qid_str) > 1 and qid_str[0] in ("Q", "q") and qid_str[1:].isdigit():
                qid_str = qid_str[1:]
                if qid_str in queries:
                    return [qid_str]
            return [
                key
                for key in queries
                if isinstance(key, str) and key.startswith(qid_str) and key[len(qid_str) :] in _STATEMENT_SUFFIXES
            ]

        invalid_queries: list[str] = []
        resolved: list[object] = []
        for i, query_id in enumerate(query_subset):
            actual_keys = _resolve(query_id)
            if not actual_keys:
                invalid_queries.append(str(query_id))
            else:
                resolved.extend(actual_keys)
            if len(invalid_queries) >= 10:
                remaining = len(query_subset) - i - 1
                if remaining > 0:
                    invalid_queries.append(f"...and {remaining} more")
                break

        if invalid_queries:
            available_queries = sorted(str(k) for k in queries.keys())
            if len(available_queries) > 20:
                available_display = ", ".join(available_queries[:20]) + ", ..."
            else:
                available_display = ", ".join(available_queries)
            raise ValueError(
                f"Invalid query IDs specified: {', '.join(invalid_queries)}. "
                f"Available queries for {benchmark_name}: {available_display}"
            )

        ordered_queries = {}
        for actual_key in resolved:
            ordered_queries[actual_key] = queries[actual_key]
        return ordered_queries

    def _execute_single_query(
        self,
        benchmark,
        connection: Any,
        query_id: str,
        query_sql: str,
        benchmark_type: str | None = None,
        validate_row_count: bool = True,
    ) -> dict[str, Any]:
        if isinstance(benchmark, OperationExecutor):
            return self._execute_operation_query(benchmark, connection, query_id)

        scale_factor = getattr(benchmark, "scale_factor", None)
        validator = getattr(benchmark, "validate_query_result", None)
        if callable(validator):
            from benchbox.platforms.base.result_capture import materialized_result_validation

            with materialized_result_validation(validator):
                return self.execute_query(
                    connection,
                    query_sql,
                    query_id,
                    benchmark_type=benchmark_type,
                    scale_factor=scale_factor,
                    validate_row_count=validate_row_count,
                )

        return self.execute_query(
            connection,
            query_sql,
            query_id,
            benchmark_type=benchmark_type,
            scale_factor=scale_factor,
            validate_row_count=validate_row_count,
        )

    def _execute_operation_query(self, benchmark, connection: Any, query_id: str) -> dict[str, Any]:
        if not hasattr(connection, "execute"):
            connection = PlatformAdapterConnection(connection, self)
        op_kwargs: dict[str, Any] = {}
        op_kwargs["platform_key"] = getattr(self, "operation_platform_key", None) or self.get_target_dialect()
        op_kwargs["platform_fallback_key"] = getattr(self, "operation_platform_fallback_key", None)
        op_kwargs["platform_name"] = self.platform_name
        op_kwargs["escape_duckdb_paths"] = self.reads_duckdb_path_patterns
        op_kwargs["allow_third_party_extensions"] = bool(getattr(self, "allow_third_party_extensions", False))

        operation = None
        if hasattr(self, "preprocess_operation_sql") and hasattr(benchmark, "get_operation"):
            with contextlib.suppress(Exception):
                operation = benchmark.get_operation(str(query_id))
        if operation is not None:
            preprocessed = self.preprocess_operation_sql(str(query_id), operation)
            if preprocessed is not None:
                op_kwargs["sql_override"] = preprocessed

        op_result = benchmark.execute_operation(query_id, connection, **op_kwargs)
        op_status = getattr(op_result, "status", None) or ("SUCCESS" if op_result.success else "FAILED")
        if op_status != "FAILED" and op_result.cleanup_warning:
            diagnostic(f"WARNING: {op_result.cleanup_warning}")

        phase_active = getattr(self, "_plan_capture_phase_active", False) and not statements_are_unmeasured()
        executed_sql = getattr(op_result, "executed_sql", None)
        plan_capture_key = None
        if phase_active and op_status == "SUCCESS" and executed_sql and self._plan_capture_in_scope():
            from benchbox.platforms.base.result_capture import _plan_capture_key

            plan_capture_key = _plan_capture_key(query_id, executed_sql)
            with self._plan_capture_lock:
                self._phase_recorded_queries.setdefault(plan_capture_key, executed_sql)

        result: dict[str, Any] = {
            "query_id": str(query_id),
            "status": op_status,
            "execution_time_seconds": op_result.write_duration_ms / 1000.0,
            "rows_returned": op_result.rows_affected if op_result.rows_affected > 0 else 0,
            "error": op_result.error,
            "validation_time": op_result.validation_duration_ms / 1000.0,
            "validation_passed": op_result.validation_passed,
            "cleanup_time": op_result.cleanup_duration_ms / 1000.0,
        }
        if plan_capture_key is not None:
            result["_plan_capture_key"] = plan_capture_key
        if op_result.skip_reason:
            result["skip_reason"] = op_result.skip_reason
        return result

    def _log_query_result(self, result: dict[str, Any], index: int, total: int, query_id: str) -> None:
        console = quiet_console
        status = result.get("status", "SUCCESS")

        if status == "FAILED":
            error_msg = result.get("error", "Unknown error")
            error_preview = error_msg[:80] + "..." if len(error_msg) > 80 else error_msg
            console.print(f"[red]❌ Query {index}/{total}: {query_id} FAILED - {error_preview}[/red]")
        elif status == "VALIDATION_FAILED" or result.get("validation_passed") is False:
            error_msg = result.get("error") or "post-condition validation failed"
            error_preview = error_msg[:80] + "..." if len(error_msg) > 80 else error_msg
            console.print(f"[red]❌ Query {index}/{total}: {query_id} VALIDATION FAILED - {error_preview}[/red]")
        elif status == "SKIPPED":
            skip_reason = result.get("skip_reason") or result.get("error") or "Operation not supported on this platform"
            reason_preview = skip_reason[:80] + "..." if len(skip_reason) > 80 else skip_reason
            console.print(f"[yellow]⏭️ Query {index}/{total}: {query_id} SKIPPED - {reason_preview}[/yellow]")
        else:
            execution_time = result.get("execution_time_seconds", 0)
            rows_returned = result.get("rows_returned", 0)
            time_display = self._format_execution_time(execution_time)
            validation_status = result.get("row_count_validation_status")

            if validation_status == "PASSED":
                console.print(
                    f"[green]✅ Query {index}/{total}: {query_id} completed in {time_display} ({rows_returned:,} rows) [validation: PASSED][/green]"
                )
            elif validation_status == "SKIPPED":
                console.print(
                    f"[green]✅ Query {index}/{total}: {query_id} completed in {time_display} ({rows_returned:,} rows) [validation: SKIPPED][/green]"
                )
            else:
                console.print(
                    f"[green]✅ Query {index}/{total}: {query_id} completed in {time_display} ({rows_returned:,} rows)[/green]"
                )

    def _log_execution_summary(self, results: list[dict[str, Any]], total_queries: int, cancelled: bool) -> None:
        console = quiet_console
        if cancelled:
            console.print(f"[yellow]Benchmark cancelled. Processed {len(results)}/{total_queries} queries.[/yellow]")
            return

        successful = len(
            [r for r in results if r.get("status") == "SUCCESS" and r.get("validation_passed") is not False]
        )
        skipped = len([r for r in results if r.get("status") == "SKIPPED"])
        failed = len(
            [
                r
                for r in results
                if r.get("status") in ("FAILED", "VALIDATION_FAILED") or r.get("validation_passed") is False
            ]
        )
        if failed > 0:
            console.print(
                f"[yellow]Completed {total_queries} queries: {successful} passed, {skipped} skipped, {failed} failed.[/yellow]"
            )
        elif skipped > 0:
            console.print(f"[green]Completed {total_queries} queries: {successful} passed, {skipped} skipped.[/green]")
        else:
            console.print(f"[green]Completed all {total_queries} queries.[/green]")

    def _execute_all_queries(
        self,
        benchmark,
        connection: Any,
        run_config: dict,
        dialect_queries: dict | None = None,
    ) -> list[dict[str, Any]]:

        console = quiet_console

        queries = (
            dialect_queries
            if dialect_queries is not None
            else self._get_dialect_queries(
                benchmark,
                benchmark_slug=run_config.get("benchmark_name", ""),
                connection=connection,
            )
        )
        benchmark_name = run_config.get("benchmark_name", "")
        validate_row_count = _power_row_count_validation_requested(run_config)
        queries = self._filter_queries(queries, benchmark, benchmark_name, run_config)

        results = []
        share_partial_query_results(results, self.stamp_timing_contract)
        total_queries = len(queries)

        cancelled = False

        def signal_handler(sig, frame):
            nonlocal cancelled
            cancelled = True
            console.print("\n[yellow]⚠️️  Cancellation requested. Will stop after current query completes.[/yellow]")
            console.print("[yellow]   Partial results will be saved.[/yellow]")

        original_sigint = signal.signal(signal.SIGINT, signal_handler)
        original_sigterm = None
        if hasattr(signal, "SIGTERM"):
            original_sigterm = signal.signal(signal.SIGTERM, signal_handler)

        try:
            console.print(
                f"[cyan]Running {total_queries} {benchmark_name} queries. Press Ctrl+C to cancel (will stop after current query).[/cyan]"
            )

            for i, (query_id, query_sql) in enumerate(queries.items(), 1):
                if cancelled or stop_requested_before_query(query_id):
                    break

                console.print(f"[blue]Executing query {i}/{total_queries}: {query_id}[/blue]")

                try:
                    result = self._execute_single_query(
                        benchmark,
                        connection,
                        query_id,
                        query_sql,
                        benchmark_type=benchmark_name or None,
                        validate_row_count=validate_row_count,
                    )

                    if "run_type" not in result or not result.get("run_type"):
                        result["run_type"] = QUERY_RUN_TYPE_MEASUREMENT

                    mark_cut_short_query(result)
                    results.append(result)
                    self._log_query_result(result, i, total_queries, query_id)

                except PlanCaptureError:
                    raise
                except Exception as e:
                    error_result = {
                        "query_id": str(query_id),
                        "status": failed_query_status(),
                        "execution_time_seconds": 0.0,
                        "rows_returned": 0,
                        "error": str(e),
                        "run_type": QUERY_RUN_TYPE_MEASUREMENT,
                    }
                    results.append(error_result)
                    console.print(f"[red]❌ Query {i}/{total_queries}: {query_id} failed - {str(e)[:100]}[/red]")

        finally:
            signal.signal(signal.SIGINT, original_sigint)
            if hasattr(signal, "SIGTERM") and original_sigterm is not None:
                signal.signal(signal.SIGTERM, original_sigterm)

        self._log_execution_summary(results, total_queries, cancelled)

        return results

    def _capture_plans_post_measurement(
        self,
        connection: Any,
        queries: dict[str, str],
        results: list[dict[str, Any]],
    ) -> None:
        self._capture_recorded_plans(connection, queries)
        self._attach_captured_plans(results)

    def _capture_recorded_plans(self, connection: Any, queries: dict[str, str]) -> None:
        from benchbox.core.plan_capture_phase import run_plan_capture_phase

        captured = self._ensure_plan_capture_accumulator()
        pending = {key: sql for key, sql in queries.items() if key not in captured}
        if not pending:
            return

        phase = run_plan_capture_phase(
            self,
            pending,
            connection=connection,
            analyze_plans=getattr(self, "analyze_plans", True),
        )

        for capture_key in pending:
            captured[capture_key] = _CapturedPlan(
                plan=phase.plans.get(capture_key),
                fingerprint=phase.fingerprints.get(capture_key),
                capture_ms=phase.per_query_capture_ms.get(capture_key),
                normalized_fingerprint=phase.normalized_fingerprints.get(capture_key),
            )

    def _attach_captured_plans(self, results: list[dict[str, Any]]) -> None:
        from benchbox.platforms.base.result_capture import _plan_capture_public_id

        captured = self._ensure_plan_capture_accumulator()

        by_public_id: dict[str, _CapturedPlan | None] = {}
        for capture_key, entry in captured.items():
            public_id = _plan_capture_public_id(capture_key)
            by_public_id[public_id] = None if public_id in by_public_id else entry

        for result in results:
            if result.get("status") != "SUCCESS" or result.get("run_type") == "warmup":
                result.pop("_plan_capture_key", None)
                continue
            query_id = str(result.get("query_id"))
            row_key = result.pop("_plan_capture_key", None)
            if row_key:
                entry = captured.get(str(row_key))
            elif getattr(self, "plan_capture_scope", None) == PLAN_CAPTURE_SCOPE_POWER:
                entry = None
            else:
                entry = by_public_id.get(query_id)
            if entry is None:
                continue
            if entry.plan is not None:
                entry.plan.query_id = query_id
                result["query_plan"] = entry.plan
                result["plan_fingerprint"] = entry.fingerprint
                if entry.normalized_fingerprint is not None:
                    result["plan_fingerprint_normalized"] = entry.normalized_fingerprint
            if entry.capture_ms is not None:
                result["plan_capture_time_ms"] = entry.capture_ms

    def _ensure_plan_capture_accumulator(self) -> dict[str, _CapturedPlan]:
        captured = getattr(self, "_captured_plans", None)
        if captured is None:
            captured = {}
            self._captured_plans = captured
        return captured

    def _plan_capture_checkpoint(self, connection: Any) -> None:
        if not getattr(self, "_plan_capture_phase_active", False):
            return
        self._capture_recorded_plans(connection, dict(self._phase_recorded_queries))

    def enable_dry_run(self, connection: Any = None) -> None:
        self.dry_run = True
        self.dry_run_mode = True
        self.captured_sql = []
        self.query_counter = 0
        if connection is not None and hasattr(connection, "_default_job_config"):
            default_config = connection._default_job_config
            if hasattr(default_config, "dry_run"):
                default_config.dry_run = True
        self.logger.info("Dry-run mode enabled - SQL will be captured instead of executed")

    def disable_dry_run(self, connection: Any = None) -> None:
        self.dry_run = bool(getattr(self, "_initial_dry_run", False))
        self.dry_run_mode = False
        self._reset_cached_dry_run_state(connection)
        self.logger.info("Dry-run mode disabled - returning to normal execution")

    def _reset_cached_dry_run_state(self, connection: Any = None) -> None:
        if connection is not None and hasattr(connection, "_default_job_config"):
            default_config = connection._default_job_config
            if hasattr(default_config, "dry_run"):
                default_config.dry_run = bool(getattr(self, "dry_run", False))

    def capture_sql(self, sql: str, operation_type: str = "query", table_name: str | None = None) -> None:
        if not self.dry_run_mode:
            return

        self.query_counter += 1
        entry = {
            "order": self.query_counter,
            "sql": sql,
            "operation_type": operation_type,
            "table_name": table_name,
            "timestamp": datetime.now().isoformat(),
        }
        self.captured_sql.append(entry)

        truncated_sql = sql if len(sql) <= 100 else f"{sql[:100]}..."
        self.logger.debug("Captured SQL (%s): %s", operation_type, truncated_sql)

    def get_captured_sql(self) -> dict[str, str]:
        return {str(entry["order"]): entry["sql"] for entry in self.captured_sql}

    def _query_target(self, benchmark_id: str) -> str:
        if benchmark_id in {"tpcds", "tpcds_obt"}:
            from benchbox.core.tpcds.queries import tpcds_query_target

            return tpcds_query_target(self)
        return self.get_target_dialect()

    def run_power_test(self, benchmark, **kwargs) -> dict[str, Any]:
        self.log_operation_start("Power test execution", f"benchmark: {benchmark.__class__.__name__}")

        benchmark_id = _throughput_benchmark_id(benchmark)
        if benchmark_id in ("tpch", "tpcds"):
            if "connection" in kwargs and kwargs["connection"] is None:
                raise ValueError("run_power_test got connection=None; pass an open connection or leave it out")
            fixed = {"scale_factor": benchmark.scale_factor, "dialect": self._query_target(benchmark_id)}
            kwargs = _public_power_run_config(benchmark_id, fixed, kwargs)
        previous_validation_mode = get_validation_mode_context()
        try:
            result = self.run_benchmark(benchmark, **kwargs).__dict__
        finally:
            set_validation_mode_context(previous_validation_mode)
        if policy := current_power_stream_policy(benchmark_id):
            result["power_stream_policy"] = policy
        return result

    def run_throughput_test(self, benchmark, **kwargs) -> dict[str, Any]:
        benchmark_id = _throughput_benchmark_id(benchmark)
        warn_legacy_throughput_api("PlatformAdapter.run_throughput_test", benchmark_id)
        if resolve_throughput_harness(benchmark_id) is None:
            return self.run_power_test(benchmark, **kwargs)
        options = dict(kwargs)
        connection = options.pop("connection", None)
        if connection is None:
            raise ValueError("TPC benchmarks require a connection object for throughput tests")
        result = self._run_routed_throughput(benchmark, connection, options)
        return {
            **vars(result),
            "total_duration": result.total_time,
            "stream_results": [dataclasses.asdict(stream) for stream in result.stream_results],
            "error": "; ".join(result.errors) or None,
        }

    def _run_routed_throughput(self, benchmark, connection: Any, options: dict[str, Any]) -> Any:
        if options.get("connection_factory") is not None:
            raise TypeError(
                "connection_factory is not supported: per-stream sessions come from the platform adapter "
                "(new_stream_connection). Pass the shared `connection` instead."
            )
        benchmark_id = _throughput_benchmark_id(benchmark)
        harness = resolve_throughput_harness(benchmark_id)
        if harness is None:
            raise ValueError(f"No supported throughput driver for benchmark '{benchmark_id or benchmark}'")
        run_config = _legacy_throughput_run_config(benchmark, benchmark_id, options)
        require_throughput_stream_capability(self, platform_name=self.platform_name)
        requested_stream_count(run_config)
        self._last_throughput_test_result = None
        rows = getattr(self, harness.adapter_method)(benchmark, connection, run_config)
        result = self._last_throughput_test_result
        self._last_throughput_test_result = None
        if result is None:
            detail = "; ".join(str(row.get("error")) for row in rows if row.get("error")) or "no result produced"
            raise RuntimeError(f"Throughput test did not run: {detail}")
        return result

    def run_maintenance_test(self, benchmark, **kwargs) -> dict[str, Any]:
        return self.run_benchmark(benchmark, **kwargs).__dict__
