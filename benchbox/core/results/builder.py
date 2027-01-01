from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Mapping

from benchbox.core.loaded_tables import loaded_row_total
from benchbox.core.results import corpus_rule, corpus_score
from benchbox.core.results.corpus_rule import row_count_reference_exists
from benchbox.core.results.environment import (
    NormalizedExecutionEnvironment,
    PlatformCloudMetadata,
    PlatformComputeMetadata,
    PlatformDeploymentMetadata,
    PlatformStorageMetadata,
    build_environment_payload,
    build_platform_metadata_payload,
)
from benchbox.core.results.metrics import (
    NON_POWER_TEST_TYPES,
    TimingStatsCalculator,
    TPCMetricsCalculator,
)
from benchbox.core.results.models import (
    BenchmarkResults,
    DataLoadingPhase,
    ExecutionPhases,
    PowerTestPhase,
    QueryExecution,
    SetupPhase,
    TableLoadingStats,
    ThroughputTestPhase,
)
from benchbox.core.results.platform_info import (
    PlatformInfoInput,
    format_platform_display_name,
)
from benchbox.core.results.platform_options import sanitize_platform_options
from benchbox.core.results.qphds import evaluate_qphds
from benchbox.core.results.query_execution import PHASE_INSTRUMENTATION_FIELDS, query_execution_to_legacy_dict
from benchbox.core.results.query_normalizer import (
    QueryResultInput,
    format_query_id,
)
from benchbox.core.results.query_status import (
    NO_REFERENCE_VALIDATION_STATUS,
    row_evidence_roll_up,
)
from benchbox.core.results.subscale_policy import (
    gateway_routed,
    platform_info_gateway,
    routed_compliance_class,
)
from benchbox.core.results.timer_scope import effective_timing_method
from benchbox.utils.version import get_build_origin

if TYPE_CHECKING:
    pass


def normalize_benchmark_id(name: str) -> str:
    import re

    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
    if cleaned.lower().endswith(" benchmark"):
        cleaned = cleaned[:-10]
    lowered = cleaned.lower().strip()

    benchmark_mappings: list[tuple[str, tuple[str, ...]]] = [
        ("tpcds_obt", ("tpcds_obt", "tpcds-obt", "tpc-ds obt", "tpc-ds one big table")),
        ("tpchavoc", ("tpchavoc", "tpch-avoc", "tpch_avoc", "tpc-havoc", "tpc-h avoc")),
        ("tpch_skew", ("tpch_skew", "tpch-skew", "tpc-h skew")),
        ("tpch", ("tpch", "tpc-h", "tpc_h")),
        ("tpcds", ("tpcds", "tpc-ds", "tpc_ds")),
        ("tpcdi", ("tpcdi", "tpc-di", "tpc_di")),
        ("ssb", ("ssb", "star schema")),
        ("clickbench", ("clickbench",)),
    ]

    for canonical_id, variants in benchmark_mappings:
        if any(lowered == v for v in variants):
            return canonical_id

    normalized = lowered.replace(" ", "_").replace("-", "_")
    while "__" in normalized:
        normalized = normalized.replace("__", "_")
    return normalized


_BENCHMARK_FAMILY: dict[str, str] = {
    "tpch": "tpch",
    "tpch_skew": "tpch",
    "tpchavoc": "tpch",
    "tpcds": "tpcds",
    "tpcds_obt": "tpcds",
}


def benchmark_family(benchmark_id: str) -> str:
    return _BENCHMARK_FAMILY.get(benchmark_id, "generic")


_NAMED_QUERY_ID_BENCHMARKS = frozenset({"tpcdi", "semi_structured"})


@dataclass
class BenchmarkInfoInput:
    name: str
    scale_factor: float
    test_type: str = "power"
    benchmark_id: str | None = None
    display_name: str | None = None
    compliance_class: str | None = None


@dataclass
class TableStats:
    rows: int | None
    load_time_ms: int = 0
    status: str = "SUCCESS"
    error_message: str | None = None


@dataclass
class RunConfigInput:
    compression_type: str | None = None
    compression_level: int | None = None
    seed: int | None = None
    seed_source: str | None = None
    phases: list[str] | None = None
    query_subset: list[str] | None = None
    parallelism: int | None = None
    tuning_mode: str | None = None
    tuning_config: Any | None = None
    platform_options: dict[str, Any] | None = None
    platform_option_sources: dict[str, str] | None = None
    table_mode: str | None = None
    external_format: str | None = None
    queried_file_layout: dict[str, dict[str, Any]] | None = None
    table_format: str | None = None
    table_format_compression: str | None = None
    table_format_partition_cols: list[str] | None = None
    money_type: str | None = None
    query_parameters: str | None = None
    query_generator: dict[str, Any] | None = None
    execution_engine: str | None = None

    def _copy_set_fields(self, data: dict[str, Any], *names: str) -> None:
        for name in names:
            value = getattr(self, name)
            if value:
                data[name] = value

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.compression_type:
            data["compression"] = {"type": self.compression_type, "level": self.compression_level}
        if self.seed is not None:
            data["seed"] = self.seed
        self._copy_set_fields(data, "seed_source", "phases", "query_subset")
        if self.parallelism is not None:
            data["parallelism"] = self.parallelism
        self._copy_set_fields(data, "tuning_mode")
        if self.tuning_config:
            data["tuning_config"] = sanitize_platform_options({"tuning_config": self.tuning_config})["tuning_config"]
        self._copy_set_fields(data, "platform_options", "platform_option_sources")
        if self.table_mode and self.table_mode != "native":
            data["table_mode"] = self.table_mode
        self._copy_set_fields(data, "external_format", "queried_file_layout")
        if self.table_format:
            data["table_format"] = self.table_format
            self._copy_set_fields(data, "table_format_partition_cols")
        self._copy_set_fields(
            data, "table_format_compression", "money_type", "query_parameters", "query_generator", "execution_engine"
        )
        return data


class ResultBuilder:
    def __init__(
        self,
        benchmark: BenchmarkInfoInput,
        platform: PlatformInfoInput,
        execution_id: str | None = None,
    ):
        self._benchmark = benchmark
        self._platform = platform
        self._execution_id = execution_id or self._generate_id()

        self._query_results: list[QueryResultInput] = []

        self._table_stats: dict[str, TableStats] = {}
        self._loading_time_ms: float = 0.0

        self._start_time: datetime | None = None
        self._end_time: datetime | None = None

        self._validation_status: str = "PASSED"
        self._validation_details: dict[str, Any] | None = None
        self._failed_task_attempts: int | str | None = None
        self._execution_metadata: dict[str, Any] = {}
        self._run_config: RunConfigInput | None = None
        self._loaded_data: dict[str, Any] = {}
        self._query_generator_source: Callable[[], dict[str, Any] | None] | None = None
        self._phase_status: dict[str, dict[str, Any]] = {}
        self._system_profile: dict[str, Any] | None = None
        self._execution_environment: NormalizedExecutionEnvironment | dict[str, Any] | None = None
        self._platform_deployment: PlatformDeploymentMetadata | dict[str, Any] | None = None
        self._platform_cloud: PlatformCloudMetadata | dict[str, Any] | None = None
        self._platform_compute: PlatformComputeMetadata | dict[str, Any] | None = None
        self._platform_storage: PlatformStorageMetadata | dict[str, Any] | None = None
        self._platform_raw_config: dict[str, Any] | None = None
        self._platform_raw_metadata: dict[str, Any] | None = None
        self._tunings_applied: dict[str, Any] | None = None
        self._tuning_config_hash: str | None = None
        self._tuning_source_file: str | None = None
        self._tuning_source: str | None = None
        self._tuning_validation_status: str = "not_validated"
        self._tuning_metadata_saved: bool = False
        self._applied_tuning_ledger: dict[str, Any] | None = None
        self._applied_ledger_hash: str | None = None

        self._query_plans_captured: int = 0
        self._plan_capture_failures: int = 0
        self._plan_capture_errors: list[dict[str, str]] = []

        self._cost_summary: dict[str, Any] | None = None
        self._timing_method: int | None = None
        self._run_platform_timing: dict[str, Any] | None = None

        self._execution_phases_override: ExecutionPhases | None = None
        self._power_refresh: tuple[int, list[dict[str, Any]]] | None = None
        self._throughput_phase: ThroughputTestPhase | None = None
        self._power_refresh_2: tuple[int, list[dict[str, Any]]] | None = None
        self._throughput_phase_2: ThroughputTestPhase | None = None
        self._power_stopped_at_time_limit: bool = False
        self._total_duration_seconds: float | None = None

    @staticmethod
    def _generate_id() -> str:
        return uuid.uuid4().hex[:8]

    def add_query_result(self, result: QueryResultInput) -> None:
        self._query_results.append(result)

    def add_query_results(self, results: list[QueryResultInput]) -> None:
        self._query_results.extend(results)

    def _loaded_row_total(self) -> int | None:
        counts = {name: ts.rows for name, ts in self._table_stats.items()}
        return loaded_row_total(counts, {name for name, ts in self._table_stats.items() if ts.status == "REUSED"})

    def add_table_stats(
        self,
        table_name: str,
        row_count: int | None,
        load_time_ms: int = 0,
        status: str = "SUCCESS",
        error_message: str | None = None,
    ) -> None:
        self._table_stats[table_name] = TableStats(
            rows=row_count,
            load_time_ms=load_time_ms,
            status=status,
            error_message=error_message,
        )

    def set_loading_time(self, time_ms: float) -> None:
        self._loading_time_ms = time_ms

    def set_total_duration(self, duration_seconds: float) -> None:
        self._total_duration_seconds = duration_seconds

    def set_start_time(self, start_time: datetime) -> None:
        self._start_time = start_time

    def set_end_time(self, end_time: datetime) -> None:
        self._end_time = end_time

    def mark_started(self) -> None:
        self._start_time = datetime.now()

    def set_failed_task_attempts(self, attempts: int | str | None) -> None:
        self._failed_task_attempts = attempts

    def mark_completed(self) -> None:
        self._end_time = datetime.now()

    def set_validation_status(
        self,
        status: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self._validation_status = status
        self._validation_details = details

    def set_execution_metadata(self, metadata: dict[str, Any]) -> None:
        self._execution_metadata = metadata

    def add_execution_metadata(self, key: str, value: Any) -> None:
        self._execution_metadata[key] = value

    def set_run_config(self, config: RunConfigInput) -> None:
        self._run_config = config

    def set_loaded_data(self, record: Mapping[str, Any]) -> None:
        self._loaded_data.update(record)

    def set_query_generator_source(self, source: Callable[[], dict[str, Any] | None]) -> None:
        self._query_generator_source = source

    def set_phase_status(
        self,
        phase: str,
        status: str,
        duration_ms: float | None = None,
        **extra: Any,
    ) -> None:
        entry: dict[str, Any] = {"status": status}
        if duration_ms is not None:
            entry["duration_ms"] = duration_ms
        entry.update(extra)
        self._phase_status[phase] = entry

    def set_system_profile(self, profile: Any) -> None:
        self._system_profile = profile

    def set_execution_environment(self, environment: NormalizedExecutionEnvironment | dict[str, Any]) -> None:
        self._execution_environment = environment

    def set_platform_environment_metadata(
        self,
        *,
        deployment: PlatformDeploymentMetadata | dict[str, Any] | None = None,
        cloud: PlatformCloudMetadata | dict[str, Any] | None = None,
        compute: PlatformComputeMetadata | dict[str, Any] | None = None,
        storage: PlatformStorageMetadata | dict[str, Any] | None = None,
        raw_config: dict[str, Any] | None = None,
        raw_metadata: dict[str, Any] | None = None,
    ) -> None:
        if deployment is not None:
            self._platform_deployment = deployment
        if cloud is not None:
            self._platform_cloud = cloud
        if compute is not None:
            self._platform_compute = compute
        if storage is not None:
            self._platform_storage = storage
        if raw_config is not None:
            self._platform_raw_config = raw_config
        if raw_metadata is not None:
            self._platform_raw_metadata = raw_metadata

    def set_tuning_info(
        self,
        tunings_applied: dict[str, Any] | None = None,
        config_hash: str | None = None,
        source_file: str | None = None,
        source: str | None = None,
        *,
        validation_status: str | None = None,
        metadata_saved: bool | None = None,
        applied_tuning_ledger: dict[str, Any] | None = None,
        applied_ledger_hash: str | None = None,
    ) -> None:
        self._tunings_applied = tunings_applied
        self._tuning_config_hash = config_hash
        self._tuning_source_file = source_file
        self._tuning_source = source
        if validation_status is not None:
            self._tuning_validation_status = validation_status
        if metadata_saved is not None:
            self._tuning_metadata_saved = bool(metadata_saved)
        if applied_tuning_ledger is not None:
            self._applied_tuning_ledger = applied_tuning_ledger
        if applied_ledger_hash is not None:
            self._applied_ledger_hash = applied_ledger_hash

    def set_cost_summary(self, cost_summary: dict[str, Any]) -> None:
        self._cost_summary = cost_summary

    def set_timing_contract(self, timing_method: int, run_platform_timing: dict[str, Any] | None = None) -> None:
        self._timing_method = timing_method
        self._run_platform_timing = run_platform_timing

    def set_execution_phases(self, phases: ExecutionPhases) -> None:
        self._execution_phases_override = phases

    def set_power_refresh(self, first_set: int, functions: list[dict[str, Any]], run: int = 1) -> None:
        refresh = (first_set, list(functions))
        if run == 2:
            self._power_refresh_2 = refresh
        else:
            self._power_refresh = refresh

    def set_power_stopped_at_time_limit(self) -> None:
        self._power_stopped_at_time_limit = True

    def set_throughput_phase(self, phase: ThroughputTestPhase, run: int = 1) -> None:
        if run == 2:
            self._throughput_phase_2 = phase
        else:
            self._throughput_phase = phase

    def add_plan_capture_stats(
        self,
        plans_captured: int,
        capture_failures: int = 0,
        capture_errors: list[dict[str, str]] | None = None,
    ) -> None:
        self._query_plans_captured = plans_captured
        self._plan_capture_failures = capture_failures
        self._plan_capture_errors = capture_errors or []

    def build(self) -> BenchmarkResults:
        duration_seconds = self._calculate_duration()
        measurement_results = [r for r in self._query_results if r.run_type == "measurement" and r.iteration > 0]
        results_for_stats = measurement_results if measurement_results else self._query_results
        successful_queries = [r for r in results_for_stats if r.status == "SUCCESS"]
        failed_queries = [r for r in results_for_stats if r.status not in ("SUCCESS", "SKIPPED")]

        exec_times_all = [
            seconds for r in results_for_stats if (seconds := r.execution_time_seconds) is not None and seconds > 0
        ]

        timing_stats = TimingStatsCalculator.calculate_seconds(exec_times_all)
        total_exec_time = timing_stats.get("total_s", 0.0)
        avg_time = timing_stats.get("avg_s", 0.0)
        geometric_mean = timing_stats.get("geometric_mean_s", 0.0)

        platform_info = self._build_platform_info_dict()
        execution_metadata = self._build_execution_metadata()
        compliance_class = routed_compliance_class(
            self._benchmark.compliance_class, platform_info_gateway(platform_info)
        )
        metrics_suppressed = bool(failed_queries) or self._power_stopped_at_time_limit
        if self._execution_phases_override is None and (
            self._power_refresh or self._throughput_phase or self._power_refresh_2 or self._throughput_phase_2
        ):
            self._execution_phases_override = self._compose_refresh_phases(metrics_suppressed)
        if metrics_suppressed:
            tpc_metrics = {
                "power_at_size": None,
                "throughput_at_size": None,
            }
            if failed_queries:
                geometric_mean = 0.0
        else:
            tpc_metrics = self._calculate_tpc_metrics()
        gateway = platform_info_gateway(platform_info)
        scale_refusal = corpus_rule.composite_scale_refusal(
            normalize_benchmark_id(self._benchmark.name),
            self._benchmark.scale_factor,
            gateway_routed=gateway_routed(gateway),
        )
        self._add_qphh_metrics(tpc_metrics, len(failed_queries), gateway)
        tpc_metrics = self._report_lower_run(tpc_metrics, metrics_suppressed, len(failed_queries), gateway)
        self._add_qphds_metrics(tpc_metrics, len(failed_queries), scale_refusal)

        execution_phases = self._build_execution_phases(
            exec_times_all,
            tpc_metrics,
        )
        if self._execution_phases_override is not None:
            execution_phases = self._execution_phases_override

        query_results_list = self._format_query_results()

        execution_environment = self._build_execution_environment_metadata()
        platform_environment = self._build_platform_environment_metadata(platform_info)

        validation_status = self._validation_status
        rolled_status, rolled_reason = row_evidence_roll_up(
            query_results_list,
            reference_exists=self._row_count_reference_exists(),
            failed_queries=len(failed_queries),
            validation=self._validation_details,
        )
        from benchbox.core.validation.stream_checks import stream_checks_record

        stream_checks = stream_checks_record(
            normalize_benchmark_id(self._benchmark.name), self._benchmark.scale_factor, query_results_list
        )
        if stream_checks is not None:
            self._validation_details = {**(self._validation_details or {}), "stream_checks": stream_checks}
        if rolled_status == "FAILED" or validation_status == "PASSED":
            validation_status = rolled_status
            if rolled_status == NO_REFERENCE_VALIDATION_STATUS:
                self._validation_details = {"reason": rolled_reason, **(self._validation_details or {})}

        return BenchmarkResults(
            failed_task_attempts=self._failed_task_attempts,
            benchmark_name=self._benchmark.display_name or self._benchmark.name,
            platform=format_platform_display_name(
                self._platform.name,
                self._platform.execution_mode,
            ),
            scale_factor=self._benchmark.scale_factor,
            execution_id=self._execution_id,
            timestamp=self._start_time or datetime.now(),
            duration_seconds=duration_seconds,
            total_queries=len(results_for_stats),
            successful_queries=len(successful_queries),
            failed_queries=len(failed_queries),
            query_results=query_results_list,
            total_execution_time=total_exec_time,
            average_query_time=avg_time,
            data_loading_time=self._loading_time_ms / 1000.0,
            total_rows_loaded=self._loaded_row_total(),
            table_statistics={
                name: {"rows": stats.rows, "load_time_ms": stats.load_time_ms}
                if stats.load_time_ms > 0
                else {"rows": stats.rows}
                for name, stats in self._table_stats.items()
            },
            execution_phases=execution_phases,
            test_execution_type=self._benchmark.test_type,
            query_subset=self._run_config.query_subset if self._run_config else None,
            power_at_size=tpc_metrics.get("power_at_size"),
            throughput_at_size=tpc_metrics.get("throughput_at_size"),
            qph_at_size=tpc_metrics.get("qphh_at_size", tpc_metrics.get("qphds_at_size")),
            refresh_included=tpc_metrics.get("refresh_included"),
            qphh_unavailable=tpc_metrics.get("qphh_unavailable"),
            reported_run=tpc_metrics.get("reported_run"),
            qphds_unavailable=tpc_metrics.get("qphds_unavailable"),
            qphds_terms=tpc_metrics.get("qphds_terms"),
            geometric_mean_execution_time=geometric_mean or None,
            validation_status=validation_status,
            validation_details=self._validation_details,
            execution_environment=execution_environment,
            platform_deployment=(
                self._platform_deployment
                if self._platform_deployment is not None
                else platform_environment.get("deployment")
            ),
            platform_cloud=self._platform_cloud
            if self._platform_cloud is not None
            else platform_environment.get("cloud"),
            platform_compute=(
                self._platform_compute if self._platform_compute is not None else platform_environment.get("compute")
            ),
            platform_storage=(
                self._platform_storage if self._platform_storage is not None else platform_environment.get("storage")
            ),
            platform_raw_config=(
                self._platform_raw_config
                if self._platform_raw_config is not None
                else platform_environment.get("raw_config")
            ),
            platform_raw_metadata=(
                self._platform_raw_metadata
                if self._platform_raw_metadata is not None
                else platform_environment.get("raw_metadata")
            ),
            platform_info=platform_info,
            engine_version=self._platform.engine_version,
            engine_version_source=self._platform.engine_version_source,
            execution_metadata=execution_metadata,
            system_profile=self._system_profile,
            tunings_applied=self._tunings_applied,
            tuning_config_hash=self._tuning_config_hash,
            tuning_source_file=self._tuning_source_file,
            tuning_source=self._tuning_source,
            tuning_validation_status=self._tuning_validation_status,
            tuning_metadata_saved=self._tuning_metadata_saved,
            applied_tuning_ledger=self._applied_tuning_ledger,
            applied_ledger_hash=self._applied_ledger_hash,
            query_plans_captured=self._query_plans_captured,
            plan_capture_failures=self._plan_capture_failures,
            plan_capture_errors=self._plan_capture_errors,
            cost_summary=self._cost_summary,
            timing_method=(
                None
                if self._timing_method is None
                else effective_timing_method(self._timing_method, query_results_list)
            ),
            run_platform_timing=self._run_platform_timing,
            _benchmark_id_override=self._benchmark.benchmark_id,
            compliance_class=compliance_class,
        )

    def _row_count_reference_exists(self) -> bool:
        return row_count_reference_exists(
            normalize_benchmark_id(self._benchmark.name),
            self._benchmark.scale_factor,
            dataframe=self._platform.execution_mode == "dataframe",
        )

    def _calculate_duration(self) -> float:
        if self._total_duration_seconds is not None:
            return self._total_duration_seconds

        if self._start_time and self._end_time:
            delta = self._end_time - self._start_time
            return delta.total_seconds()

        total_query_time = sum(r.execution_time_seconds or 0.0 for r in self._query_results)
        return total_query_time + (self._loading_time_ms / 1000.0)

    def _override_run_phases(self, run: int) -> tuple[PowerTestPhase | None, ThroughputTestPhase | None]:
        phases = self._execution_phases_override
        if phases is None:
            return None, None
        if run == 2:
            return phases.power_test_2, phases.throughput_test_2
        return phases.power_test, phases.throughput_test

    def _calculate_tpc_metrics(self, run: int = 1) -> dict[str, Any]:
        metrics: dict[str, Any] = {
            "power_at_size": None,
            "throughput_at_size": None,
        }

        benchmark_id = normalize_benchmark_id(self._benchmark.name)
        if benchmark_id not in ("tpch", "tpcds"):
            return metrics

        test_type = self._benchmark.test_type
        power_phase, throughput_phase = self._override_run_phases(run)
        if test_type in ("power", "standard", "combined"):
            power = power_phase.power_at_size if power_phase and power_phase.power_at_size > 0 else None
            refresh_configured = power_phase is not None and power_phase.refresh_first_set is not None
            if power is None and not refresh_configured:
                power = self._calculate_power_at_size(run)
            if power and power > 0:
                metrics["power_at_size"] = power

        if throughput_phase and throughput_phase.success and throughput_phase.throughput_at_size:
            if throughput_phase.throughput_at_size > 0:
                metrics["throughput_at_size"] = throughput_phase.throughput_at_size

        return metrics

    def _add_qphds_metrics(self, metrics: dict[str, Any], failed_query_count: int, scale_refusal: str | None) -> None:
        if normalize_benchmark_id(self._benchmark.name) != "tpcds" or self._benchmark.test_type != "combined":
            return

        evaluation = evaluate_qphds(
            self._execution_phases_override,
            scale_factor=self._benchmark.scale_factor,
            scale_refusal=scale_refusal,
            failed_query_count=failed_query_count,
            query_subset=self._run_config.query_subset if self._run_config else None,
        )
        if evaluation.qphds_at_size is not None:
            metrics["qphds_at_size"] = evaluation.qphds_at_size
            metrics["qphds_terms"] = evaluation.terms
        else:
            metrics["qphds_unavailable"] = evaluation.unavailable

    def _qphh_phase_data(self, run: int = 1) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        power_phase, throughput_phase = self._override_run_phases(run)
        power_refresh_functions = power_phase.refresh_functions if power_phase else None
        power_data_phase = None
        if power_phase is not None:
            executions = [
                execution for execution in power_phase.query_executions if execution.query_id != "power_test_error"
            ]
            query_count = power_phase.query_count if power_phase.query_count is not None else len(executions)
            query_success = (
                power_phase.success
                if power_phase.success is not None
                else bool(executions) and all(execution.status == "SUCCESS" for execution in executions)
            )
            power_refresh_success = power_refresh_functions is None or (
                len(power_refresh_functions) == 2
                and all(function.get("status") == "SUCCESS" for function in power_refresh_functions)
            )
            power_data_phase = {
                "status": "COMPLETED" if query_count == 22 and query_success and power_refresh_success else "FAILED",
                "query_count": query_count,
                "refresh_first_set": power_phase.refresh_first_set,
                "refresh_functions": power_refresh_functions,
            }

        throughput_data_phase = None
        if throughput_phase is not None:
            refresh_stream = throughput_phase.refresh_stream
            throughput_data_phase = {
                "status": "COMPLETED" if throughput_phase.success else "FAILED",
                "num_streams": throughput_phase.num_streams,
                "stream_results": [
                    {
                        "stream_id": stream.stream_id,
                        "success": stream.success is True,
                        "duration_ms": stream.duration_ms,
                        "query_count": len(stream.query_executions),
                    }
                    for stream in throughput_phase.streams
                ],
                "refresh_stream": refresh_stream,
            }
        return power_data_phase, throughput_data_phase

    def _add_qphh_metrics(self, metrics: dict[str, Any], failed_query_count: int, gateway: Any, run: int = 1) -> None:
        if normalize_benchmark_id(self._benchmark.name) != "tpch":
            return

        power_data_phase, throughput_data_phase = self._qphh_phase_data(run)
        power_data = {
            "benchmark": {"id": "tpch", "scale_factor": self._benchmark.scale_factor},
            "platform": {"gateway": gateway},
            "phases": {"power_test": power_data_phase} if power_data_phase else {},
            "summary": {"queries": {"failed": failed_query_count}},
            "run": {"query_subset": self._run_config.query_subset if self._run_config else None},
        }
        throughput_data = {
            "benchmark": {"id": "tpch", "scale_factor": self._benchmark.scale_factor},
            "platform": {"gateway": gateway},
            "phases": {"throughput_test": throughput_data_phase} if throughput_data_phase else {},
            "summary": {"queries": {"failed": failed_query_count}},
            "run": {"query_subset": self._run_config.query_subset if self._run_config else None},
        }
        metrics["refresh_included"] = TPCMetricsCalculator.refresh_included(
            power_data_phase,
            throughput_data_phase,
        )
        unavailable = TPCMetricsCalculator.qphh_unavailable_reasons(power_data, throughput_data)
        if not unavailable and metrics.get("power_at_size") and metrics.get("throughput_at_size"):
            metrics["qphh_at_size"] = TPCMetricsCalculator.calculate_qphh_at_size(
                metrics["power_at_size"],
                metrics["throughput_at_size"],
            )
        else:
            if not unavailable:
                unavailable.append("Power@Size or Throughput@Size could not be derived")
            metrics["qphh_unavailable"] = unavailable

    def _report_lower_run(
        self, first: dict[str, Any], metrics_suppressed: bool, failed_query_count: int, gateway: Any
    ) -> dict[str, Any]:
        phases = self._execution_phases_override
        if (
            phases is None
            or (phases.power_test_2 is None and phases.throughput_test_2 is None)
            or normalize_benchmark_id(self._benchmark.name) != "tpch"
        ):
            return first
        second: dict[str, Any] = (
            {"power_at_size": None, "throughput_at_size": None}
            if metrics_suppressed
            else self._calculate_tpc_metrics(2)
        )
        self._add_qphh_metrics(second, failed_query_count, gateway, 2)
        by_run = {1: first, 2: second}
        reported = corpus_score.lower_qphh_run({run: metrics.get("qphh_at_size") for run, metrics in by_run.items()})
        chosen = dict(by_run[reported])
        chosen["refresh_included"] = bool(first.get("refresh_included")) and bool(second.get("refresh_included"))
        chosen["reported_run"] = reported
        reasons = [
            f"Run {run}: {reason}" for run, metrics in by_run.items() for reason in metrics.get("qphh_unavailable", [])
        ]
        first_power, first_throughput = self._qphh_phase_data(1)
        second_power, second_throughput = self._qphh_phase_data(2)
        reasons.extend(
            corpus_score.qphh_run_sequence_problems(
                {
                    "power_test": first_power,
                    "throughput_test": first_throughput,
                    "power_test_2": second_power,
                    "throughput_test_2": second_throughput,
                }
            )
        )
        if reasons:
            chosen.pop("qphh_at_size", None)
            chosen["qphh_unavailable"] = list(dict.fromkeys(reasons))
        else:
            chosen.pop("qphh_unavailable", None)
        return chosen

    def _power_refresh_for(self, run: int) -> tuple[int, list[dict[str, Any]]] | None:
        return self._power_refresh_2 if run == 2 else self._power_refresh

    def _refresh_times_seconds(self, run: int = 1) -> list[float] | None:
        refresh = self._power_refresh_for(run)
        if refresh is None:
            return None
        valid, _first_set = TPCMetricsCalculator._power_refresh_evidence(
            {"refresh_first_set": refresh[0], "refresh_functions": refresh[1]}
        )
        if not valid:
            return None
        return [max(0.001, function["duration_ms"] / 1000.0) for function in refresh[1]]

    def _calculate_power_at_size(self, run: int = 1) -> float | None:
        measurement = [
            r
            for r in self._query_results
            if r.run_type == "measurement"
            and r.iteration > 0
            and r.test_type not in NON_POWER_TEST_TYPES
            and corpus_rule.row_run(r) == run
        ]
        if not measurement:
            return None

        final_iter = max((r.iteration for r in measurement), default=0)
        final_results = [r for r in measurement if r.iteration == final_iter]
        if not final_results:
            return None
        if any(r.status != "SUCCESS" for r in final_results):
            return None

        times = [seconds for r in final_results if (seconds := r.execution_time_seconds) is not None and seconds > 0]
        if not times:
            return None
        if self._power_refresh_for(run) is not None:
            refresh_times = self._refresh_times_seconds(run)
            if refresh_times is None or len(times) != 22:
                return None
            times = [refresh_times[0], *times, refresh_times[1]]
        return TPCMetricsCalculator.calculate_power_at_size(times, self._benchmark.scale_factor)

    def _compose_power_phase(self, run: int, metrics_suppressed: bool) -> PowerTestPhase | None:
        power_rows = [
            r for r in self._query_results if r.test_type not in NON_POWER_TEST_TYPES and corpus_rule.row_run(r) == run
        ]
        if self._benchmark.test_type == "throughput" or not power_rows:
            return None
        exec_times = [
            seconds
            for r in power_rows
            if r.run_type == "measurement"
            and r.iteration > 0
            and (seconds := r.execution_time_seconds) is not None
            and seconds > 0
        ]
        power_at_size = None if metrics_suppressed else self._calculate_power_at_size(run)
        power_test = self._build_power_test_phase(exec_times, {"power_at_size": power_at_size}, power_rows)
        refresh = self._power_refresh_for(run)
        if power_test is not None and refresh is not None:
            final_iter = max((r.iteration for r in power_rows if r.run_type == "measurement"), default=0)
            final_rows = [r for r in power_rows if r.run_type == "measurement" and r.iteration == final_iter]
            power_test.refresh_first_set = refresh[0]
            power_test.refresh_functions = refresh[1]
            power_test.query_count = len(final_rows)
            power_test.success = (
                bool(final_rows)
                and all(r.status == "SUCCESS" for r in final_rows)
                and self._refresh_times_seconds(run) is not None
            )
        return power_test

    def _compose_refresh_phases(self, metrics_suppressed: bool) -> ExecutionPhases:
        return ExecutionPhases(
            setup=self._build_setup_phase() or SetupPhase(),
            power_test=self._compose_power_phase(1, metrics_suppressed),
            throughput_test=self._throughput_phase,
            power_test_2=self._compose_power_phase(2, metrics_suppressed),
            throughput_test_2=self._throughput_phase_2,
        )

    def _build_execution_phases(
        self,
        exec_times_seconds: list[float],
        tpc_metrics: dict[str, float | None],
    ) -> ExecutionPhases | None:
        setup_phase = self._build_setup_phase()
        power_test_phase = self._build_power_test_phase(
            exec_times_seconds,
            tpc_metrics,
        )
        if not any([setup_phase, power_test_phase]):
            return None

        return ExecutionPhases(
            setup=setup_phase or SetupPhase(),
            power_test=power_test_phase,
        )

    def _build_setup_phase(self) -> SetupPhase | None:
        if not self._table_stats:
            return None

        per_table_stats = {
            name: TableLoadingStats(
                rows=stats.rows,
                load_time_ms=stats.load_time_ms,
                status=stats.status,
                error_message=stats.error_message,
            )
            for name, stats in self._table_stats.items()
        }

        total_rows = self._loaded_row_total()
        failed_count = sum(1 for ts in self._table_stats.values() if ts.status == "FAILED")
        status = "FAILED" if failed_count > 0 else "SUCCESS"

        return SetupPhase(
            data_loading=DataLoadingPhase(
                duration_ms=int(self._loading_time_ms),
                status=status,
                total_rows_loaded=total_rows,
                tables_loaded=sum(1 for ts in self._table_stats.values() if ts.status != "REUSED"),
                per_table_stats=per_table_stats,
            )
        )

    def _build_power_test_phase(
        self,
        exec_times_seconds: list[float],
        tpc_metrics: dict[str, float | None],
        query_results: list[QueryResultInput] | None = None,
    ) -> PowerTestPhase | None:
        if self._benchmark.test_type not in ("power", "standard", "combined"):
            return None

        query_results = self._query_results if query_results is None else query_results
        if not query_results:
            return None

        query_prefix = self._benchmark.benchmark_id not in _NAMED_QUERY_ID_BENCHMARKS
        query_executions = []
        for i, result in enumerate(query_results):
            query_executions.append(
                QueryExecution(
                    query_id=format_query_id(result.query_id, with_prefix=query_prefix),
                    stream_id=str(result.stream_id),
                    execution_order=i + 1,
                    execution_time_ms=result.execution_time_ms,
                    status=result.status,
                    rows_returned=result.rows_returned,
                    error_message=result.error_message,
                    iteration=result.iteration,
                    run_type=result.run_type,
                    cost=result.cost,
                    **{field: getattr(result, field) for field in PHASE_INSTRUMENTATION_FIELDS},
                )
            )

        geometric_mean = 0.0
        if exec_times_seconds:
            geometric_mean = TPCMetricsCalculator.calculate_geometric_mean(exec_times_seconds)

        total_duration_ms = sum(int(r.execution_time_ms or 0.0) for r in query_results)

        now_iso = datetime.now().isoformat()

        return PowerTestPhase(
            start_time=self._start_time.isoformat() if self._start_time else now_iso,
            end_time=self._end_time.isoformat() if self._end_time else now_iso,
            duration_ms=total_duration_ms,
            query_executions=query_executions,
            geometric_mean_time=geometric_mean,
            power_at_size=tpc_metrics.get("power_at_size") or 0.0,
        )

    def _format_query_results(self) -> list[dict[str, Any]]:
        results = []
        query_prefix = self._benchmark.benchmark_id not in _NAMED_QUERY_ID_BENCHMARKS
        for result in self._query_results:
            result_dict = query_execution_to_legacy_dict(
                result,
                include_seconds=True,
                include_legacy_seconds_alias=True,
            )
            result_dict["query_id"] = format_query_id(result.query_id, with_prefix=query_prefix)
            if result.execution_time_ms is not None:
                result_dict["execution_time_ms"] = int(result.execution_time_ms)

            results.append(result_dict)

        return results

    def _build_platform_info_dict(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "platform_name": self._platform.name,
            "execution_mode": self._platform.execution_mode,
        }

        if self._platform.platform_version:
            info["platform_version"] = self._platform.platform_version
        if self._platform.client_library_version:
            info["client_library_version"] = self._platform.client_library_version

        if self._platform.connection_mode:
            info["connection_mode"] = self._platform.connection_mode

        if self._platform.family:
            info["family"] = self._platform.family

        if self._platform.config:
            info["configuration"] = self._platform.config

        if self._platform.engine_version:
            info["engine_version"] = self._platform.engine_version
        if self._platform.engine_version_source:
            info["engine_version_source"] = self._platform.engine_version_source

        return info

    def _build_execution_environment_metadata(self) -> dict[str, Any]:
        payload = build_environment_payload(
            system_profile=self._system_profile,
            execution_environment=self._execution_environment,
        )
        return {
            key: payload[key]
            for key in ("client_host", "platform_runtime", "container", "client_link")
            if isinstance(payload.get(key), dict)
        }

    def _build_platform_environment_metadata(self, platform_info: dict[str, Any]) -> dict[str, Any]:
        platform_config = (
            platform_info.get("configuration") if isinstance(platform_info.get("configuration"), dict) else {}
        )
        return build_platform_metadata_payload(
            platform_info=platform_info,
            platform_config=platform_config,
            deployment=self._platform_deployment,
            cloud=self._platform_cloud,
            compute=self._platform_compute,
            storage=self._platform_storage,
            raw_config=self._platform_raw_config
            if self._platform_raw_config is not None
            else sanitize_platform_options(platform_config),
            raw_metadata=self._platform_raw_metadata,
        )

    def _build_execution_metadata(self) -> dict[str, Any]:
        metadata = dict(self._execution_metadata)

        metadata["benchbox_build"] = get_build_origin()
        metadata["mode"] = self._platform.execution_mode
        metadata["execution_mode"] = self._platform.execution_mode

        if self._platform.execution_mode == "dataframe":
            metadata["dataframe_platform"] = self._platform.name
            if self._platform.family:
                metadata["dataframe_family"] = self._platform.family

        provenance = self._query_generator_source() if self._query_generator_source is not None else None
        if self._run_config or provenance or self._loaded_data:
            run_config = {}
            existing_run_config = metadata.get("run_config")
            if isinstance(existing_run_config, dict):
                run_config.update(existing_run_config)
            if self._run_config:
                run_config.update(self._run_config.to_dict())
            run_config.update(self._loaded_data)
            if provenance:
                run_config["query_generator"] = provenance
            metadata["run_config"] = run_config
        if self._phase_status:
            merged_phase_status: dict[str, dict[str, Any]] = {}
            existing_phase_status = metadata.get("phase_status")
            if isinstance(existing_phase_status, dict):
                for phase_name, phase_data in existing_phase_status.items():
                    if isinstance(phase_data, dict):
                        merged_phase_status[phase_name] = dict(phase_data)
            for phase_name, phase_data in self._phase_status.items():
                current = merged_phase_status.get(phase_name, {})
                current.update(phase_data)
                merged_phase_status[phase_name] = current
            metadata["phase_status"] = merged_phase_status

        return metadata


def build_benchmark_results(
    benchmark_name: str,
    platform_name: str,
    scale_factor: float,
    query_results: list[QueryResultInput],
    *,
    execution_mode: str = "sql",
    test_type: str = "power",
    platform_version: str | None = None,
    table_stats: dict[str, int] | None = None,
    loading_time_ms: float = 0.0,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> BenchmarkResults:
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(
            name=benchmark_name,
            scale_factor=scale_factor,
            test_type=test_type,
        ),
        platform=PlatformInfoInput(
            name=platform_name,
            platform_version=platform_version,
            client_library_version=None,
            execution_mode=execution_mode,
        ),
    )

    builder.add_query_results(query_results)

    if table_stats:
        for table_name, row_count in table_stats.items():
            builder.add_table_stats(table_name, row_count)

    if loading_time_ms:
        builder.set_loading_time(loading_time_ms)

    if start_time:
        builder.set_start_time(start_time)
    if end_time:
        builder.set_end_time(end_time)

    return builder.build()
