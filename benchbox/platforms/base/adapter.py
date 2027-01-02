from __future__ import annotations

import functools
import inspect
import logging
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from benchbox.core.benchmark_registry import get_benchmark_id_for_class_name
from benchbox.core.execution_engine import ExecutionEngineHook
from benchbox.core.loaded_data import catalog_column_types, money_record, sql_money_type
from benchbox.core.loaded_tables import is_data_loading_skipped, loaded_row_total, require_loaded_tables
from benchbox.core.removed_options import reject_removed_adapter_keywords
from benchbox.core.results.builder import normalize_benchmark_id
from benchbox.core.results.fetch_mode import FETCH_MODE_ROWS, resolve_fetch_mode
from benchbox.core.results.plans_companion import PLAN_CAPTURE_SCOPE_ALL
from benchbox.core.results.query_plan_models import DEFAULT_PLAN_MAX_DEPTH
from benchbox.core.results.schema import compute_plan_capture_stats
from benchbox.core.run_cleanup_warning import adapter_cleanup_warning
from benchbox.core.throughput.containment import await_quiescence
from benchbox.core.tpc_spec import apply_load_end_seed
from benchbox.core.tuning.applied_ledger import (
    PHASE_DDL,
    PHASE_SESSION,
    SESSION_CONFIG_MECHANISM,
    AppliedTuningLedger,
    is_schema_tuning_statement,
    recording_connection,
)
from benchbox.core.tuning.introspection import Introspector
from benchbox.core.tuning.metadata import read_rows
from benchbox.platforms.base import tuning_trust
from benchbox.platforms.base.client_region import discover_client_region
from benchbox.platforms.base.connection_lifecycle import ConnectionLifecycleMixin
from benchbox.platforms.base.connection_wrappers import (
    DriverIsolationCapability,
    PlatformAdapterConnection as PlatformAdapterConnection,
    PlatformAdapterCursor as PlatformAdapterCursor,
    StreamConnectionCapability,
    _make_stream_cursor,
    _NoCloseProxy as _NoCloseProxy,
    check_isolation_capability as check_isolation_capability,
    require_throughput_stream_capability as require_throughput_stream_capability,
    resolve_stream_connection_capability,
)
from benchbox.platforms.base.data_loading import (
    DataSource,
    DataSourceResolver,
    SchemaHelpersMixin,
    escape_sql_string_literal,
    loading_from,
    validate_sql_identifier,
)
from benchbox.platforms.base.dialect_translation import DialectTranslationMixin
from benchbox.platforms.base.execution import TestDriversMixin
from benchbox.platforms.base.external_objects import ExternalObjectGuardMixin
from benchbox.platforms.base.link_probe import probe_statement_overhead
from benchbox.platforms.base.models import (
    SetupPhase,
    StatisticsGatheringPhase,
)
from benchbox.platforms.base.phase_tracking import (
    PhaseTrackingMixin,
    _extract_table_names as _extract_table_names,
    _resolve_benchmark_table_names,
    reused_tables,
)
from benchbox.platforms.base.result_capture import ResultCaptureMixin, parse_plan_query_filter
from benchbox.platforms.base.sorted_ingestion import SortedIngestionMixin
from benchbox.platforms.base.timing_contract import TimingContractMixin
from benchbox.platforms.base.tuning import TuningHooksMixin
from benchbox.platforms.base.tuning_config import TuningConfigMixin
from benchbox.utils.clock import elapsed_seconds, mono_time, utc_now
from benchbox.utils.cloud_storage import is_cloud_path
from benchbox.utils.printing import quiet_console
from benchbox.utils.query_generation import QUERY_GENERATOR_KEY, resolve_query_generator_provenance
from benchbox.utils.run_deadline import (
    RUN_TIMEOUT_OPTION_KEY,
    enter_run_phase,
    mark_timed_out,
    own_run_deadline,
    register_remote_cleanup,
)
from benchbox.utils.toggles import is_probe_requested
from benchbox.utils.verbosity import VerbosityMixin, VerbositySettings

try:
    from benchbox.core.results.models import (
        BenchmarkResults,
        ExecutionPhases,
        QueryDefinition,
    )
except ImportError:
    BenchmarkResults = None
    ExecutionPhases = None
    QueryDefinition = None

try:
    from benchbox.core.tuning.interface import (
        ForeignKeyConfiguration,
        PlatformOptimizationConfiguration,
        PrimaryKeyConfiguration,
    )
except ImportError:
    PrimaryKeyConfiguration = None
    ForeignKeyConfiguration = None
    PlatformOptimizationConfiguration = None

try:
    from benchbox.core.validation import ValidationResult
except ImportError:
    ValidationResult = None

EnhancedBenchmarkResults = BenchmarkResults


def exclude_probe_wall_time(total_seconds: float, probe_seconds: float) -> float:
    return max(0.0, total_seconds - probe_seconds)


def _take_caller_connection(run_config: dict[str, Any]) -> Any:
    requested = run_config.get("connection")
    if requested is None or isinstance(requested, Mapping):
        return None
    return run_config.pop("connection")


def _rejecting_removed_keywords(from_config: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(from_config)
    def checked(cls: type, config: Mapping[str, Any], *args: Any, **kwargs: Any) -> Any:
        if isinstance(config, Mapping):
            reject_removed_adapter_keywords(cls, config)
        adapter = from_config(cls, config, *args, **kwargs)
        if isinstance(config, Mapping) and config.get("force_recreate"):
            adapter.force_recreate = True
        if isinstance(config, Mapping) and config.get("drop_unrelated_tables"):
            adapter.drop_unrelated_tables = True
        return adapter

    checked.rejects_removed_keywords = True
    return checked


class _ManifestStreamCapability:
    def __get__(self, instance: Any, owner: type) -> StreamConnectionCapability:
        capability, _declared = resolve_stream_connection_capability(owner if instance is None else type(instance))
        return capability


def _recording_staging_ownership(create_schema: Callable[..., float]) -> Callable[..., float]:
    @functools.wraps(create_schema)
    def wrapper(self: Any, benchmark: Any, connection: Any, *args: Any, **kwargs: Any) -> float:
        nested = getattr(self, "_inside_create_schema", False)
        try:
            self._staging_ownership_claim(benchmark, connection)
            self._inside_create_schema, self._creation_scope_is_current = True, False
            elapsed = create_schema(self, benchmark, connection, *args, **kwargs)
        except BaseException:
            if isinstance(self, PlatformAdapter):
                self._discard_pending_marker(connection)
            raise
        finally:
            self._inside_create_schema, self._creation_scope_is_current = nested, False
        if isinstance(self, PlatformAdapter):
            self._finish_pending_marker(connection)
        return elapsed

    wrapper.__dict__["records_staging_ownership"] = True
    return wrapper


class PlatformAdapter(
    ExecutionEngineHook,
    ConnectionLifecycleMixin,
    DialectTranslationMixin,
    PhaseTrackingMixin,
    ResultCaptureMixin,
    SchemaHelpersMixin,
    SortedIngestionMixin,
    TestDriversMixin,
    TimingContractMixin,
    TuningConfigMixin,
    TuningHooksMixin,
    VerbosityMixin,
    ExternalObjectGuardMixin,
    ABC,
):
    driver_isolation_capability: DriverIsolationCapability = DriverIsolationCapability.NOT_APPLICABLE
    stream_connection_capability = _ManifestStreamCapability()
    default_service_port: int | None = None
    supports_external_tables: bool = False
    _uses_caller_connection: bool = False
    previews_external_views: bool = False
    supports_refresh_functions: bool = False
    supports_refresh_transactions: bool = True
    reports_refresh_delete_counts: bool = True
    plan_capture_phase_eligible: bool = True
    reads_duckdb_path_patterns: bool = False
    deployment_selected: str | None = None
    deployment_selected_class: str | None = None
    default_fetch_mode: str = FETCH_MODE_ROWS
    declared_decimal_money_type: str | None = None
    column_types_sql: str | None = None
    information_schema_column_types_sql = (
        "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE LOWER(TABLE_SCHEMA) = LOWER('{schema}') AND LOWER(TABLE_NAME) = LOWER('{table}')"
    )
    applied_system_defaults: frozenset[str] = frozenset()
    effective_config_fields: frozenset[str] = frozenset()

    def effective_config_values(self) -> dict[str, Any]:
        return {}

    @staticmethod
    def _is_primitive_staging_table(benchmark: Any, name: str) -> bool:
        from benchbox.core.transactional.benchmark_base import TransactionalBenchmarkBase

        target = getattr(benchmark, "_impl", benchmark)
        return isinstance(target, TransactionalBenchmarkBase) and name.lower() in target._STAGING_TABLE_NAMES

    def _record_primitive_ddl(
        self, benchmark: Any, connection: Any, statement: str, *, before: set[str] | None = None
    ) -> None:
        if not self._creation_scope_is_current:
            self._scope_created_tables(connection)
            self._creation_scope_is_current = self._inside_create_schema
        name = self.remember_created_table(statement, before=before)
        self._record_primitive_table_created(benchmark, connection, name)

    def _record_primitive_table_created(self, benchmark: Any, connection: Any, table_name: str | None) -> None:
        from benchbox.core.transactional.benchmark_base import TransactionalBenchmarkBase

        target = getattr(benchmark, "_impl", benchmark)
        if table_name is not None and self.stores_staging_ownership and isinstance(target, TransactionalBenchmarkBase):
            target.record_created_staging_table(self._staging_ownership_connection(connection), table_name.lower())

    def _staging_ownership_connection(self, connection: Any) -> PlatformAdapterConnection:
        raw = self._raw_schema_connection(connection)
        rewrites = getattr(type(raw), "rewrites_statements", False)
        return PlatformAdapterConnection(raw, self, maintenance_mode=rewrites)

    def _staging_ownership_claim(self, benchmark: Any, connection: Any) -> None:
        from benchbox.core.transactional.benchmark_base import TransactionalBenchmarkBase

        target = getattr(benchmark, "_impl", benchmark)
        if not isinstance(target, TransactionalBenchmarkBase) or self.is_dry_run or self.schema_is_namespace_only:
            return
        connection = self._raw_schema_connection(connection)
        self.claim_database_for_schema(benchmark, connection, commit_marker=False)
        if not self.stores_staging_ownership:
            return
        wrapped = self._staging_ownership_connection(connection)
        dialect = getattr(self, "operation_platform_key", None) or self.get_target_dialect()

        if not target.record_staging_ownership(wrapped, dialect, force=self.force_recreate):
            target.require_staging_ownership(wrapped)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        declared = next(
            (klass.__dict__["from_config"] for klass in cls.__mro__ if "from_config" in klass.__dict__), None
        )
        if isinstance(declared, classmethod) and not getattr(declared.__func__, "rejects_removed_keywords", False):
            cls.from_config = classmethod(_rejecting_removed_keywords(declared.__func__))
        schema = next(
            (klass.__dict__["create_schema"] for klass in cls.__mro__ if "create_schema" in klass.__dict__), None
        )
        if (
            inspect.isfunction(schema)
            and not getattr(schema, "__isabstractmethod__", False)
            and not getattr(schema, "records_staging_ownership", False)
        ):
            cls.create_schema = _recording_staging_ownership(schema)

    load_file_layout: str | None = None
    load_layout_requested = False
    load_layout_checked = True
    stores_load_layout = True
    schema_is_namespace_only = False
    stores_staging_ownership = True

    def __init__(self, **config):
        reject_removed_adapter_keywords(type(self), config)
        self.platform_config = config
        self.connection = None
        self.connection_pool = None
        self.logger = logging.getLogger(f"{self.__class__.__name__}")
        self._dialect = self.get_target_dialect()
        self.force_recreate = config.get("force_recreate", False)
        self.drop_unrelated_tables = bool(config.get("drop_unrelated_tables", False))
        self.force_upload = bool(config.get("force_upload", False))
        self.show_query_plans = config.get("show_query_plans", False)
        self.capture_plans = config.get("capture_plans", False)
        self.analyze_plans: bool = config.get("analyze_plans", False)
        self.fetch_mode: str = resolve_fetch_mode(config.get("fetch_mode"), self.default_fetch_mode)
        self.strict_plan_capture = config.get("strict_plan_capture", False)
        self.normalize_plan_literals = config.get("normalize_plan_literals", False)
        self.plan_capture_timeout_seconds = int(config.get("plan_capture_timeout_seconds", 30))
        self.plan_max_depth = int(config.get("plan_max_depth", DEFAULT_PLAN_MAX_DEPTH))
        self.plan_query_filter: set[str] | None = parse_plan_query_filter(config.get("plan_queries"))
        self.plan_capture_scope: str = config.get("plan_capture_scope") or PLAN_CAPTURE_SCOPE_ALL
        self._plan_capture_phase: str | None = None
        self._plan_capture_lock = threading.Lock()
        self._plan_capture_phase_active: bool = False
        self._phase_recorded_queries: dict[str, str] = {}
        self._phase_recorded_frames: dict[str, Any] = {}
        self.tuning_enabled = config.get("tuning_enabled", False)
        self.driver_package = config.get("driver_package")
        self.driver_version_requested = config.get("driver_version") or config.get("driver_version_requested")
        self.driver_version_resolved = config.get("driver_version_resolved")
        self.driver_version_actual = config.get("driver_version_actual")
        self.driver_runtime_strategy = config.get("driver_runtime_strategy")
        self.driver_runtime_path = config.get("driver_runtime_path")
        self.driver_runtime_python_executable = config.get("driver_runtime_python_executable")
        self.driver_auto_install_used = bool(config.get("driver_auto_install_used", False))

        _legacy_tuning_config = config.get("unified_tuning_configuration")
        if isinstance(_legacy_tuning_config, dict):
            _legacy_tuning_config = None
        self.unified_tuning_configuration = config.get("tuning_config") or _legacy_tuning_config
        self.tuning_source: str | None = config.get("tuning_source")
        self.tuning_source_file: str | None = config.get("tuning_source_file")
        self._applied_tuning_ledger: AppliedTuningLedger | None = None
        self._tuning_marker_save_failed = False

        self.apply_verbosity(VerbositySettings.from_mapping(config))

        self.database_was_reused = False

        self.table_mode: str = "native"
        self.external_format: str | None = None
        self.requested_table_format: str | None = None

        self._initial_dry_run = bool(config.get("dry_run", False))
        self.dry_run = self._initial_dry_run
        self.dry_run_mode = False
        self.captured_sql = []
        self.query_counter = 0

        self.enable_validation = config.get("enable_validation", False)

        self._last_throughput_test_result = None
        self._last_maintenance_test_result: dict[str, Any] | None = None
        self._second_throughput_test_result = None
        self._second_maintenance_test_result: dict[str, Any] | None = None
        self._last_power_workload_timing: tuple[str, str, int] | None = None
        self._last_per_table_timings: dict[str, Any] | None = None
        self._sorted_ingestion_applied_tables: list[str] = []
        self._sorted_ingestion_total_apply_seconds: float = 0.0
        self._post_load_maintenance_seconds: float = 0.0
        self._post_load_maintenance_tables: list[str] = []
        self._post_load_maintenance_by_table: dict[str, float] = {}
        self._post_load_maintenance_errors: int = 0
        self._reset_plan_capture_stats()
        self._client_link_metadata: dict[str, Any] | None = None
        self._link_probe_timed_out = False
        self._post_measurement_contained = False
        self._contained_throughput_result: Any = None

    def _reset_run_scoped_state(self) -> None:
        self.database_was_reused = False
        self._pending_tuning_generation = None
        self._existing_db_decided = False
        self._load_source = None
        self._last_power_test_result = None
        self._last_throughput_test_result = None
        self._last_maintenance_test_result = None
        self._second_throughput_test_result = None
        self._second_maintenance_test_result = None
        self._last_power_workload_timing = None
        self._last_per_table_timings: dict[str, Any] | None = None
        self._sorted_ingestion_applied_tables = []
        self._sorted_ingestion_total_apply_seconds = 0.0
        self._post_load_maintenance_seconds = 0.0
        self._post_load_maintenance_tables = []
        self._post_load_maintenance_by_table = {}
        self._post_load_maintenance_errors = 0
        self._reset_plan_capture_stats()
        self._client_link_metadata = None
        self._link_probe_timed_out = False
        self._post_measurement_contained = False
        self._contained_throughput_result = None
        self.reset_query_engine_observation()
        if self.dry_run_mode:
            self.captured_sql = []
            self.query_counter = 0

    @staticmethod
    @abstractmethod
    def add_cli_arguments(parser) -> None:

        pass

    @classmethod
    @abstractmethod
    def from_config(cls, config: dict[str, Any]):

        pass

    @property
    def is_dry_run(self) -> bool:
        return bool(getattr(self, "dry_run", False) or getattr(self, "dry_run_mode", False))

    @property
    def platform_name(self) -> str:
        return self.__class__.__name__

    @property
    def canonical_platform_type(self) -> str:
        platform_config = getattr(self, "platform_config", None)
        config_type = platform_config.get("type") if isinstance(platform_config, dict) else None
        if config_type:
            return str(config_type).strip().lower()
        return self.platform_name.strip().lower().replace(" ", "-")

    def get_tuning_introspector(self) -> Introspector | None:
        return None

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": self.platform_name.lower(),
            "platform_name": self.platform_name,
            "platform_version": "unknown",
            "connection_mode": "unknown",
            "host": None,
            "port": None,
            "configuration": {},
            "client_library_version": None,
            "embedded_library_version": None,
        }
        if self.driver_package:
            platform_info["driver_package"] = self.driver_package
        if self.driver_version_requested:
            platform_info["driver_version_requested"] = self.driver_version_requested
        if self.driver_version_resolved:
            platform_info["driver_version_resolved"] = self.driver_version_resolved
        if self.driver_version_actual:
            platform_info["driver_version_actual"] = self.driver_version_actual
        if self.driver_runtime_strategy:
            platform_info["driver_runtime_strategy"] = self.driver_runtime_strategy
        return platform_info

    handles_spark_session_config: bool = False

    def _drop_unhandled_spark_session_config(self, tuning_config: Any) -> None:
        ledger = self._applied_tuning_ledger
        if self.handles_spark_session_config or not self.tuning_enabled or tuning_config is None or ledger is None:
            return
        spark_map = getattr(tuning_config.platform_optimizations, "spark", None) or {}
        if not spark_map:
            return
        reason = f"{self.platform_name} does not apply the spark session-config map"
        self.logger.warning(f"Tuned session config not applied: {reason} ({', '.join(sorted(spark_map))})")
        for key in sorted(spark_map):
            qualified = key if key.startswith("spark.") else f"spark.{key}"
            ledger.record_dropped(f"spark_session_config:{qualified}", reason)

    def _drop_unhandled_session_maps(self, tuning_config: Any) -> None:
        self._drop_unhandled_spark_session_config(tuning_config)
        self._drop_unhandled_clickhouse_settings(tuning_config)

    handles_clickhouse_settings: bool = False

    def _drop_unhandled_clickhouse_settings(self, tuning_config: Any) -> None:
        ledger = self._applied_tuning_ledger
        if self.handles_clickhouse_settings or not self.tuning_enabled or tuning_config is None or ledger is None:
            return
        optimizations = tuning_config.platform_optimizations
        session = getattr(optimizations, "clickhouse_settings", None) or {}
        per_query = getattr(optimizations, "clickhouse_query_settings", None) or {}
        intents = [f"clickhouse_settings:{name}" for name in sorted(session)]
        intents.extend(
            f"clickhouse_query_settings:{benchmark}.{query_id}.{name}"
            for benchmark, queries in sorted(per_query.items())
            for query_id, settings in sorted(queries.items())
            for name in sorted(settings)
        )
        if not intents:
            return
        reason = f"{self.platform_name} does not apply ClickHouse settings maps"
        self.logger.warning(f"Tuned ClickHouse settings not applied: {reason} ({len(intents)} settings)")
        for intent in intents:
            ledger.record_dropped(intent, reason)

    def capture_effective_session_config(self, connection: Any, snapshot: str) -> None:
        return None

    def effective_session_config_payload(self) -> dict[str, Any] | None:
        return None

    def effective_session_config_report(self) -> list[str]:
        return []

    @abstractmethod
    def create_connection(self, **connection_config) -> Any:

        pass

    @abstractmethod
    def create_schema(self, benchmark, connection: Any) -> float:

        pass

    @abstractmethod
    def apply_platform_optimizations(self, platform_config: PlatformOptimizationConfiguration, connection: Any) -> None:

        pass

    @abstractmethod
    def apply_constraint_configuration(
        self,
        primary_key_config: PrimaryKeyConfiguration,
        foreign_key_config: ForeignKeyConfiguration,
        connection: Any,
    ) -> None:

        pass

    @abstractmethod
    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:

        pass

    def materialize_schema_only_tables(self, benchmark, connection: Any) -> dict[str, int]:
        self.logger.debug(f"materialize_schema_only_tables not implemented for {self.__class__.__name__}")
        return {}

    def tpcdi_hooks(self) -> Any:
        return None

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        raise NotImplementedError(f"{self.platform_name} does not support external table mode")

    def upload_manifest(self, manifest_path: Path, remote_path: str) -> bool:
        self.logger.debug(f"upload_manifest not implemented for {self.__class__.__name__} (remote_path={remote_path})")
        return False

    @abstractmethod
    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:

        pass

    def gather_statistics(self, connection: Any, table_names: list[str]) -> tuple[str, int]:
        analyze_tables = getattr(self, "analyze_tables", None)
        if callable(analyze_tables):
            analyze_tables(connection)
            return "explicit", len(table_names)
        analyze_table = getattr(self, "analyze_table", None)
        if callable(analyze_table):
            for table_name in table_names:
                analyze_table(connection, table_name)
            return "explicit", len(table_names)
        return "unsupported", 0

    def reset_statistics(self, connection: Any, table_names: list[str]) -> str:
        self.logger.debug(
            f"reset_statistics not implemented for {self.__class__.__name__}; "
            "no generic drop-stats primitive, deferring to the gather_statistics rebuild"
        )
        return "unsupported"

    def run_statistics_phase(
        self,
        benchmark: Any,
        connection: Any,
        *,
        benchmark_name: str = "",
        table_names: list[str] | None = None,
        reset: bool | None = None,
        collect_per_table_timing: bool = False,
    ) -> StatisticsGatheringPhase | None:
        from benchbox.core.benchmark_registry import get_benchmark_metadata

        slug = (benchmark_name or "").lower()
        metadata = get_benchmark_metadata(slug) if slug else None
        if not (metadata or {}).get("supports_statistics_phase"):
            quiet_console.print(
                f"⏭️  Statistics phase requested but benchmark '{slug or 'unknown'}' has not opted in; "
                "skipping (load keeps legacy statistics semantics)"
            )
            return None

        names = table_names or _resolve_benchmark_table_names(benchmark)
        quiet_console.print("Gathering optimizer statistics...")
        start_time = mono_time()

        stats_lifecycle: str | None = None
        if reset:
            try:
                stats_lifecycle = self.reset_statistics(connection, names) or "unsupported"
            except Exception as exc:
                self.logger.warning(f"Statistics reset failed, continuing with rebuild: {exc}")
                stats_lifecycle = "unsupported"
        elif reset is False:
            stats_lifecycle = "persist"

        per_table_ms: dict[str, int] | None = None
        use_per_table_loop = (
            collect_per_table_timing
            and type(self).gather_statistics is PlatformAdapter.gather_statistics
            and callable(getattr(self, "analyze_table", None))
            and not callable(getattr(self, "analyze_tables", None))
        )
        try:
            if use_per_table_loop:
                per_table_ms = {}
                analyze_table = self.analyze_table
                for table_name in names:
                    table_start = mono_time()
                    analyze_table(connection, table_name)
                    per_table_ms[table_name] = int(elapsed_seconds(table_start) * 1000)
                stats_mode, tables_analyzed = "explicit", len(names)
            else:
                stats_mode, tables_analyzed = self.gather_statistics(connection, names)
        except Exception as exc:
            self.logger.warning(f"Statistics phase failed: {exc}")
            return StatisticsGatheringPhase(
                duration_ms=int(elapsed_seconds(start_time) * 1000),
                status="FAILED",
                stats_mode="explicit",
                tables_analyzed=0,
                error_message=str(exc),
                stats_lifecycle=stats_lifecycle,
            )
        return StatisticsGatheringPhase(
            duration_ms=int(elapsed_seconds(start_time) * 1000),
            status="COMPLETED",
            stats_mode=stats_mode,
            tables_analyzed=tables_analyzed,
            stats_lifecycle=stats_lifecycle,
            per_table_ms=(per_table_ms or None),
        )

    @abstractmethod
    def execute_query(
        self,
        connection: Any,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:

        pass

    def begin_task_attempt_count(self, connection: Any) -> None:
        pass

    def failed_task_attempts(self, connection: Any) -> int | str | None:
        return None

    def _adopt_run_connection(self, connection: Any) -> None:
        self.connection = connection
        self.begin_task_attempt_count(connection)

    def _record_session_facts(self, result: Any, connection: Any) -> Any:
        result.effective_session_config = self.effective_session_config_payload()
        result.failed_task_attempts = self.failed_task_attempts(connection)
        return result

    def close_connection(self, connection: Any) -> None:
        if connection and hasattr(connection, "close"):
            connection.close()

    def ensure_stream_sessions_supported(self, connection: Any = None) -> None:
        return None

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Any:
        del benchmark_type
        if self.stream_connection_capability is StreamConnectionCapability.INDEPENDENT_CONNECTION:
            raise NotImplementedError(
                f"{self.platform_name} declares stream_connection_capability="
                "StreamConnectionCapability.INDEPENDENT_CONNECTION but does not override "
                "new_stream_connection() to open an independent per-stream connection/session."
            )
        return _make_stream_cursor(connection)

    def validate_platform_capabilities(self, benchmark_type: str) -> ValidationResult:
        errors = []
        warnings = []

        platform_info = {
            "platform": self.platform_name,
            "benchmark_type": benchmark_type,
            "dry_run_mode": self.dry_run_mode,
        }

        if benchmark_type.lower() not in ["tpcds", "tpch"]:
            warnings.append(f"Benchmark type '{benchmark_type}' may not be fully supported")

        return ValidationResult(
            is_valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            details=platform_info,
        )

    def _apply_run_plan_flags(self, run_config: Mapping[str, Any]) -> dict[str, Any]:
        snapshot = {
            "capture_plans": self.capture_plans,
            "show_query_plans": self.show_query_plans,
            "analyze_plans": self.analyze_plans,
            "strict_plan_capture": self.strict_plan_capture,
            "plan_capture_scope": self.plan_capture_scope,
            "plan_query_filter": self.plan_query_filter,
            "normalize_plan_literals": self.normalize_plan_literals,
            "plan_capture_timeout_seconds": self.plan_capture_timeout_seconds,
        }
        new_capture_plans = bool(run_config["capture_plans"]) if "capture_plans" in run_config else self.capture_plans
        new_show_query_plans = (
            bool(run_config["show_query_plans"])
            if run_config.get("show_query_plans") is not None
            else self.show_query_plans
        )
        new_analyze_plans = (
            bool(run_config["analyze_plans"]) if run_config.get("analyze_plans") is not None else self.analyze_plans
        )
        new_strict_plan_capture = (
            bool(run_config["strict_plan_capture"]) if "strict_plan_capture" in run_config else self.strict_plan_capture
        )
        new_normalize_plan_literals = (
            bool(run_config["normalize_plan_literals"])
            if "normalize_plan_literals" in run_config
            else self.normalize_plan_literals
        )
        new_plan_capture_timeout_seconds = (
            int(run_config["plan_capture_timeout_seconds"])
            if run_config.get("plan_capture_timeout_seconds") is not None
            else self.plan_capture_timeout_seconds
        )
        self.plan_capture_scope = run_config.get("plan_capture_scope") or self.plan_capture_scope
        if run_config.get("plan_queries") is not None:
            self.plan_query_filter = parse_plan_query_filter(run_config["plan_queries"])
        self.capture_plans = new_capture_plans
        self.show_query_plans = new_show_query_plans
        self.analyze_plans = new_analyze_plans
        self.strict_plan_capture = new_strict_plan_capture
        self.normalize_plan_literals = new_normalize_plan_literals
        self.plan_capture_timeout_seconds = new_plan_capture_timeout_seconds
        return snapshot

    def _restore_strict_and_scope(self, snapshot: dict[str, Any]) -> None:
        self.strict_plan_capture = snapshot["strict_plan_capture"]
        self.plan_capture_scope = snapshot["plan_capture_scope"]
        self.plan_query_filter = snapshot["plan_query_filter"]

    def _plan_capture_stats(self, query_results: list[dict[str, Any]]) -> tuple[int, int, list[dict[str, Any]]]:
        return compute_plan_capture_stats(
            query_results,
            self.capture_plans,
            existing_errors=list(self.plan_capture_errors),
            scope=self.plan_capture_scope,
            unrecorded_error=self._unrecorded_plan_error,
        )

    @staticmethod
    def _record_query_diagnostics(
        metadata: dict[str, Any], benchmark_id: str, results: list[dict[str, Any]], paired: dict[str, Any] | None
    ) -> None:
        if paired is not None:
            metadata["paired_diagnostics"] = paired
        if benchmark_id == "read_primitives":
            from benchbox.core.read_primitives.sampling import sampling_draws

            if draws := sampling_draws(results):
                metadata["sampling"] = draws

    def _record_data_provenance(
        self,
        run_config: dict[str, Any],
        benchmark: Any,
        benchmark_id: str,
        connection: Any,
        table_stats: Mapping[str, int] | None,
    ) -> None:
        run_config.update(
            money_record(
                sql_money_type(
                    benchmark,
                    benchmark_id,
                    None if self._post_measurement_contained else connection,
                    table_stats or (),
                    self.loaded_column_types,
                    self.declared_decimal_money_type,
                )
            )
        )
        query_generator = resolve_query_generator_provenance(benchmark)
        if query_generator is not None:
            run_config[QUERY_GENERATOR_KEY] = query_generator

    def _prepare_pairing(self, benchmark: Any, run_config: dict[str, Any]) -> bool:
        if (
            getattr(benchmark, "paired", False) is not True
            and getattr(getattr(benchmark, "_impl", None), "paired", False) is not True
        ):
            return False
        from benchbox.platforms.paired_sql import validate_paired_request

        validate_paired_request(self, benchmark, run_config)
        return True

    def _post_measurement_queries(
        self, benchmark: Any, connection: Any, run_config: dict[str, Any], paired: bool
    ) -> tuple[float, dict[str, Any] | None]:
        probe_elapsed_s = self._collect_post_measurement_metadata(connection, run_config)
        if not paired:
            return probe_elapsed_s, None
        queries = self._get_dialect_queries(
            benchmark,
            benchmark_slug=run_config.get("benchmark_name", ""),
            connection=None if self._post_measurement_contained else connection,
        )
        from benchbox.core.errors import PlanCaptureError
        from benchbox.core.exceptions import RunTimeoutError
        from benchbox.platforms.paired_sql import run_paired_diagnostics

        paired_start = mono_time()
        try:
            report = run_paired_diagnostics(self, benchmark, connection, queries, run_config)
        except (PlanCaptureError, RunTimeoutError):
            raise
        except Exception as exc:
            self.logger.exception("Paired diagnostics failed after measurement")
            report = {"version": 1, "status": "failed", "error_type": type(exc).__name__}
        return probe_elapsed_s + elapsed_seconds(paired_start), report

    def _check_benchmark_support(self, benchmark: Any) -> None:
        from benchbox.core.run_service import RunRefusedError, decimal_refusal

        reason = decimal_refusal(self.platform_name, benchmark)
        if reason:
            raise RunRefusedError(reason)
        if get_benchmark_id_for_class_name(type(benchmark).__name__) == "vector_search":
            from benchbox.core.run_service import refuse_unsupported_run

            refuse_unsupported_run(
                "vector_search", platform=self.canonical_platform_type, mode="sql", table_mode=self.table_mode
            )

    def _run_queries_and_diagnostics(
        self, benchmark: Any, connection: Any, run_config: dict[str, Any], paired: bool, benchmark_id: str
    ) -> tuple[list[dict[str, Any]], float, dict[str, Any] | None]:
        if benchmark_id == "tpchavoc":
            from benchbox.core.tpchavoc.revenue import revenue_scope

            scope = revenue_scope(
                benchmark, run_config.get("seed"), benchmark.scale_factor, run_config.get("stream_id") or 0, run_config
            )
        else:
            scope = nullcontext()
        with scope:
            self.open_engine_observation_window()
            try:
                results = self._execute_queries_by_type(benchmark, connection, run_config)
            finally:
                self.close_engine_observation_window()
            elapsed, report = self._post_measurement_queries(benchmark, connection, run_config, paired)
            if benchmark_id == "tpchavoc" and report is not None:
                from benchbox.core.tpchavoc.revenue import revenue_inputs

                report["parameters"] = revenue_inputs()
            return results, elapsed, report

    def _validate_tuning_for_run(self, effective_tuning_config: Any, benchmark: Any) -> None:
        quiet_console.print("Validating unified tuning configuration...")
        tuning_errors, tuning_warnings = effective_tuning_config.validate_for_platform_detailed(
            self.canonical_platform_type,
            benchmark_id=get_benchmark_id_for_class_name(type(benchmark).__name__),
        )
        for warning in tuning_warnings:
            self.logger.warning(f"Tuning configuration warning: {warning}")
        if tuning_errors:
            raise ValueError(f"Invalid tuning configuration: {'; '.join(tuning_errors)}")
        quiet_console.print("✅ Unified tuning configuration validated")

    def run_enhanced_benchmark(self, benchmark, **run_config) -> EnhancedBenchmarkResults:
        start_time = mono_time()
        execution_id = str(uuid.uuid4())[:8]
        self._reset_run_scoped_state()
        plan_capture_config = self._apply_run_plan_flags(run_config)
        resource_start_snapshot = self._collect_resource_utilization()
        previous_connection, caller_connection = self.connection, _take_caller_connection(run_config)

        try:
            paired = self._prepare_pairing(benchmark, run_config)
            data_generation_phase = self._create_enhanced_data_generation_phase(benchmark)

            effective_tuning_config = self.get_effective_tuning_configuration()
            if self.tuning_enabled and effective_tuning_config:
                self._validate_tuning_for_run(effective_tuning_config, benchmark)

            quiet_console.print(f"Connecting to {self.platform_name}...")
            self.log_very_verbose(f"database_was_reused flag BEFORE connection: {self.database_was_reused}")
            self.benchmark = self.benchmark_instance = benchmark
            self._drift_validation_result = None
            connection = self._open_run_connection(caller_connection, benchmark, run_config)
            self.log_very_verbose(f"database_was_reused flag AFTER connection: {self.database_was_reused}")

            self._start_applied_tuning_ledger()
            enter_run_phase("load")

            self.log_verbose(f"Checking database_was_reused flag before schema creation: {self.database_was_reused}")
            if self.database_was_reused:
                (
                    schema_time,
                    schema_creation_phase,
                    loading_time,
                    table_stats,
                    data_loading_phase,
                    tuning_metadata_saved,
                ) = self._setup_reused_database_phases(benchmark, connection)
            else:
                (
                    schema_time,
                    schema_creation_phase,
                    loading_time,
                    table_stats,
                    data_loading_phase,
                    tuning_metadata_saved,
                ) = self._setup_fresh_database_phases(benchmark, connection, effective_tuning_config)

            quiet_console.print("Validating benchmark data...")
            validation_phase = self._create_enhanced_validation_phase(benchmark, connection, table_stats)

            tunings_applied_dict = None
            requested_config_hash = None
            if self.tuning_enabled and effective_tuning_config:
                tunings_applied_dict = effective_tuning_config.to_dict()
                requested_config_hash = effective_tuning_config.get_configuration_hash()

            for _dropped in self._applied_tuning_ledger.dropped:
                self.logger.warning(
                    "Requested tuning intent not applied: %s (%s)",
                    _dropped.intent,
                    _dropped.reason,
                )

            tuning_validation_status = tuning_trust.apply_phase_status(self, bool(effective_tuning_config))

            if self._check_validation_failure(validation_phase):
                failed_result = self._create_failed_benchmark_result(
                    benchmark,
                    validation_phase,
                    table_stats,
                    loading_time,
                    schema_creation_phase,
                    data_loading_phase,
                    tunings_applied_dict,
                    tuning_validation_status,
                    tuning_metadata_saved,
                    requested_config_hash,
                    per_table_timings=getattr(self, "_last_per_table_timings", None),
                )
                self._attach_applied_ledger_payload(failed_result, tuning_validation_status)
                return self._record_session_facts(failed_result, connection)

            quiet_console.print("✅ Data validation passed")

            self._fold_layout_operations_into_ledger()
            self._reconcile_requested_tuning(effective_tuning_config)
            if self.tuning_enabled and effective_tuning_config and not self.database_was_reused:
                quiet_console.print(self._applied_tuning_ledger.describe_outcome())

            benchmark_type = run_config.get("benchmark_type", "olap")
            self.configure_for_benchmark(self._session_recording_connection(connection), benchmark_type)
            self._drop_unhandled_session_maps(effective_tuning_config)
            self.capture_effective_session_config(connection, "after_configuration")

            statistics_phase = None
            if run_config.get("gather_statistics"):
                statistics_phase = self.run_statistics_phase(
                    benchmark,
                    connection,
                    benchmark_name=run_config.get("statistics_benchmark_name") or run_config.get("benchmark_name", ""),
                    table_names=sorted(table_stats) if table_stats else None,
                    reset=run_config.get("stats_reset"),
                    collect_per_table_timing=bool(run_config.get("stats_per_table_timing", False)),
                )

            benchmark_id = normalize_benchmark_id(str(run_config.get("benchmark_name") or ""))
            apply_load_end_seed(run_config, benchmark_id, official=bool(run_config.get("official")))
            enter_run_phase("execute")
            test_execution_type = run_config.get("test_execution_type", "standard")
            quiet_console.print(f"Executing benchmark queries ({test_execution_type} mode)...")
            self.capture_effective_session_config(connection, "run_start")
            for line in self.effective_session_config_report():
                quiet_console.print(line)
            self._last_throughput_test_result = None
            query_results, probe_elapsed_s, paired_report = self._run_queries_and_diagnostics(
                benchmark, connection, run_config, paired, benchmark_id
            )
            query_executions = self._create_standard_execution_phase(query_results, "standard")

            total_duration = exclude_probe_wall_time(elapsed_seconds(start_time), probe_elapsed_s)

            setup_phase = SetupPhase(
                data_generation=data_generation_phase,
                schema_creation=schema_creation_phase,
                data_loading=data_loading_phase,
                validation=validation_phase,
                statistics_gathering=statistics_phase,
                post_load_maintenance=self.build_post_load_maintenance_phase(),
                merge_settle=self.build_merge_settle_phase(),
                database_reused=bool(self.database_was_reused),
            )

            execution_phases, total_exec_time, power_test_phase, throughput_test_phase = self._build_execution_phases(
                query_results,
                query_executions,
                run_config,
                setup_phase,
                power_workload_timing=self._last_power_workload_timing,
            )

            platform_info, normalized_metadata = self._collect_platform_metadata(
                None if self._post_measurement_contained else connection
            )
            execution_metadata, system_profile, anonymous_machine_id = self._build_execution_metadata(run_config)
            self._record_query_diagnostics(execution_metadata, benchmark_id, query_results, paired_report)
            identity = execution_metadata["run_config"]
            self._record_data_provenance(identity, benchmark, benchmark_id, connection, table_stats)

            kept_tables = reused_tables(getattr(self, "_last_per_table_timings", None))
            total_rows_loaded = loaded_row_total(table_stats, kept_tables)
            data_size_mb = self._calculate_data_size(benchmark)

            resource_snapshot = self._collect_resource_utilization()
            execution_metadata["resource_utilization_start"] = resource_start_snapshot
            performance_summary = self._summarize_performance_characteristics(
                query_results=query_results,
                total_duration=total_duration,
                total_rows_loaded=total_rows_loaded,
            )

            power_at_size = power_test_phase.power_at_size if power_test_phase else None
            throughput_at_size = throughput_test_phase.throughput_at_size if throughput_test_phase else None

            eet = run_config.get("_effective_execution_type")
            execution_type = eet if eet is not None else run_config.get("test_execution_type", "standard")

            _plans_captured, _failures, _plan_errors = self._plan_capture_stats(query_results)

            (
                final_tuning_status,
                applied_ledger_payload,
                applied_ledger_hash,
                applied_receipt_payload,
            ) = tuning_trust.read_back_applied_ledger(
                self, connection, tuning_validation_status, bool(effective_tuning_config)
            )

            result = benchmark.create_enhanced_benchmark_result(
                platform=self.platform_name,
                query_results=query_results,
                execution_metadata=execution_metadata,
                phases=execution_phases,
                resource_utilization=resource_snapshot,
                performance_characteristics=performance_summary,
                query_plans_captured=_plans_captured,
                plan_capture_failures=_failures,
                plan_capture_errors=_plan_errors,
                execution_id=execution_id,
                duration_seconds=total_duration,
                data_loading_time=loading_time,
                schema_creation_time=schema_time,
                total_rows_loaded=total_rows_loaded,
                data_size_mb=data_size_mb,
                table_statistics=table_stats or {},
                per_table_timings=getattr(self, "_last_per_table_timings", None),
                platform_info=platform_info,
                **normalized_metadata,
                tunings_applied=tunings_applied_dict,
                tuning_validation_status=final_tuning_status,
                tuning_metadata_saved=tuning_metadata_saved,
                tuning_config_hash=requested_config_hash,
                applied_tuning_ledger=applied_ledger_payload,
                applied_ledger_hash=applied_ledger_hash,
                tuning_source_file=self.tuning_source_file,
                tuning_source=self.tuning_source,
                system_profile=system_profile,
                anonymous_machine_id=anonymous_machine_id,
                validation_status=self._determine_overall_validation_status(validation_phase),
                validation_details=validation_phase.validation_details,
                power_at_size=power_at_size,
                throughput_at_size=throughput_at_size,
                test_execution_type=execution_type,
            )
            self._record_session_facts(result, connection)
            self.stamp_timing_contract(result)
            return result

        finally:
            self.capture_plans = plan_capture_config["capture_plans"]
            self.show_query_plans = plan_capture_config["show_query_plans"]
            self.analyze_plans = plan_capture_config["analyze_plans"]
            self._restore_strict_and_scope(plan_capture_config)
            self.normalize_plan_literals = plan_capture_config["normalize_plan_literals"]
            self.plan_capture_timeout_seconds = plan_capture_config["plan_capture_timeout_seconds"]
            self._close_run_connection(caller_connection, previous_connection)

    def _defer_connection_close_until_quiescent(self, connection: Any, throughput_result: Any) -> None:
        if throughput_result is None:
            self.close_connection(connection)
            return

        def _close_when_quiescent() -> None:
            while not await_quiescence(throughput_result, timeout=1.0):
                pass
            try:
                self.close_connection(connection)
            except Exception as exc:
                self.logger.warning("Deferred benchmark connection cleanup failed: %r", exc)

        threading.Thread(
            target=_close_when_quiescent,
            name="benchbox-throughput-connection-cleanup",
            daemon=True,
        ).start()

    def _collect_post_measurement_metadata(self, connection: Any, run_config: Mapping[str, Any]) -> float:
        if self._post_measurement_contained:
            self._client_link_metadata = {
                "collection_status": "unavailable",
                "source": "unavailable",
                "client_region": None,
                "client_cloud": None,
                "statement_overhead_ms": None,
                "collection_error_class": "OutstandingThroughputWork",
                "collection_error_message": (
                    "Post-measurement metadata collection was skipped because a timed-out "
                    "throughput worker still owns benchmark resources."
                ),
            }
            self._link_probe_timed_out = True
            return 0.0

        probe_start = mono_time()
        self._collect_client_link_metadata(connection, run_config)
        return elapsed_seconds(probe_start)

    def _open_run_connection(self, caller_connection: Any, benchmark: Any, run_config: Mapping[str, Any]) -> Any:
        if caller_connection is None:
            connection = self.create_connection(**(run_config.get("connection") or {}))
            self._adopt_run_connection(connection)
            return connection
        self._require_single_session_run(caller_connection, benchmark, run_config)
        self._uses_caller_connection = True
        self._adopt_run_connection(caller_connection)
        self._require_matching_database(caller_connection)
        self.database_was_reused = True
        return caller_connection

    def _require_single_session_run(self, connection: Any, benchmark: Any, run_config: Mapping[str, Any]) -> None:
        execution_type = run_config.get("test_execution_type", "standard")
        if execution_type not in ("power", "standard"):
            raise ValueError(f"A {execution_type} run opens its own connections; leave out the connection argument")
        if run_config.get("tpch_refresh_functions", getattr(benchmark, "tpch_refresh_functions", False)) is True:
            raise ValueError("TPC-H refresh functions open their own connection; leave out the connection argument")
        if self._has_open_transaction(connection):
            raise RuntimeError("The connection passed in has an open transaction; commit it or roll it back first")

    def _has_open_transaction(self, connection: Any) -> bool:
        driver_state = getattr(connection, "in_transaction", None)
        if isinstance(driver_state, bool):
            return driver_state
        status = getattr(getattr(connection, "info", None), "transaction_status", None)
        if isinstance(status, int):
            return status != 0
        return self._connection_has_active_transaction(connection)

    def _end_run_transaction(self, connection: Any) -> None:
        try:
            if self._has_open_transaction(connection):
                connection.rollback()
        except Exception as exc:
            self.logger.warning("The transaction of the run could not be ended: %r", exc)

    def _require_matching_database(self, connection: Any) -> None:
        from benchbox.platforms.base.validation import DatabaseValidator

        result = DatabaseValidator(self, {}, connection).validate()
        for warning in result.warnings:
            self.logger.warning(warning)
        if result.check_error or not result.is_valid:
            problems = "; ".join(result.issues) or result.check_error
            raise RuntimeError(f"The database of the connection passed in does not fit this run: {problems}")

    def _close_run_connection(self, caller_connection: Any = None, previous_connection: Any = None) -> None:
        if caller_connection is not None:
            if self._uses_caller_connection:
                self._end_run_transaction(caller_connection)
            self.connection = previous_connection
            self._uses_caller_connection = False
            return
        connection = self.connection
        if not connection:
            return
        if self._post_measurement_contained:
            self._defer_connection_close_until_quiescent(connection, self._contained_throughput_result)
        else:
            self.close_connection(connection)
        self.connection = None

    def _collect_client_link_metadata(self, connection: Any, run_config: Mapping[str, Any]) -> None:
        try:
            self._client_link_metadata = self._build_client_link_metadata(connection, run_config)
            self._link_probe_timed_out = bool(
                (self._client_link_metadata or {}).get("collection_error_class") == "TimeoutError"
            )
        except Exception as exc:
            self.logger.warning("Client-link metadata collection failed: %r", exc)
            self._link_probe_timed_out = False
            self._client_link_metadata = {
                "collection_status": "unavailable",
                "source": "unavailable",
                "client_region": None,
                "client_cloud": None,
                "statement_overhead_ms": None,
                "collection_error_class": type(exc).__name__,
                "collection_error_message": f"{type(exc).__name__}: client-link metadata collection failed",
            }

    def _build_client_link_metadata(self, connection: Any, run_config: Mapping[str, Any]) -> dict[str, Any]:
        dry_run = bool(getattr(self, "dry_run_mode", False) or run_config.get("dry_run_mode", False))
        probe_requested = is_probe_requested(run_config.get("link_probe", True)) and not dry_run
        probe_result: dict[str, Any] | None = None
        probed_at: str | None = None
        probe_platform_timing: dict[str, Any] | None = None
        if probe_requested:
            probed_at = utc_now().isoformat()
            statement_id_of = self.probe_statement_id if self.platform_timing_source is not None else None
            probe_result = probe_statement_overhead(connection, statement_id_of=statement_id_of)
            if probe_result.get("statement_ids"):
                probe_platform_timing = self.capture_probe_platform_timing(connection, probe_result["statement_ids"])

        merged_config = {
            **self.platform_config,
            **{key: value for key, value in run_config.items() if value is not None},
        }
        if dry_run:
            region_info: dict[str, Any] = {"client_region": None, "client_cloud": None, "source": "unavailable"}
        else:
            region_info = discover_client_region(merged_config)

        has_region = bool(region_info.get("client_region"))
        probe_available = bool(probe_result and probe_result.get("collection_status") == "available")

        if has_region and probe_available:
            collection_status = "available"
        elif has_region or probe_available:
            collection_status = "partial"
        elif not probe_requested and not has_region:
            collection_status = "not_requested"
        else:
            collection_status = "unavailable"

        client_link: dict[str, Any] = {
            "collection_status": collection_status,
            "source": region_info.get("source", "unavailable"),
            "client_region": region_info.get("client_region"),
            "client_cloud": region_info.get("client_cloud"),
            "statement_overhead_ms": probe_result.get("statement_overhead_ms") if probe_result else None,
            "collection_error_class": probe_result.get("collection_error_class") if probe_result else None,
            "collection_error_message": probe_result.get("collection_error_message") if probe_result else None,
        }
        if probed_at is not None:
            client_link["probed_at"] = probed_at
        if probe_platform_timing is not None:
            client_link["platform_timing"] = probe_platform_timing
        return client_link

    def _collect_platform_metadata(self, connection: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        if self._link_probe_timed_out:
            self.logger.warning(
                "Statement overhead probe timed out; skipping live platform "
                "metadata collection on the possibly-held connection."
            )
            return {}, self._client_link_only_metadata()
        platform_info = self.get_platform_info(connection)
        return platform_info, self._resolve_normalized_metadata(connection, platform_info)

    def _client_link_only_metadata(self) -> dict[str, Any]:
        from benchbox.platforms.cloud_shared import empty_cache_control_receipt, sanitize_cache_control_receipt

        metadata: dict[str, Any] = {}
        if self._client_link_metadata:
            metadata["execution_environment"] = {"client_link": dict(self._client_link_metadata)}
        cached_receipt = getattr(self, "_cache_control_receipt", None)
        if cached_receipt is not None:
            receipt = sanitize_cache_control_receipt(cached_receipt)
            if receipt is None:
                receipt = empty_cache_control_receipt()
                receipt["errors"].append("Cached cache-control receipt has an unsupported shape")
            metadata["platform_compute"] = {"cache_control": receipt}
        return metadata

    def _resolve_normalized_metadata(self, connection: Any, platform_info: Mapping[str, Any] | None) -> dict[str, Any]:
        metadata = self.get_normalized_result_metadata(
            connection=connection,
            platform_info=platform_info,
        )
        if self._client_link_metadata:
            exec_env = metadata.setdefault("execution_environment", {})
            if isinstance(exec_env, dict) and ("client_link" not in exec_env or not exec_env["client_link"]):
                exec_env["client_link"] = dict(self._client_link_metadata)
        return metadata

    def _corroborate_applied_ledger(self, connection: Any, status: str) -> tuple[str, dict[str, Any] | None]:
        return tuning_trust.corroborate_applied_ledger(self, connection, status)

    def _attach_applied_ledger_payload(self, result: Any, status: str) -> None:
        tuning_trust.attach_applied_ledger_payload(self, result, status)

    def _start_applied_tuning_ledger(self) -> None:
        self._applied_tuning_ledger = AppliedTuningLedger()
        self._applied_layout_operations = []

    def _session_recording_connection(self, connection: Any) -> Any:
        tuning_session = self.configure_session_is_tuning
        return recording_connection(
            connection,
            self._applied_tuning_ledger,
            PHASE_SESSION,
            execute_verbs=self.ledger_execute_verbs,
            harness=not tuning_session,
            mechanism=SESSION_CONFIG_MECHANISM if tuning_session else None,
        )

    def _export_load_only_tuning(
        self,
        connection: Any,
        benchmark_type: str,
        effective_tuning_config: Any,
        tuned_run: bool,
    ) -> tuple[Any, Any, Any, Any, Any]:
        tunings_applied_dict = None
        requested_config_hash = None
        if tuned_run:
            tunings_applied_dict = effective_tuning_config.to_dict()
            requested_config_hash = effective_tuning_config.get_configuration_hash()
        self._fold_layout_operations_into_ledger()
        self._reconcile_requested_tuning(effective_tuning_config)
        self.configure_for_benchmark(self._session_recording_connection(connection), benchmark_type)
        apply_status = tuning_trust.apply_phase_status(self, bool(effective_tuning_config))
        final_status, ledger_payload, ledger_hash, _receipt_payload = tuning_trust.read_back_applied_ledger(
            self, connection, apply_status, bool(effective_tuning_config)
        )
        return tunings_applied_dict, requested_config_hash, final_status, ledger_payload, ledger_hash

    def _build_drift_check_payload(self) -> dict[str, Any] | None:
        return tuning_trust.build_drift_check_payload(self)

    def _fold_layout_operations_into_ledger(self) -> None:
        tuning_trust.fold_layout_operations_into_ledger(self)

    def _reconcile_requested_tuning(self, config: Any) -> None:
        tuning_trust.reconcile_requested_tuning(self, config)

    def _benchmark_schema_loader(self, benchmark: Any) -> Callable[[Any], dict[str, int]] | None:
        return None

    def _prepare_tuned_schema(self, benchmark: Any, connection: Any) -> float | None:
        duration = self.create_schema(benchmark, connection) if self.schema_is_namespace_only else None
        if not self.ensure_tuned_run_marker(connection):
            raise RuntimeError("Failed to write the tuned-run marker; refusing to proceed with a tuned run")
        return duration

    def _register_external_tables(self, benchmark, connection: Any, schema_time: float | None, data_dir: Path) -> tuple:
        schema_creation_phase = self._create_enhanced_schema_creation_phase(benchmark, connection, schema_time or 0.0)
        if schema_time is None:
            schema_creation_phase.status = "SKIPPED"

        attaches = getattr(self, "attaches_external_tables", False) is True
        quiet_console.print("Attaching external tables..." if attaches else "Creating external tables...")
        options = {"namespace_ready": True} if schema_time is not None else {}
        table_stats, loading_time, per_table_timings = self.create_external_tables(
            benchmark, connection, data_dir, **options
        )
        require_loaded_tables(benchmark, table_stats)
        _fmt_tag = f" [{self.external_format}]" if self.external_format else ""
        verb = "attached" if attaches else "created"
        quiet_console.print(f"✅ External tables {verb} in {loading_time:.2f}s{_fmt_tag}")
        data_loading_phase = self._create_enhanced_data_loading_phase(table_stats, loading_time, per_table_timings)
        self._last_per_table_timings = per_table_timings
        return schema_time or 0.0, schema_creation_phase, loading_time, table_stats, data_loading_phase

    def _resolve_load_source(self, benchmark: Any, data_dir: Path) -> DataSource | None:
        return DataSourceResolver(
            platform_name=self.platform_name,
            table_mode=self.table_mode,
            platform_config=self.platform_config,
            requested_format=self.requested_table_format,
        ).resolve(benchmark, data_dir)

    def _select_external_sources(self, benchmark: Any, tables: Mapping[str, Any]) -> Any:
        return None

    def _check_load_source(self, benchmark: Any) -> None:
        external = self.table_mode == "external"
        if external:
            self._require_external_support()
            reads_files = getattr(self, "attaches_external_tables", False) is not True
        else:
            reads_files = not is_data_loading_skipped(benchmark)
        if not reads_files or is_cloud_path(getattr(benchmark, "output_dir", "")):
            return
        data_dir = self._load_directory(benchmark)
        checked = self._load_source
        if checked is not None and checked[0] is benchmark and checked[1] == data_dir:
            return
        source = self._resolve_load_source(benchmark, data_dir)
        if external and source is not None:
            self._select_external_sources(benchmark, source.tables)
        self._load_source = None if source is None else (benchmark, data_dir, source)

    def _require_external_support(self) -> None:
        if not self.supports_external_tables:
            raise RuntimeError(f"Platform '{self.platform_name}' does not support --table-mode external")
        validate_fn = getattr(self, "validate_external_table_requirements", None)
        if callable(validate_fn):
            validate_fn()

    @staticmethod
    def _load_directory(benchmark: Any) -> Path:
        return Path(benchmark.output_dir) if hasattr(benchmark, "output_dir") else Path(".")

    def _setup_fresh_database_phases(self, benchmark, connection: Any, effective_tuning_config) -> tuple:
        self._check_load_source(benchmark)
        checked_source, self._load_source = self._load_source, None
        benchmark_schema_loader = self._benchmark_schema_loader(benchmark)
        data_dir = self._load_directory(benchmark)

        self.write_database_marker(connection, defer=True)
        self._drop_leftover_records(connection)
        tuned = self.tuning_enabled and effective_tuning_config
        schema_time = self._prepare_tuned_schema(benchmark, connection) if tuned else None

        if self.table_mode == "external":
            with loading_from(checked_source):
                phases = self._register_external_tables(benchmark, connection, schema_time, data_dir)
            self._finish_pending_marker(connection)
            return (*phases, self._complete_tuned_load(connection) if tuned else False)

        quiet_console.print("Creating database schema...")
        benchmark_schema_stats = None
        if benchmark_schema_loader is not None:
            schema_start = mono_time()
            benchmark_schema_stats = benchmark_schema_loader(connection)
            schema_time = elapsed_seconds(schema_start)
        elif schema_time is None:
            schema_records_ddl = bool(tuned) and not any(
                callable(getattr(self, method_name, None))
                for method_name in ("_record_tuned_sort_key_op", "_record_starrocks_tuning_to_ledger")
            )
            schema_connection = connection
            if schema_records_ddl:
                schema_connection = recording_connection(
                    connection,
                    getattr(self, "_applied_tuning_ledger", None),
                    PHASE_DDL,
                    statement_filter=is_schema_tuning_statement,
                    execute_verbs=self.ledger_execute_verbs,
                )
            schema_time = self.create_schema(benchmark, schema_connection)
        self._finish_pending_marker(connection)
        schema_creation_phase = self._create_enhanced_schema_creation_phase(benchmark, connection, schema_time)

        if tuned:
            quiet_console.print("Applying unified tuning configuration...")
            apply_ledger = self._applied_tuning_ledger or AppliedTuningLedger()
            ledger_before_apply = apply_ledger.snapshot()
            self.apply_unified_tuning(effective_tuning_config, connection)
            quiet_console.print(apply_ledger.describe_apply_step(ledger_before_apply))

        skip_load = benchmark_schema_stats is not None or is_data_loading_skipped(benchmark)
        if skip_load:
            quiet_console.print("Benchmark uses schema only; skipping data loading")
            if benchmark_schema_stats is not None:
                table_stats = benchmark_schema_stats
                require_loaded_tables(benchmark, table_stats)
            else:
                run_skipped_load = getattr(type(benchmark), "run_skipped_data_load", None)
                if callable(run_skipped_load):
                    table_stats = run_skipped_load(benchmark, self, connection)
                else:
                    table_stats = self.materialize_schema_only_tables(benchmark, connection)
            loading_time, per_table_timings = 0.0, {}
        else:
            quiet_console.print("Loading benchmark data...")
            with loading_from(checked_source):
                table_stats, loading_time, per_table_timings = self.load_data(benchmark, connection, data_dir)
            require_loaded_tables(benchmark, table_stats)
            self.require_source_rows_loaded(benchmark, data_dir, table_stats)
            loading_time, per_table_timings = self.exclude_post_load_maintenance(loading_time, per_table_timings)
            quiet_console.print(f"✅ Data loading completed in {loading_time:.2f}s")

        data_loading_phase = self._create_enhanced_data_loading_phase(table_stats, loading_time, per_table_timings)
        if skip_load:
            data_loading_phase.status = "SKIPPED"
        self._last_per_table_timings = per_table_timings
        self.record_loaded_file_layout(connection)

        saved = self._complete_tuned_load(connection) if tuned else False
        return schema_time, schema_creation_phase, loading_time, table_stats, data_loading_phase, saved

    def _complete_tuned_load(self, connection: Any) -> bool:
        quiet_console.print("Saving tuning metadata...")
        saved = self.save_tuning_metadata(connection)
        if not saved and self.tuning_metadata_unsupported_reason() is not None:
            quiet_console.print("⚠️ Tuning metadata is not stored on this platform; tuned runs cannot reuse databases")
        elif self._tuning_marker_save_failed:
            quiet_console.print("Tuning metadata is incomplete; the database cannot be reused")
        elif not saved:
            quiet_console.print("⚠️ Failed to save tuning metadata")
        else:
            quiet_console.print("✅ Tuning metadata saved")
        return saved

    @property
    def column_types_schema(self) -> str:
        return str(getattr(self, "schema", None) or "")

    def loaded_column_types(self, connection: Any, table: str) -> Iterable[tuple[str, str]]:
        if self.column_types_sql is None:
            return catalog_column_types(connection, table)
        sql = self.column_types_sql.format(
            table=validate_sql_identifier(table, "table name"),
            schema=escape_sql_string_literal(self.column_types_schema),
        )
        return [(row[0], row[1]) for row in read_rows(self, connection, sql)]

    def cancel_remote_work(self) -> None:
        return None

    def open_loaded_database(self, benchmark, **connection_config) -> Any:
        self._check_benchmark_support(benchmark)
        self._reset_run_scoped_state()
        self.benchmark = self.benchmark_instance = benchmark
        connection = self.create_connection(**connection_config)
        self.connection = connection
        try:
            if self.database_was_reused:
                raise RuntimeError(f"{self.platform_name} reused an existing database where a fresh load is required")
            self._start_applied_tuning_ledger()
            self._setup_fresh_database_phases(benchmark, connection, self.get_effective_tuning_configuration())
            self.configure_for_benchmark(self._session_recording_connection(connection), "olap")
        except BaseException:
            self.close_connection(connection)
            raise
        return connection

    def run_benchmark(self, benchmark, **run_config) -> EnhancedBenchmarkResults:
        self._check_benchmark_support(benchmark)
        with own_run_deadline(run_config.pop(RUN_TIMEOUT_OPTION_KEY, None)) as deadline:
            if deadline is not None:
                warning = adapter_cleanup_warning(self)
                if warning:
                    self.logger.warning(warning)
            register_remote_cleanup(self, self.cancel_remote_work, self.__class__.__name__)
            try:
                result = self.run_enhanced_benchmark(benchmark, **run_config)
            finally:
                if deadline is not None and (deadline.timeout is not None or deadline.expired):
                    for error in deadline.cancel_remote_work():
                        self.logger.warning(f"Remote cleanup failed: {error}")
        if deadline is not None and deadline.timeout is not None:
            deadline.timeout.partial_result = mark_timed_out(result, deadline)
            raise deadline.timeout
        return result
