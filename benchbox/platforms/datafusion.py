# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    import datafusion as _datafusion
    from datafusion import SessionConfig, SessionContext

    if hasattr(_datafusion, "RuntimeEnv"):
        RuntimeEnv = _datafusion.RuntimeEnv
    elif hasattr(_datafusion, "RuntimeEnvBuilder"):
        RuntimeEnv = _datafusion.RuntimeEnvBuilder
    else:
        raise ImportError("datafusion provides neither RuntimeEnv nor RuntimeEnvBuilder")
except ImportError:
    SessionContext = None
    SessionConfig = None
    RuntimeEnv = None

from benchbox.core.dataframe.schema_utils import extract_schema_columns
from benchbox.core.errors import PlanCaptureError
from benchbox.core.loaded_data import queried_file_layout
from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW
from benchbox.core.results.platform_timing import is_throughput_stream_active
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY, RequestLedger, outside_query_timer
from benchbox.platforms.base import DriverIsolationCapability, PlatformAdapter
from benchbox.platforms.base.arrow_result import fetch_result
from benchbox.platforms.base.data_loading import (
    NO_BENCHMARK,
    DataSource,
    normalize_table_paths,
    path_header_flags,
    prepare_local_load_file,
    resolve_csv_dialect,
)
from benchbox.platforms.base.execution import _throughput_benchmark_id
from benchbox.platforms.base.local_sources import FILE_FORMATS, TABLE_FOLDER_FORMATS, exact_local_sources
from benchbox.platforms.base.no_constraint_mixin import NoConstraintEnforcementMixin
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.file_format import (
    TRAILING_DUMMY_COLUMN,
    detect_compression,
    detect_data_format,
    get_column_names_with_trailing,
    get_data_extension,
    has_trailing_delimiter,
)
from benchbox.utils.iceberg_layout import open_iceberg_directory

logger = logging.getLogger(__name__)

_CSV_TO_PARQUET_STREAM_THRESHOLD = 256 * 1024 * 1024
PLAIN_STRING_TYPES_SETTING = "datafusion.sql_parser.map_string_types_to_utf8view"
DECIMAL_LITERALS_SETTING = "datafusion.sql_parser.parse_float_as_decimal"

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import TuningColumn


class DataFusionCursorCompat:
    def __init__(self, dataframe: Any):
        self._dataframe = dataframe
        self._batches: list[Any] | None = None
        self._rows: list[tuple[Any, ...]] | None = None
        self.rowcount = -1

    def _collect(self) -> list[Any]:
        if self._batches is None:
            self._batches = [batch for batch in self._dataframe.collect() if batch.num_rows > 0]
            self.rowcount = sum(batch.num_rows for batch in self._batches)
        return self._batches

    def _materialize(self) -> list[tuple[Any, ...]]:
        if self._rows is not None:
            return self._rows

        rows: list[tuple[Any, ...]] = []
        for batch in self._collect():
            if batch.num_columns == 0:
                rows.extend([()] * batch.num_rows)
            else:
                rows.extend(zip(*(column.to_pylist() for column in batch.columns), strict=True))

        self._rows = rows
        return rows

    def fetchone(self) -> tuple[Any, ...] | None:
        if self._rows is not None:
            return self._rows[0] if self._rows else None
        batches = self._collect()
        if not batches:
            return None
        return tuple(column[0].as_py() for column in batches[0].columns)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._materialize()


def _datafusion_batches_to_table(batches: list[Any], dataframe: Any) -> Any:
    import pyarrow as pa

    if not batches:
        return pa.Table.from_batches([], schema=dataframe.schema())
    return pa.Table.from_batches(batches)


_UNSAFE_DML_PLAN = re.compile(r"\bJoin\b|subquery", re.IGNORECASE)


def _refuse_unsafe_dml(statement: str, dataframe: Any) -> None:
    plan = dataframe.optimized_logical_plan().display_indent()
    if _UNSAFE_DML_PLAN.search(plan):
        raise RuntimeError(
            "Refusing to run a DataFusion DELETE or UPDATE whose WHERE clause plans as a join or subquery: "
            "DataFusion removes or rewrites every row for such statements without an error "
            f"(apache/datafusion#24657). Statement: {statement.strip()[:300]}"
        )


class DataFusionConnectionCompat:
    def __init__(self, context: Any, session_config: Any = None, runtime: Any = None):
        self._context = context
        self.session_config = session_config
        self.runtime = runtime

    @staticmethod
    def _strip_leading_comments(query: str) -> str:
        statement = query.lstrip()
        while statement.startswith(("--", "/*")):
            terminator = "\n" if statement.startswith("--") else "*/"
            end = statement.find(terminator)
            if end == -1:
                return ""
            statement = statement[end + len(terminator) :].lstrip()
        return statement

    @classmethod
    def _is_row_modifying(cls, query: str) -> bool:
        return cls._strip_leading_comments(query).upper().startswith(("DELETE", "UPDATE"))

    def _lazy_sql(self, query: str, parameters: dict[str, Any] | None = None) -> Any:
        dataframe = self._context.sql(query, param_values=parameters) if parameters else self._context.sql(query)
        if self._is_row_modifying(query):
            _refuse_unsafe_dml(query, dataframe)
        return dataframe

    @classmethod
    def _requires_eager_execution(cls, query: str) -> bool:
        statement = cls._strip_leading_comments(query)
        if not statement:
            return False

        upper_statement = statement.upper()
        eager_prefixes = (
            "INSERT",
            "UPDATE",
            "DELETE",
            "MERGE",
            "CREATE",
            "DROP",
            "ALTER",
            "TRUNCATE",
            "COPY",
        )
        return upper_statement.startswith(eager_prefixes)

    def execute(self, query: str, parameters: Any = None) -> DataFusionCursorCompat:
        if parameters is not None:
            raise ValueError("DataFusion SQL execute() does not support bound parameters in this adapter path")
        from benchbox.platforms.base.mysql_wire import split_sql_statements

        statements = split_sql_statements(query) or [query]
        cursor = DataFusionCursorCompat(self._lazy_sql(statements[0]))
        if self._requires_eager_execution(statements[0]):
            cursor.fetchall()
        for statement in statements[1:]:
            cursor = DataFusionCursorCompat(self._lazy_sql(statement))
            if self._requires_eager_execution(statement):
                cursor.fetchall()
        return cursor

    def sql(self, query: str) -> Any:
        return self._lazy_sql(query)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)


class DataFusionAdapter(NoConstraintEnforcementMixin, PlatformAdapter):
    stores_load_layout = False
    driver_isolation_capability = DriverIsolationCapability.SUPPORTED
    timing_method = TIMING_METHOD_QUERY_ONLY
    supports_external_tables = True
    plan_capture_phase_eligible = True
    ledger_execute_verbs = ("sql",)
    default_fetch_mode = FETCH_MODE_ARROW
    applied_system_defaults = frozenset({"memory_limit"})

    _process_working_dir_lock_depth: dict[str, int] = {}
    _process_working_dir_lock_guard = threading.Lock()

    def effective_config_values(self) -> dict[str, bool]:
        return {PLAIN_STRING_TYPES_SETTING: False, DECIMAL_LITERALS_SETTING: True}

    @property
    def platform_name(self) -> str:
        return "DataFusion"

    def loaded_column_types(self, connection: Any, table: str) -> list[tuple[str, str]]:
        return [(field.name, str(field.type)) for field in connection.table(table).schema()]

    def get_target_dialect(self) -> str:
        return "datafusion"

    def get_table_row_count(self, connection: Any, table: str) -> int:
        return connection.table(table.lower()).count()

    def tpcdi_hooks(self) -> Any:
        from benchbox.platforms.datafusion_tpcdi import DataFusionTPCDIHooks

        return DataFusionTPCDIHooks()

    def preprocess_operation_sql(self, operation_id: str, operation: Any) -> str | None:
        if operation.category.lower() == "bulk_load":
            from benchbox.platforms.datafusion_write_transformer import transform_write_sql

            return transform_write_sql(
                operation_id,
                operation.category,
                operation.write_sql,
                operation.file_dependencies,
            )
        return None

    @staticmethod
    def add_cli_arguments(parser) -> None:
        datafusion_group = parser.add_argument_group("DataFusion Arguments")
        datafusion_group.add_argument(
            "--datafusion-memory-limit",
            type=str,
            default="16G",
            help="DataFusion memory limit (e.g., '16G', '8GB', '4096MB')",
        )
        datafusion_group.add_argument(
            "--datafusion-partitions",
            type=int,
            default=None,
            help="Number of parallel partitions (default: CPU count)",
        )
        datafusion_group.add_argument(
            "--datafusion-format",
            type=str,
            choices=["csv", "parquet"],
            default="parquet",
            help="Data format to use (parquet recommended for performance)",
        )
        datafusion_group.add_argument(
            "--datafusion-temp-dir",
            type=str,
            default=None,
            help="Temporary directory for disk spilling",
        )
        datafusion_group.add_argument(
            "--datafusion-batch-size",
            type=int,
            default=8192,
            help="RecordBatch size for query execution",
        )
        datafusion_group.add_argument(
            "--datafusion-working-dir",
            type=str,
            help="Working directory for DataFusion tables and data",
        )

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from pathlib import Path

        from benchbox.utils.database_naming import generate_database_filename

        nested_options = config.get("options")
        if isinstance(nested_options, dict):
            config = nested_options | config

        adapter_config = {}

        if config.get("working_dir"):
            adapter_config["working_dir"] = config["working_dir"]
        else:
            from benchbox.utils.path_utils import get_benchmark_runs_databases_path

            if config.get("output_dir"):
                data_dir = get_benchmark_runs_databases_path(
                    config["benchmark"],
                    config["scale_factor"],
                    base_dir=Path(config["output_dir"]) / "databases",
                )
            else:
                data_dir = get_benchmark_runs_databases_path(config["benchmark"], config["scale_factor"])

            db_filename = generate_database_filename(
                benchmark_name=config["benchmark"],
                scale_factor=config["scale_factor"],
                platform="datafusion",
                tuning_config=config.get("tuning_config"),
                table_mode=config.get("table_mode"),
            )

            working_dir = data_dir / db_filename
            adapter_config["working_dir"] = str(working_dir)
            working_dir.mkdir(parents=True, exist_ok=True)

        adapter_config["memory_limit"] = config.get("memory_limit", "16G")

        adapter_config["target_partitions"] = (
            config.get("target_partitions") or config.get("partitions") or os.cpu_count()
        )

        adapter_config["data_format"] = config.get("format", "parquet")

        adapter_config["temp_dir"] = config.get("temp_dir")

        adapter_config["batch_size"] = config.get("batch_size", 8192)

        adapter_config["force_recreate"] = config.get("force", False)

        from benchbox.platforms.base.config_utils import FETCH_FORWARD_KEYS, PLAN_FORWARD_KEYS

        for key in (*PLAN_FORWARD_KEYS, *FETCH_FORWARD_KEYS):
            if key in config and config[key] is not None:
                adapter_config[key] = config[key]
        for key in [
            "tuning_config",
            "tuning_enabled",
            "unified_tuning_configuration",
            "tuning_source",
            "tuning_source_file",
            "verbose_enabled",
            "very_verbose",
            "parquet_pushdown",
            "repartition_joins",
        ]:
            if key in config:
                adapter_config[key] = config[key]

        return cls(**adapter_config)

    def __init__(self, **config):
        super().__init__(**config)
        if SessionContext is None:
            raise ImportError("DataFusion not installed. Install with: pip install datafusion")

        self.working_dir = Path(config.get("working_dir", "./datafusion_working"))
        self.memory_limit = config.get("memory_limit", "16G")
        self.target_partitions = config.get("target_partitions", os.cpu_count())
        self.data_format = config.get("data_format", "parquet")
        self.temp_dir = config.get("temp_dir")
        self.batch_size = config.get("batch_size", 8192)
        self.parquet_pushdown = bool(config.get("parquet_pushdown", True))
        self.repartition_joins = bool(config.get("repartition_joins", True))

        self._table_schemas = {}
        self._queried_files: dict[str, list[Path]] = {}
        self.working_dir.mkdir(parents=True, exist_ok=True)

    def collect_queried_file_layout(self) -> dict[str, dict[str, Any]]:
        return queried_file_layout(self._queried_files)

    def apply_ctas_sort(self, table_name: str, tuning_config: Any, connection: Any) -> bool:
        applied = super().apply_ctas_sort(table_name, tuning_config, connection)
        if applied:
            self._queried_files.pop(table_name, None)
        return applied

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "datafusion",
            "platform_name": "DataFusion",
            "connection_mode": "in-memory",
            "configuration": {
                "working_dir": str(self.working_dir),
                "memory_limit": self.memory_limit,
                "target_partitions": self.target_partitions,
                "data_format": self.data_format,
                "temp_dir": self.temp_dir,
                "batch_size": self.batch_size,
                "result_cache_enabled": False,
            },
        }

        try:
            import datafusion as df_module

            live_version = df_module.__version__
            platform_info["client_library_version"] = live_version
            platform_info["platform_version"] = live_version
            platform_info["driver_version_actual"] = live_version
            self.driver_version_actual = live_version
        except (ImportError, AttributeError):
            platform_info["client_library_version"] = None
            platform_info["platform_version"] = None

        if connection is not None:
            try:
                batches = connection.sql("SELECT version() AS engine_version").collect()
                version_text = batches[0].column(0)[0].as_py()
                if isinstance(version_text, str) and version_text.startswith("Apache DataFusion "):
                    platform_info["engine_version"] = version_text.removeprefix("Apache DataFusion ").split(",", 1)[0]
                    platform_info["engine_version_source"] = "sql_query"
            except (ValueError, RuntimeError, AttributeError, IndexError, TypeError):
                pass

        if self.driver_runtime_strategy:
            platform_info["driver_runtime_strategy"] = self.driver_runtime_strategy
        if self.driver_version_requested:
            platform_info["driver_version_requested"] = self.driver_version_requested
        if self.driver_version_resolved:
            platform_info["driver_version_resolved"] = self.driver_version_resolved
        if self.driver_version_actual:
            platform_info["driver_version_actual"] = self.driver_version_actual

        return platform_info

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start("DataFusion connection")

        lock_acquired = self._acquire_working_dir_lock(timeout_seconds=10, **connection_config)
        if not lock_acquired:
            raise RuntimeError("Could not acquire DataFusion working directory lock after 10 seconds")

        try:
            self.handle_existing_database(**connection_config)
        finally:
            self._release_working_dir_lock(**connection_config)

        runtime = None
        runtime_memory_configured = False
        runtime_disk_spilling_configured = False
        if RuntimeEnv is not None:
            try:
                runtime_candidate = RuntimeEnv()
                is_runtime_builder = hasattr(runtime_candidate, "with_fair_spill_pool") and hasattr(
                    runtime_candidate, "with_disk_manager_os"
                )
                if is_runtime_builder:
                    builder = runtime_candidate

                    if self.memory_limit:
                        memory_bytes = int(self._parse_memory_limit(self.memory_limit))
                        builder = builder.with_fair_spill_pool(memory_bytes)
                        runtime_memory_configured = True
                        self.log_very_verbose(
                            f"Configured fair spill pool: {self.memory_limit} ({memory_bytes:,} bytes)"
                        )

                    builder = builder.with_disk_manager_os()
                    runtime_disk_spilling_configured = True
                    if self.temp_dir:
                        self.log_very_verbose(f"Enabled disk spilling (temp dir: {self.temp_dir})")
                    else:
                        self.log_very_verbose("Enabled disk spilling (using system temp dir)")

                    runtime = builder.build() if hasattr(builder, "build") else builder
                else:
                    runtime = runtime_candidate
                    self.log_very_verbose("Using default RuntimeEnv (memory configuration not available in old API)")
            except Exception as e:
                self.log_very_verbose(f"Could not configure RuntimeEnv: {e}, using defaults")
                runtime = None
                runtime_memory_configured = False
                runtime_disk_spilling_configured = False

        config = SessionConfig()

        config = config.with_target_partitions(self.target_partitions)

        config = config.with_parquet_pruning(self.parquet_pushdown)
        config = config.with_repartition_joins(self.repartition_joins)
        config = config.with_repartition_aggregations(True)
        config = config.with_repartition_windows(True)
        config = config.with_information_schema(True)

        config = config.with_batch_size(self.batch_size)
        sql_settings = self.effective_config_values()
        for name, enabled in sql_settings.items():
            config = config.set(name, str(enabled).lower())

        config_applied = [
            f"target_partitions={self.target_partitions}",
            f"batch_size={self.batch_size}",
            *(f"{name}={str(enabled).lower()}" for name, enabled in sql_settings.items()),
            f"parquet_pruning={'enabled' if self.parquet_pushdown else 'disabled'}",
            f"repartition_joins={'enabled' if self.repartition_joins else 'disabled'}",
        ]

        if runtime is not None:
            try:
                ctx = SessionContext(config, runtime)
                self.log_very_verbose("SessionContext created with RuntimeEnv")
            except TypeError:
                ctx = SessionContext(config)
                runtime = None
                runtime_memory_configured = False
                runtime_disk_spilling_configured = False
                self.log_very_verbose("SessionContext created without RuntimeEnv (not supported in this version)")
        else:
            ctx = SessionContext(config)

        if runtime_memory_configured:
            config_applied.append(f"memory_pool={self.memory_limit}")
        if runtime_disk_spilling_configured:
            config_applied.append("disk_spilling=enabled")

        self.log_operation_complete("DataFusion connection", details=f"Applied: {', '.join(config_applied)}")

        return DataFusionConnectionCompat(ctx, config, runtime)

    def _get_working_dir_lock_file(self, **connection_config) -> Path:
        return self.working_dir.parent / f".{self.working_dir.name}.db_manage.lock"

    def _is_pid_running(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return False

    def _read_lock_pid(self, lock_file: Path) -> int | None:
        try:
            content = lock_file.read_text(encoding="utf-8")
            for line in content.splitlines():
                if line.startswith("pid:"):
                    return int(line.split(":", 1)[1].strip())
        except Exception:
            return None
        return None

    def _acquire_working_dir_lock(self, timeout_seconds: int = 300, **connection_config) -> bool:
        lock_file = self._get_working_dir_lock_file(**connection_config)
        lock_key = str(lock_file.resolve())
        lock_file.parent.mkdir(parents=True, exist_ok=True)

        start_time = mono_time()
        lock_detected_logged = False
        wait_warning_emitted = False
        last_attempt = False

        while True:
            try:
                with self._process_working_dir_lock_guard:
                    existing_depth = self._process_working_dir_lock_depth.get(lock_key, 0)
                    if existing_depth > 0:
                        self._process_working_dir_lock_depth[lock_key] = existing_depth + 1
                        return True

                    fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(f"pid:{os.getpid()}\n")
                        f.write(f"time:{time.time()}\n")
                    self._process_working_dir_lock_depth[lock_key] = 1
                    return True
            except FileExistsError:
                if last_attempt:
                    return False
                last_attempt = elapsed_seconds(start_time) >= timeout_seconds
                try:
                    age_seconds = time.time() - lock_file.stat().st_mtime
                    lock_pid = self._read_lock_pid(lock_file)

                    if lock_pid == os.getpid():
                        with self._process_working_dir_lock_guard:
                            existing_depth = self._process_working_dir_lock_depth.get(lock_key, 0)
                        if existing_depth == 0:
                            self.log_verbose(
                                f"Removing stale self-owned DataFusion working-dir lock: {lock_file} "
                                f"(pid={lock_pid}, age={age_seconds:.1f}s)"
                            )
                            lock_file.unlink(missing_ok=True)
                            continue

                    if not lock_detected_logged:
                        self.log_verbose(
                            f"DataFusion working-dir lock detected: {lock_file} "
                            f"(pid={lock_pid}, age={age_seconds:.1f}s)"
                        )
                        lock_detected_logged = True

                    if not wait_warning_emitted:
                        self.logger.warning(
                            f"DataFusion working directory lock is held by another process "
                            f"(pid={lock_pid}). Waiting for release..."
                        )
                        wait_warning_emitted = True

                    owner_dead = lock_pid is not None and not self._is_pid_running(lock_pid)
                    if owner_dead or (lock_pid is None and age_seconds > 10):
                        self.log_verbose(
                            f"Removing stale DataFusion working-dir lock: {lock_file} "
                            f"(pid={lock_pid}, age={age_seconds:.1f}s)"
                        )
                        lock_file.unlink(missing_ok=True)
                        continue
                except Exception:
                    pass
                if last_attempt:
                    return False
                time.sleep(0.2)
            except Exception as e:
                self.log_verbose(f"Failed to acquire DataFusion working-dir lock: {e}")
                return False

    def _release_working_dir_lock(self, **connection_config) -> None:
        lock_file = self._get_working_dir_lock_file(**connection_config)
        lock_key = str(lock_file.resolve())

        should_unlink = False
        with self._process_working_dir_lock_guard:
            depth = self._process_working_dir_lock_depth.get(lock_key, 0)
            if depth > 1:
                self._process_working_dir_lock_depth[lock_key] = depth - 1
                return
            if depth == 1:
                self._process_working_dir_lock_depth.pop(lock_key, None)
                should_unlink = True
            else:
                return

        if should_unlink:
            try:
                lock_file.unlink(missing_ok=True)
            except Exception as e:
                self.log_verbose(f"Failed to release DataFusion working-dir lock: {e}")

    def _parse_memory_limit(self, memory_limit: str) -> str:
        memory_str = memory_limit.upper().strip()

        if memory_str.endswith("B"):
            memory_str = memory_str[:-1]

        if memory_str.endswith("G"):
            return str(int(float(memory_str[:-1]) * 1024 * 1024 * 1024))
        elif memory_str.endswith("M"):
            return str(int(float(memory_str[:-1]) * 1024 * 1024))
        elif memory_str.endswith("K"):
            return str(int(float(memory_str[:-1]) * 1024))
        else:
            return memory_str

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()
        self.log_operation_start("Schema creation", f"benchmark: {benchmark.__class__.__name__}")

        enable_primary_keys, enable_foreign_keys = self._get_constraint_configuration()
        self._log_constraint_configuration(enable_primary_keys, enable_foreign_keys)

        if enable_primary_keys or enable_foreign_keys:
            self.log_verbose(
                "DataFusion does not enforce PRIMARY KEY or FOREIGN KEY constraints - schema will be created without constraints"
            )

        self._table_schemas = self._get_benchmark_schema(benchmark)

        duration = elapsed_seconds(start_time)
        self.log_operation_complete(
            "Schema creation", duration, f"Schema validated for {len(self._table_schemas)} tables"
        )
        return duration

    def _get_benchmark_schema(self, benchmark) -> dict[str, dict]:
        schemas = {}

        try:
            benchmark_schema = benchmark.get_schema()
        except (AttributeError, TypeError):
            self.log_verbose(
                f"Benchmark {benchmark.__class__.__name__} does not provide get_schema() method, "
                "will rely on schema inference during data loading"
            )
            return {}

        if not benchmark_schema:
            self.log_verbose("Benchmark returned empty schema, will rely on schema inference")
            return {}

        for table_name, columns in extract_schema_columns(benchmark_schema).items():
            if columns:
                schemas[table_name] = {"columns": columns}
                self.log_very_verbose(f"Extracted schema for {table_name}: {len(columns)} columns")
            else:
                self.log_verbose(f"Warning: No valid columns found for table {table_name}")

        return schemas

    def _create_empty_schema_tables(self, connection: Any, skip: set[str] | None = None) -> dict[str, int]:
        type_map = {
            "BIGINT": "BIGINT",
            "INTEGER": "INT",
            "INT": "INT",
            "SMALLINT": "SMALLINT",
            "FLOAT": "FLOAT",
            "DOUBLE": "DOUBLE",
            "BOOLEAN": "BOOLEAN",
            "DATE": "DATE",
            "TIMESTAMP": "TIMESTAMP",
        }
        skip_lower = {name.lower() for name in skip} if skip else set()
        for table_name, schema_info in self._table_schemas.items():
            if table_name.lower() in skip_lower:
                continue
            columns = schema_info.get("columns", [])
            if not columns:
                continue
            col_defs = []
            for col in columns:
                col_name = col["name"].lower()
                if '"' in col_name:
                    raise ValueError(f"Column name contains illegal double-quote: {col_name!r}")
                col_type = col.get("type", "VARCHAR").upper()
                base_type = col_type.split("(")[0]
                arrow_type = type_map.get(base_type, "VARCHAR")
                if "(" in col_type and base_type in ("DECIMAL", "NUMERIC"):
                    arrow_type = f"DECIMAL{col_type[len(base_type) :]}"
                col_defs.append(f'"{col_name}" {arrow_type}')
            ddl = f"CREATE TABLE IF NOT EXISTS {table_name.lower()} ({', '.join(col_defs)})"
            try:
                connection.execute(ddl)
                self.log_very_verbose(f"Created empty table: {table_name}")
            except Exception as e:
                self.log_verbose(f"Could not create empty table {table_name}: {e}")
        return {}

    def materialize_schema_only_tables(self, benchmark, connection: Any) -> dict[str, int]:
        return self._create_empty_schema_tables(connection)

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        from benchbox.platforms.base.data_loading import DataSourceResolver

        start_time = mono_time()
        self.log_operation_start("Data loading", f"format: {self.data_format}")

        resolver = DataSourceResolver(
            platform_name=self.platform_name.lower(),
            table_mode=self.table_mode,
            platform_config=self.platform_config,
            requested_format=self.requested_table_format,
        )
        data_source = resolver.resolve(benchmark, data_dir)
        if self.table_mode == "external":
            self._table_schemas = self._get_benchmark_schema(benchmark)
        self._queried_files = {}
        deferred_staging = {name for name in self._table_schemas if self._is_primitive_staging_table(benchmark, name)}

        if not data_source or not data_source.tables:
            self.log_verbose(f"No data files found in {data_dir}; creating empty schema tables")
            table_stats = self._create_empty_schema_tables(connection, skip=deferred_staging)
            return table_stats, 0.0, None

        if self.table_mode == "external":
            data_source.tables = self._select_external_sources(benchmark, data_source.tables)

        table_stats = {}
        per_table_timings = {}
        effective_tuning = self.unified_tuning_configuration if self.tuning_enabled else None

        for table_name, file_paths in data_source.tables.items():
            table_start = mono_time()

            file_paths = normalize_table_paths(file_paths)

            table_name_lower = table_name.lower()

            dir_format = self._detect_directory_format(file_paths)

            table_csv_format = data_source.table_formats.get(table_name)
            if table_csv_format is None:
                table_csv_format = data_source.table_formats.get(table_name_lower)

            if self.table_mode == "external":
                self.record_external_format(dir_format or detect_data_format(file_paths[0]))

            if dir_format == "delta":
                row_count = self._load_table_delta(connection, table_name_lower, file_paths[0])
            elif dir_format == "iceberg":
                row_count = self._load_table_iceberg(connection, table_name_lower, file_paths[0])
            elif detect_data_format(file_paths[0]) == "parquet" or (
                self.data_format == "parquet" and self.table_mode != "external"
            ):
                row_count = self._load_table_parquet(
                    connection,
                    table_name_lower,
                    file_paths,
                    data_dir,
                    csv_format=table_csv_format,
                    data_source=data_source,
                    benchmark=benchmark,
                )
            else:
                row_count = self._load_table_csv(
                    connection,
                    table_name_lower,
                    file_paths,
                    data_dir,
                    csv_format=table_csv_format,
                    data_source=data_source,
                    benchmark=benchmark,
                )

            if effective_tuning:
                self.apply_ctas_sort(table_name_lower, effective_tuning, connection)
                self.run_post_load_tunings(table_name_lower, effective_tuning, connection)

            table_duration = elapsed_seconds(table_start)
            table_stats[table_name_lower] = row_count
            per_table_timings[table_name_lower] = {"total_ms": table_duration * 1000}

            self.log_verbose(f"Loaded table {table_name_lower}: {row_count:,} rows in {table_duration:.2f}s")

        self._create_empty_schema_tables(connection, skip=deferred_staging | table_stats.keys())

        total_duration = elapsed_seconds(start_time)
        total_rows = sum(table_stats.values())

        self.log_operation_complete(
            "Data loading",
            total_duration,
            f"{total_rows:,} rows across {len(table_stats)} tables",
        )

        return table_stats, total_duration, per_table_timings

    def _select_external_sources(self, benchmark: Any, tables: Mapping[str, Any]) -> dict[str, list[Path]]:
        sources = exact_local_sources(tables, platform="datafusion", formats=FILE_FORMATS | TABLE_FOLDER_FORMATS)
        compressed = [
            path.name
            for paths in sources.values()
            for path in paths
            if path.is_file() and detect_compression(path) and detect_data_format(path) != "parquet"
        ]
        if compressed:
            raise ValueError(
                "DataFusion external mode cannot scan compressed text files "
                f"({', '.join(sorted(compressed)[:3])}). Use --table-format parquet or generate uncompressed data."
            )
        return sources

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        return self.load_data(benchmark, connection, data_dir)

    def _build_ctas_sort_sql(self, table_name: str, sort_columns: list[TuningColumn]) -> str | None:
        order_by_clause = ", ".join(column.name for column in sort_columns)
        return f"CREATE OR REPLACE TABLE {table_name} AS SELECT * FROM {table_name} ORDER BY {order_by_clause};"

    def _detect_csv_format(
        self,
        file_paths: list[Path],
        csv_format: str | None = None,
        data_source: DataSource | None = None,
        table_name: str = "",
        benchmark: Any = None,
    ) -> str:
        if csv_format == "tbl":
            return "|"
        if csv_format == "csv":
            return ","
        if file_paths:
            ds = data_source or DataSource(source_type="datafusion_csv", tables={})
            bm = benchmark if benchmark is not None else NO_BENCHMARK
            return resolve_csv_dialect(ds, table_name, file_paths[0], bm).delimiter
        return ","

    def _load_table_csv(
        self,
        connection: Any,
        table_name: str,
        file_paths: list[Path],
        data_dir: Path,
        csv_format: str | None = None,
        data_source: DataSource | None = None,
        benchmark: Any = None,
    ) -> int:
        source = data_source or DataSource(source_type="datafusion_csv", tables={})
        bm = benchmark if benchmark is not None else NO_BENCHMARK
        dialect = resolve_csv_dialect(source, table_name, file_paths[0], bm)
        delimiter = dialect.delimiter
        external = self.table_mode == "external"

        columns = self._table_schemas.get(table_name, {}).get("columns", [])
        names = [col["name"].lower() for col in columns]
        trailing = bool(columns) and (
            not any(detect_compression(path) for path in file_paths)
            and has_trailing_delimiter(file_paths[0], delimiter, names)
        )

        if not external and (trailing or any(detect_compression(path) for path in file_paths)):
            self.log_verbose(
                f"{table_name}: compressed or trailing-delimiter source detected; loading via Parquet conversion"
            )
            return self._load_table_parquet(
                connection,
                table_name,
                file_paths,
                data_dir,
                csv_format=csv_format,
                data_source=data_source,
                benchmark=benchmark,
            )

        if dialect.null_marker:
            raise ValueError(
                f"DataFusion cannot apply the null marker {dialect.null_marker!r} while scanning the text of table "
                f"{table_name}. Use --table-format parquet."
            )

        types = [self._map_to_arrow_type(col["type"]) for col in columns]
        if external and dialect.normalize_booleans and "BOOLEAN" in types:
            raise ValueError(
                f"DataFusion external mode cannot normalize the boolean values in table {table_name}. "
                "Use --table-format parquet."
            )
        declared = list(zip(names, types, strict=True))
        if trailing:
            declared.append((TRAILING_DUMMY_COLUMN, "VARCHAR"))
        if declared:
            clause = ", ".join(f"{self._quote_identifier(name)} {kind}" for name, kind in declared)
            schema_clause = f"({clause})"
        else:
            schema_clause = ""
            self.log_verbose(f"Warning: No schema found for {table_name}, using schema inference")

        options = [f"'delimiter' '{delimiter}'"]
        if trailing and get_data_extension(file_paths[0]) in {".tbl", ".dat"}:
            options.append("'quote' '\x01'")

        self._queried_files[table_name] = file_paths
        header_flags = path_header_flags(source, table_name, file_paths, bm)
        direct = len(file_paths) == 1 and not trailing
        parts = [table_name] if direct else [f"{table_name}__shard_{index}" for index in range(len(file_paths))]
        for part, path, has_header in zip(parts, file_paths, header_flags, strict=True):
            create_sql = f"""
                CREATE EXTERNAL TABLE {part} {schema_clause}
                STORED AS CSV
                LOCATION '{self._file_location(path)}'
                OPTIONS ({", ".join([f"'has_header' '{str(has_header).lower()}'", *options])})
            """
            try:
                connection.sql(create_sql)
                self.log_very_verbose(f"Created external table: {part}")
            except Exception as e:
                self.log_verbose(f"Error creating external table {part}: {e}")
                raise RuntimeError(f"Failed to create external table {part}: {e}") from e

        if not direct:
            selected = ", ".join(self._quote_identifier(name) for name in names) if trailing else "*"
            self._create_view(connection, table_name, [f"SELECT {selected} FROM {part}" for part in parts])

        try:
            result = connection.sql(f"SELECT COUNT(*) FROM {table_name}").collect()
            return int(result[0].column(0)[0])
        except Exception as e:
            self.log_verbose(f"Error counting rows in {table_name}: {e}")
            raise RuntimeError(f"Failed to count rows in {table_name}: {e}") from e

    @staticmethod
    def _file_location(path: Path) -> str:
        return path.absolute().as_uri()

    def _map_to_arrow_type(self, sql_type: str) -> str:
        sql_type_upper = sql_type.upper()

        type_mapping = {
            "INTEGER": "INT",
            "BIGINT": "BIGINT",
            "DECIMAL": "DECIMAL",
            "DOUBLE": "DOUBLE",
            "FLOAT": "FLOAT",
            "VARCHAR": "VARCHAR",
            "CHAR": "VARCHAR",
            "TEXT": "VARCHAR",
            "DATE": "DATE",
            "TIMESTAMP": "TIMESTAMP",
            "BOOLEAN": "BOOLEAN",
        }

        base_type = sql_type_upper.split("(")[0]

        if base_type in type_mapping:
            if "(" in sql_type_upper:
                return f"{type_mapping[base_type]}{sql_type_upper[len(base_type) :]}"
            return type_mapping[base_type]

        return sql_type

    def _load_table_parquet(
        self,
        connection: Any,
        table_name: str,
        file_paths: list[Path],
        data_dir: Path,
        csv_format: str | None = None,
        data_source: DataSource | None = None,
        benchmark: Any = None,
    ) -> int:
        import pyarrow as pa
        import pyarrow.parquet as pq

        input_is_parquet = all(detect_data_format(fp) == "parquet" for fp in file_paths)

        if input_is_parquet:
            return self._register_parquet_files(connection, table_name, file_paths)

        return self._convert_and_register_parquet(
            connection,
            table_name,
            file_paths,
            pa,
            pq,
            csv_format=csv_format,
            data_source=data_source,
            benchmark=benchmark,
        )

    def _register_parquet_files(self, connection: Any, table_name: str, file_paths: list[Path]) -> int:
        import pyarrow.parquet as pq

        metadata = [pq.read_metadata(path) for path in file_paths]
        row_count = sum(file_metadata.num_rows for file_metadata in metadata)
        schemas = [file_metadata.schema.to_arrow_schema() for file_metadata in metadata]
        self._require_matching_columns(table_name, file_paths, schemas)
        names = [schema.names for schema in schemas]
        order = [name.lower() for name in names[0]]
        renamed = any(name != name.lower() for file_names in names for name in file_names)
        directory = self._exact_parquet_directory(file_paths)
        self._queried_files[table_name] = file_paths
        if directory is not None and all(file_names == names[0] for file_names in names):
            sources = [(directory, names[0], ".parquet")]
        else:
            sources = [(path, file_names, "") for path, file_names in zip(file_paths, names, strict=True)]

        self.log_very_verbose(f"Registering existing Parquet for {table_name}: {[str(path) for path, _, _ in sources]}")
        if len(sources) == 1 and not renamed:
            path, _, extension = sources[0]
            connection.register_parquet(table_name, self._parquet_location(path), file_extension=extension)
            return row_count

        selects = []
        for index, (path, file_names, extension) in enumerate(sources):
            part = f"{table_name}__file_{index}"
            connection.register_parquet(part, self._parquet_location(path), file_extension=extension)
            by_name = {name.lower(): name for name in file_names}
            columns = ", ".join(
                f"{self._quote_identifier(by_name[name])} AS {self._quote_identifier(name)}" for name in order
            )
            selects.append(f"SELECT {columns} FROM {part}")
        self._create_view(connection, table_name, selects)
        return row_count

    @staticmethod
    def _require_matching_columns(table_name: str, file_paths: list[Path], schemas: list[Any]) -> None:
        first = {field.name.lower(): field.type for field in schemas[0]}
        for path, schema in zip(file_paths[1:], schemas[1:], strict=True):
            columns = {field.name.lower(): field.type for field in schema}
            if columns != first:
                differing = sorted(
                    name for name in first.keys() | columns.keys() if first.get(name) != columns.get(name)
                )
                raise ValueError(
                    f"The Parquet files of table {table_name} do not have the same columns and types: "
                    f"{file_paths[0]} and {path} differ in {', '.join(differing)}."
                )

    @staticmethod
    def _exact_parquet_directory(file_paths: list[Path]) -> Path | None:
        if len(file_paths) < 2:
            return None
        directory = file_paths[0].parent
        listed = {path.absolute() for path in file_paths}
        if {path.absolute() for path in directory.rglob("*.parquet")} != listed:
            return None
        return directory

    def _parquet_location(self, path: Path) -> str:
        location = self._file_location(path)
        return f"{location}/" if path.is_dir() else location

    @staticmethod
    def _quote_identifier(name: str) -> str:
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def _create_view(self, connection: Any, table_name: str, selects: list[str]) -> None:
        view_sql = f"CREATE OR REPLACE VIEW {table_name} AS {' UNION ALL '.join(selects)}"
        try:
            connection.sql(view_sql)
        except Exception as e:
            self.log_verbose(f"Error creating view {table_name}: {e}")
            raise RuntimeError(f"Failed to create view {table_name}: {e}") from e

    @staticmethod
    def _detect_directory_format(file_paths: list[Path]) -> str | None:
        if len(file_paths) != 1:
            return None
        path = file_paths[0]
        if not path.is_dir():
            return None
        if (path / "_delta_log").is_dir():
            return "delta"
        if (path / "metadata").is_dir():
            return "iceberg"
        return None

    def _load_table_delta(self, connection: Any, table_name: str, table_path: Path) -> int:
        try:
            from deltalake import DeltaTable
        except ImportError as e:
            raise RuntimeError(
                "Delta Lake support requires the 'deltalake' package. "
                "Install it with: uv add deltalake --optional table-formats"
            ) from e

        self.log_very_verbose(f"Loading Delta Lake table for {table_name}: {table_path}")
        return self._register_arrow_table(connection, table_name, DeltaTable(str(table_path)).to_pyarrow_table())

    def _load_table_iceberg(self, connection: Any, table_name: str, table_path: Path) -> int:
        self.log_very_verbose(f"Loading Iceberg table for {table_name}: {table_path}")
        table = open_iceberg_directory(table_path)
        return self._register_arrow_table(connection, table_name, table.scan().to_arrow())

    def _register_arrow_table(self, connection: Any, table_name: str, arrow_table: Any) -> int:
        import pyarrow as pa

        arrow_table = arrow_table.rename_columns([name.lower() for name in arrow_table.schema.names])
        batches = arrow_table.to_batches() or [pa.RecordBatch.from_pylist([], schema=arrow_table.schema)]
        connection.register_record_batches(table_name, [batches])
        self.log_very_verbose(f"Registered table {table_name}: {arrow_table.num_rows:,} rows")
        return arrow_table.num_rows

    @staticmethod
    def _map_schema_type_to_pyarrow(col_type: str, pa: Any) -> Any | None:
        if col_type.startswith(("CHAR", "VARCHAR", "TEXT", "STRING")):
            return pa.string()
        if col_type.startswith("DATE"):
            return pa.date32()
        if col_type.startswith(("DECIMAL", "NUMERIC")):
            match = re.search(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)", col_type)
            if match:
                precision = int(match.group(1))
                scale = int(match.group(2)) if match.group(2) is not None else 0
            else:
                precision = 18
                scale = 2
            if not (1 <= precision <= 76 and 0 <= scale <= precision):
                raise ValueError(f"Invalid DECIMAL precision/scale: ({precision}, {scale}) in {col_type!r}")
            if precision > 38:
                return pa.decimal256(precision, scale)
            return pa.decimal128(precision, scale)
        if col_type.startswith(("FLOAT", "REAL", "DOUBLE")):
            return pa.float64()
        if col_type.startswith("BIGINT") or col_type.startswith("INT8"):
            return pa.int64()
        if col_type.startswith(("INTEGER", "INT4", "INT ")) or col_type in ("INT", "SMALLINT", "TINYINT"):
            return pa.int32()
        if col_type.startswith("BOOLEAN"):
            return pa.bool_()
        if col_type.startswith("TIMESTAMP"):
            return pa.timestamp("us")
        return None

    def _build_pyarrow_columns(self, table_name: str, pa: Any) -> tuple[list[str] | None, dict[str, Any] | None]:
        schema_info = self._table_schemas.get(table_name, {})
        columns = schema_info.get("columns", [])
        if not columns:
            self.log_verbose(f"Warning: No schema found for {table_name}, using auto-generated column names")
            return None, None

        column_names = [col["name"].lower() for col in columns]
        column_types: dict[str, Any] = {}
        for col in columns:
            col_name = col["name"].lower()
            col_type = col.get("type", "VARCHAR").upper()
            pa_type = self._map_schema_type_to_pyarrow(col_type, pa)
            if pa_type is not None:
                column_types[col_name] = pa_type
        self.log_very_verbose(f"Using {len(column_names)} columns from schema for {table_name}: {column_names}")
        return column_names, column_types

    def _write_csv_file_to_parquet(
        self,
        file_path: Path,
        parquet_file: Path,
        writer_ref: list[Any],
        read_opts: Any,
        parse_opts: Any,
        conv_opts: Any,
        pq: Any,
        csv_mod: Any,
        table_name: str,
    ) -> int:
        import pyarrow as pa

        try:
            file_size = file_path.stat().st_size
            compression = detect_compression(file_path)
            with pa.input_stream(str(file_path), compression=compression or "detect") as source:
                if compression or file_size > _CSV_TO_PARQUET_STREAM_THRESHOLD:
                    self.log_verbose(
                        f"Streaming {file_path.name} ({file_size / (1024**3):.1f} GB) to Parquet for {table_name}"
                    )
                    reader = csv_mod.open_csv(
                        source, read_options=read_opts, parse_options=parse_opts, convert_options=conv_opts
                    )
                    if writer_ref[0] is None:
                        writer_ref[0] = pq.ParquetWriter(
                            parquet_file, reader.schema, compression=DEFAULT_OUTPUT_COMPRESSION_TYPE
                        )
                    rows = 0
                    for batch in reader:
                        writer_ref[0].write_batch(batch)
                        rows += batch.num_rows
                    return rows

                table = csv_mod.read_csv(
                    source, read_options=read_opts, parse_options=parse_opts, convert_options=conv_opts
                )
                if writer_ref[0] is None:
                    writer_ref[0] = pq.ParquetWriter(
                        parquet_file, table.schema, compression=DEFAULT_OUTPUT_COMPRESSION_TYPE
                    )
                writer_ref[0].write_table(table)
                return table.num_rows
        except Exception as e:
            self.log_verbose(f"Error processing CSV file {file_path}: {e}")
            raise RuntimeError(f"Failed to process CSV file {file_path}: {e}") from e

    def _register_parquet_or_cleanup(self, connection: Any, table_name: str, parquet_file: Path) -> None:
        try:
            connection.register_parquet(table_name, self._file_location(parquet_file))
        except Exception as e:
            try:
                if parquet_file.exists():
                    parquet_file.unlink()
                    self.log_very_verbose(f"Cleaned up orphaned Parquet file: {parquet_file}")
            except Exception as cleanup_error:
                self.log_very_verbose(f"Could not clean up Parquet file: {cleanup_error}")
            self.log_verbose(f"Error registering Parquet table {table_name}: {e}")
            raise RuntimeError(f"Failed to register Parquet table {table_name}: {e}") from e

    def _convert_and_register_parquet(
        self,
        connection: Any,
        table_name: str,
        file_paths: list[Path],
        pa: Any,
        pq: Any,
        csv_format: str | None = None,
        data_source: DataSource | None = None,
        benchmark: Any = None,
    ) -> int:
        import pyarrow.csv as csv

        parquet_dir = self.working_dir
        parquet_dir.mkdir(exist_ok=True)
        parquet_file = parquet_dir / f"{table_name}.parquet"

        dialect = resolve_csv_dialect(
            data_source or DataSource(source_type="datafusion_csv", tables={}),
            table_name,
            file_paths[0],
            benchmark if benchmark is not None else NO_BENCHMARK,
        )
        delimiter = dialect.delimiter
        column_names, column_types = self._build_pyarrow_columns(table_name, pa)

        self.log_very_verbose(f"Converting {len(file_paths)} CSV file(s) to Parquet for {table_name}")

        read_column_names = column_names
        include_columns: list[str] = []
        _is_tpc_raw = get_data_extension(file_paths[0]) in {".tbl", ".dat"}
        is_trailing = (
            column_names is not None and _is_tpc_raw and has_trailing_delimiter(file_paths[0], delimiter, column_names)
        )
        if is_trailing:
            read_column_names = get_column_names_with_trailing(column_names, True)
            include_columns = column_names
            self.log_very_verbose(
                f"Detected trailing delimiter for {table_name}; reading with a dummy "
                f"'{TRAILING_DUMMY_COLUMN}' column and projecting it away"
            )

        def read_options_for(has_header: bool) -> Any:
            return csv.ReadOptions(
                column_names=read_column_names,
                autogenerate_column_names=(read_column_names is None and not has_header),
                skip_rows=1 if column_names is not None and has_header else 0,
            )

        header_flags = path_header_flags(
            data_source or DataSource(source_type="datafusion_csv", tables={}),
            table_name,
            file_paths,
            benchmark if benchmark is not None else NO_BENCHMARK,
        )
        if is_trailing:
            parse_opts = csv.ParseOptions(delimiter=delimiter, quote_char=False)
        else:
            parse_opts = csv.ParseOptions(delimiter=delimiter, quote_char='"')
        conv_opts = csv.ConvertOptions(
            null_values=[dialect.null_marker if dialect.null_marker is not None else ""],
            strings_can_be_null=True,
            column_types=column_types,
            include_columns=include_columns,
        )

        writer_ref: list[Any] = [None]
        total_rows = 0
        try:
            for file_path, file_has_header in zip(file_paths, header_flags, strict=True):
                prepared = (
                    prepare_local_load_file(file_path, dialect=dialect, strip_trailing_delim=False)
                    if dialect.normalize_booleans or detect_compression(file_path) not in (None, "gzip", "zstd")
                    else nullcontext(file_path)
                )
                with prepared as load_path:
                    total_rows += self._write_csv_file_to_parquet(
                        load_path,
                        parquet_file,
                        writer_ref,
                        read_options_for(file_has_header),
                        parse_opts,
                        conv_opts,
                        pq,
                        csv,
                        table_name,
                    )
        finally:
            if writer_ref[0] is not None:
                writer_ref[0].close()

        self.log_very_verbose(f"Created Parquet file: {parquet_file} ({total_rows:,} rows)")

        self._register_parquet_or_cleanup(connection, table_name, parquet_file)
        self._queried_files[table_name] = [parquet_file]
        return total_rows

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        self.log_verbose(f"DataFusion configured for {benchmark_type} benchmark")

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        try:
            batches = connection.sql(f"EXPLAIN {query}").collect()
            if not batches:
                return None
            parts = []
            for batch in batches:
                for i in range(batch.num_rows):
                    plan_type = batch.column(0)[i].as_py()
                    plan_text = batch.column(1)[i].as_py()
                    if not plan_type or not plan_text:
                        continue
                    lines = plan_text.split("\n")
                    prefix = " " * len(plan_type)
                    parts.append(f"{plan_type} | {lines[0]}")
                    for line in lines[1:]:
                        parts.append(f"{prefix} | {line}")
            return "\n".join(parts) if parts else None
        except Exception as e:
            from benchbox.platforms.base.result_capture import note_explain_error

            note_explain_error(e)
            self.logger.debug(f"Failed to get DataFusion query plan: {e}")
            return None

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.datafusion import DataFusionQueryPlanParser

        return DataFusionQueryPlanParser()

    def _execute_single_query(
        self,
        benchmark: Any,
        connection: Any,
        query_id: str,
        query_sql: str,
        benchmark_type: str | None = None,
        validate_row_count: bool = True,
    ) -> dict[str, Any]:
        return super()._execute_single_query(
            benchmark,
            connection,
            query_id,
            query_sql,
            benchmark_type=benchmark_type or _throughput_benchmark_id(benchmark) or None,
            validate_row_count=validate_row_count,
        )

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
        self.log_verbose(f"Executing query {query_id}")
        self.log_very_verbose(f"Query SQL (first 200 chars): {query[:200]}{'...' if len(query) > 200 else ''}")

        if (benchmark_type or "").lower().replace("-", "") == "tpch":
            from benchbox.platforms.datafusion_tpch_rewrites import rewrite_datafusion_tpch_query

            with outside_query_timer():
                rewritten = rewrite_datafusion_tpch_query(query, query_id)
            if rewritten != query:
                self.log_verbose(f"Query {query_id}: Applied fork rewrite for DataFusion")
            query = rewritten

        if self.dry_run_mode:
            self.capture_sql(query, "query", None)
            self.log_very_verbose(f"Captured query {query_id} for dry-run")

            return {
                "query_id": query_id,
                "status": "DRY_RUN",
                "execution_time_seconds": 0.0,
                "rows_returned": 0,
                "first_row": None,
                "error": None,
                "dry_run": True,
            }

        ledger = RequestLedger()
        start_time = mono_time()

        try:
            start_time = mono_time()
            ledger.add_request()
            df = connection.sql(query)

            fetched = fetch_result(
                self.fetch_mode,
                fetch_rows=DataFusionCursorCompat(df).fetchall,
                fetch_arrow=lambda: _datafusion_batches_to_table(df.collect(), df),
            )

            actual_row_count = fetched.row_count

            execution_time = elapsed_seconds(start_time)
            logger.debug(f"Query {query_id} completed in {execution_time:.3f}s, returned {actual_row_count} rows")

            validation_result = None
            with outside_query_timer():
                if validate_row_count and benchmark_type:
                    validation_result = self._validate_row_count_and_log(
                        benchmark_type, query_id, actual_row_count, scale_factor, stream_id
                    )

            timing_fields = self.timing_fields_for(
                connection,
                ledger,
                rows=fetched.rows,
                elapsed_seconds=execution_time,
                is_throughput=is_throughput_stream_active(),
            )

            result = self._build_query_result_with_validation(
                query_id=query_id,
                execution_time=execution_time,
                actual_row_count=actual_row_count,
                first_row=fetched.first_row,
                validation_result=validation_result,
                materialized_rows=fetched.rows,
                fetch_mode=fetched.fetch_mode,
                timing_fields=timing_fields,
            )

            if not self.capture_plans:
                with outside_query_timer():
                    self.display_query_plan_if_enabled(connection, query, query_id)

            self._merge_plan_capture_into_result(result, connection, query, query_id)

            return result

        except PlanCaptureError:
            raise
        except Exception as e:
            execution_time = elapsed_seconds(start_time)
            logger.error(
                f"Query {query_id} failed after {execution_time:.3f}s: {e}",
                exc_info=True,
            )

            return {
                "query_id": query_id,
                "status": "FAILED",
                "execution_time_seconds": execution_time,
                "rows_returned": 0,
                "error": str(e),
                "error_type": type(e).__name__,
            }

    def unlisted_objects_in_database(self, connection: Any) -> list[str]:
        from benchbox.platforms.base.validation import unrelated_storage_entries

        return unrelated_storage_entries(self, self.working_dir)

    def check_database_exists(self, **connection_config) -> bool:
        working_dir = self.working_dir

        if not working_dir.exists():
            return False

        if any(working_dir.glob("*.parquet")):
            return True

        return False

    def drop_database(self, **connection_config) -> None:
        import shutil

        working_dir = self.working_dir

        if working_dir.exists():
            self.logger.warning(f"Removing DataFusion working directory: {working_dir}")
            shutil.rmtree(working_dir)
            self.logger.warning("DataFusion working directory removed")

    def validate_platform_capabilities(self, benchmark_type: str):
        from benchbox.core.validation import ValidationResult

        errors = []
        warnings = []

        if SessionContext is None:
            errors.append("DataFusion library not available - install with 'pip install datafusion'")
        else:
            try:
                import datafusion as df_module

                version = df_module.__version__
                self.log_very_verbose(f"DataFusion version: {version}")
            except (ImportError, AttributeError):
                warnings.append("Could not determine DataFusion version")

        if benchmark_type.lower() == "tpcds":
            warnings.append("Some TPC-DS queries may fail due to DataFusion SQL feature limitations")

        if self.memory_limit:
            try:
                memory_bytes = int(self._parse_memory_limit(self.memory_limit))
                memory_gb = memory_bytes / (1024**3)

                if memory_gb < 2.0:
                    warnings.append(f"Memory limit ({self.memory_limit}) may be insufficient for larger scale factors")
            except (ValueError, TypeError):
                warnings.append(f"Could not parse memory limit: {self.memory_limit}")

        platform_info = {
            "platform": self.platform_name,
            "benchmark_type": benchmark_type,
            "dry_run_mode": self.dry_run_mode,
            "datafusion_available": SessionContext is not None,
            "working_dir": str(self.working_dir),
            "memory_limit": self.memory_limit,
            "target_partitions": self.target_partitions,
            "data_format": self.data_format,
        }

        if SessionContext:
            try:
                import datafusion as df_module

                platform_info["datafusion_version"] = df_module.__version__
            except (ImportError, AttributeError):
                pass

        return ValidationResult(
            is_valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            details=platform_info,
        )

    def _get_existing_tables(self, connection) -> list[str]:
        tables = []

        result = connection.sql("SHOW TABLES")
        rows = result.collect()

        for batch in rows:
            data = batch.to_pydict()
            if not data or "table_name" not in data:
                continue
            schemas = data.get("table_schema") or [None] * len(data["table_name"])
            tables.extend(
                name.lower()
                for name, schema in zip(data["table_name"], schemas)
                if (schema or "").lower() != "information_schema"
            )

        return tables

    def _validate_data_integrity(
        self, benchmark, connection, table_stats: dict[str, int]
    ) -> tuple[str, dict[str, Any]]:
        validation_details = {}

        try:
            accessible_tables = []
            inaccessible_tables = []

            for table_name in table_stats:
                try:
                    result = connection.sql(f"SELECT 1 FROM {table_name} LIMIT 1")
                    result.collect()
                    accessible_tables.append(table_name)
                except Exception as e:
                    self.log_verbose(f"Table {table_name} inaccessible: {e}")
                    inaccessible_tables.append(table_name)

            if inaccessible_tables:
                validation_details["inaccessible_tables"] = inaccessible_tables
                validation_details["constraints_enabled"] = False
                return "FAILED", validation_details
            else:
                validation_details["accessible_tables"] = accessible_tables
                validation_details["constraints_enabled"] = True
                return "PASSED", validation_details

        except Exception as e:
            validation_details["error"] = str(e)
            return "FAILED", validation_details
