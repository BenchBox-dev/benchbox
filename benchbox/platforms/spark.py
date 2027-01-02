from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from benchbox.core.benchmark_table_ownership import STAGING_MANIFEST_TABLES
from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY
from benchbox.core.spark_local import failed_task_attempts, failed_task_total, local_master
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.heavy_run_events import current_run_id
from benchbox.utils.resource_limits import heavy_memory_budget_gib

from ..utils.dependencies import (
    check_platform_dependencies,
    get_dependency_error_message,
)
from ._spark_helpers import (
    SPARK_AQE_KEYS,
    SparkLikeAdapterMixin,
    analyze_spark_table,
    create_session_with_default_codecs,
    default_spark_driver_memory,
    extract_spark_table_name,
    get_spark_query_plan,
    list_spark_tables,
    normalize_spark_table_name_in_sql,
    run_spark_schema_creation_loop,
    spark_format_strips_constraints,
    spark_schema_statements,
    spark_session_tuning_conf_entries,
    validate_spark_identifier,
)
from .base import DriverIsolationCapability, PlatformAdapter
from .base.config_utils import make_registered_platform_config_builder
from .base.connection_lifecycle import BOOKKEEPING_TABLES, DATABASE_MARKER
from .base.spark_execution_mixin import (
    SparkDataLoadMixin,
    SparkQueryExecutionMixin,
    spark_dataframe_supports_arrow,
)
from .base.spark_logging import suppress_window_exec_warning

try:
    from pyspark.sql import SparkSession
    from pyspark.sql.types import (
        DoubleType,
        IntegerType,
        LongType,
        StringType,
        StructField,
        StructType,
    )
except ImportError:
    SparkSession = None
    StructType = None
    StructField = None
    StringType = None
    IntegerType = None
    LongType = None
    DoubleType = None


_MAX_COMPATIBLE_JAVA_VERSION = 22

_logger = logging.getLogger(__name__)
_SPARK_AUTO_BROADCAST_THRESHOLD = "spark.sql.autoBroadcastJoinThreshold"
_SPARK_AQE_KEYS = SPARK_AQE_KEYS
_JVM_AND_PYTHON_ALLOWANCE_GIB = 3


def bounded_default_driver_memory(master: str) -> str:
    if not master.startswith("local") or current_run_id() is None:
        return default_spark_driver_memory(master)
    budget_gib = heavy_memory_budget_gib()
    if budget_gib is None:
        return default_spark_driver_memory(master)
    scaled_heap_gib = int(default_spark_driver_memory(master, int(budget_gib * 1024**3)).removesuffix("g"))
    return f"{max(1, min(scaled_heap_gib, int(budget_gib - _JVM_AND_PYTHON_ALLOWANCE_GIB)))}g"


def _get_java_version(java_home: str | None = None) -> int | None:
    java_bin = "java"
    if java_home:
        java_bin = os.path.join(java_home, "bin", "java")

    try:
        result = subprocess.run(
            [java_bin, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = result.stderr + result.stdout
        match = re.search(r'"(\d+)[\.\+]', output)
        if match:
            return int(match.group(1))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _find_compatible_java_home() -> str | None:
    import platform as _platform

    if _platform.system() == "Darwin":
        for version in ("17", "21", "11"):
            try:
                result = subprocess.run(
                    ["/usr/libexec/java_home", "-v", version],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0 and result.stdout.strip():
                    candidate = result.stdout.strip()
                    ver = _get_java_version(candidate)
                    if ver and ver <= _MAX_COMPATIBLE_JAVA_VERSION:
                        return candidate
            except (OSError, subprocess.TimeoutExpired):
                continue
    else:
        for base in ("/usr/lib/jvm", "/usr/java"):
            base_path = Path(base)
            if not base_path.exists():
                continue
            for version in ("17", "21", "11"):
                for candidate_dir in sorted(base_path.glob(f"*-{version}*"), reverse=True):
                    if candidate_dir.is_dir():
                        ver = _get_java_version(str(candidate_dir))
                        if ver and ver <= _MAX_COMPATIBLE_JAVA_VERSION:
                            return str(candidate_dir)
    return None


def _ensure_compatible_java(java_home_override: str | None = None) -> str | None:
    if java_home_override:
        ver = _get_java_version(java_home_override)
        if ver and ver > _MAX_COMPATIBLE_JAVA_VERSION:
            raise RuntimeError(
                f"Specified java_home ({java_home_override}) uses Java {ver}, "
                f"but PySpark requires Java <= {_MAX_COMPATIBLE_JAVA_VERSION}. "
                f"Subject.getSubject() was removed in Java 23 (JEP 411)."
            )
        os.environ["JAVA_HOME"] = java_home_override
        _logger.info(f"Using user-specified JAVA_HOME: {java_home_override}")
        return java_home_override

    current_version = _get_java_version()
    if current_version is None or current_version <= _MAX_COMPATIBLE_JAVA_VERSION:
        return os.environ.get("JAVA_HOME")

    _logger.warning(
        f"System Java {current_version} is incompatible with PySpark "
        f"(requires <= {_MAX_COMPATIBLE_JAVA_VERSION}). "
        f"Searching for a compatible JDK..."
    )

    compatible_home = _find_compatible_java_home()
    if compatible_home:
        os.environ["JAVA_HOME"] = compatible_home
        compat_ver = _get_java_version(compatible_home)
        _logger.info(f"Auto-selected Java {compat_ver} at {compatible_home} for Spark compatibility")
        return compatible_home

    raise RuntimeError(
        f"System Java version {current_version} is incompatible with PySpark. "
        f"Hadoop's UserGroupInformation uses Subject.getSubject(), which was "
        f"removed in Java 23 (JEP 411). Install Java 17 or 21 and either:\n"
        f"  1. Set JAVA_HOME to point to it before running BenchBox\n"
        f"  2. Use --platform-option java_home=/path/to/jdk17\n"
        f"  3. Install via: brew install openjdk@17"
    )


class SparkAdapter(SparkLikeAdapterMixin, SparkDataLoadMixin, SparkQueryExecutionMixin, PlatformAdapter):
    connection_target_keys = ("database",)
    marks_server_database = True
    physical_identifier_case = "lower"
    timing_method = TIMING_METHOD_QUERY_ONLY
    _df_caching_supported = False
    configures_delta_from_layout = True

    plan_capture_phase_eligible = True

    driver_isolation_capability = DriverIsolationCapability.NOT_FEASIBLE

    @property
    def default_fetch_mode(self) -> str:
        return FETCH_MODE_ARROW if spark_dataframe_supports_arrow() else FETCH_MODE_ROWS

    def __init__(self, **config):
        super().__init__(**config)

        if not SparkSession:
            available, missing = check_platform_dependencies("spark")
            if not available:
                error_msg = get_dependency_error_message("spark", missing)
                raise ImportError(error_msg)

        self._dialect = "spark"

        self.master = config.get("master") or local_master()
        self.app_name = config.get("app_name") or "BenchBox"
        self.deploy_mode = config.get("deploy_mode")

        self.warehouse_dir = config.get("warehouse_dir")
        self.database = config.get("database") or "default"

        self.driver_memory = config.get("driver_memory") or bounded_default_driver_memory(self.master)
        self.executor_memory = config.get("executor_memory") or "4g"
        self.executor_cores = config.get("executor_cores") if config.get("executor_cores") is not None else 2
        self.num_executors = config.get("num_executors")

        self.shuffle_partitions = config.get("shuffle_partitions")
        self.broadcast_threshold = config.get("broadcast_threshold")
        self.adaptive_enabled = config.get("adaptive_enabled")

        self.table_format = config.get("table_format") or "parquet"

        self.enable_hive = config.get("enable_hive") if config.get("enable_hive") is not None else False

        self.spark_config = config.get("spark_config") or {}

        self.java_home = config.get("java_home")

        self.staging_root = config.get("staging_root")

        self.disable_cache = config.get("disable_cache") if config.get("disable_cache") is not None else True

        self._spark_session = None

    @property
    def platform_name(self) -> str:
        return "Spark"

    @staticmethod
    def add_cli_arguments(parser) -> None:

        spark_group = parser.add_argument_group("Spark Arguments")
        spark_group.add_argument(
            "--master",
            type=str,
            help=f"Spark master URL (local[*], spark://host:port, k8s://host:port, yarn). Default: {local_master()}",
        )
        spark_group.add_argument("--app-name", type=str, default="BenchBox", help="Spark application name")
        spark_group.add_argument(
            "--deploy-mode", type=str, choices=["client", "cluster"], help="Spark deploy mode (client or cluster)"
        )
        spark_group.add_argument(
            "--driver-memory",
            type=str,
            default=None,
            help="Spark driver memory (e.g., 4g, 8g); defaults to 60%% of system memory (4g minimum, 31g maximum) "
            "for local masters and 4g otherwise",
        )
        spark_group.add_argument(
            "--executor-memory", type=str, default="4g", help="Spark executor memory (e.g., 4g, 8g)"
        )
        spark_group.add_argument("--executor-cores", type=int, default=2, help="Number of cores per executor")
        spark_group.add_argument("--num-executors", type=int, help="Number of executors (for YARN/K8s)")
        spark_group.add_argument(
            "--shuffle-partitions",
            type=int,
            default=None,
            help="Number of shuffle partitions (spark.sql.shuffle.partitions)",
        )
        spark_group.add_argument(
            "--table-format",
            type=str,
            choices=["parquet", "orc", "delta", "iceberg"],
            default="parquet",
            help="Table format for creating benchmark tables",
        )
        spark_group.add_argument(
            "--enable-hive", action="store_true", default=False, help="Enable Hive metastore support"
        )
        spark_group.add_argument(
            "--adaptive-enabled",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable Adaptive Query Execution (AQE)",
        )

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from benchbox.platforms.base.config_utils import build_adapter_config

        adapter_config = build_adapter_config(
            config,
            platform="spark",
            fields=[
                "master",
                "app_name",
                "deploy_mode",
                "driver_memory",
                "executor_memory",
                "executor_cores",
                "num_executors",
                "warehouse_dir",
                "shuffle_partitions",
                "broadcast_threshold",
                "adaptive_enabled",
                "table_format",
                "enable_hive",
                "java_home",
                "spark_config",
                "staging_root",
                "disable_cache",
            ],
        )

        if (
            str(config.get("benchmark", "")).lower() == "joinorder"
            and config.get("tuning_enabled")
            and adapter_config.get("broadcast_threshold") is None
            and _SPARK_AUTO_BROADCAST_THRESHOLD not in (adapter_config.get("spark_config") or {})
        ):
            adapter_config["broadcast_threshold"] = -1

        if not adapter_config.get("warehouse_dir"):
            from benchbox.utils.path_utils import get_benchmark_runs_databases_path

            if config.get("output_dir"):
                warehouse_path = get_benchmark_runs_databases_path(
                    config["benchmark"],
                    config["scale_factor"],
                    base_dir=Path(config["output_dir"]) / "databases",
                )
            else:
                warehouse_path = get_benchmark_runs_databases_path(config["benchmark"], config["scale_factor"])
            warehouse_path.mkdir(parents=True, exist_ok=True)
            adapter_config["warehouse_dir"] = str(warehouse_path)

        return cls(**adapter_config)

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "spark",
            "platform_name": "Apache Spark",
            "connection_mode": "local" if self.master.startswith("local") else "cluster",
            "master": self.master,
            "configuration": {
                "database": self.database,
                "table_format": self.table_format,
                "driver_memory": self.driver_memory,
                "executor_memory": self.executor_memory,
                "executor_cores": self.executor_cores,
                "shuffle_partitions": self.shuffle_partitions,
                "adaptive_enabled": self.adaptive_enabled,
                "hive_enabled": self.enable_hive,
            },
        }
        tuned_session = getattr(self, "_tuned_session_applied", None) or {}
        shuffle_live = tuned_session.get("spark.sql.shuffle.partitions")
        if shuffle_live is not None:
            try:
                platform_info["configuration"]["shuffle_partitions"] = int(shuffle_live)
            except (TypeError, ValueError):
                platform_info["configuration"]["shuffle_partitions"] = shuffle_live
        adaptive_live = tuned_session.get("spark.sql.adaptive.enabled")
        if adaptive_live is not None:
            platform_info["configuration"]["adaptive_enabled"] = str(adaptive_live).lower() == "true"

        if SparkSession:
            try:
                import pyspark

                platform_info["client_library_version"] = pyspark.__version__
            except (ImportError, AttributeError):
                platform_info["client_library_version"] = None
        else:
            platform_info["client_library_version"] = None

        if connection:
            try:
                spark = connection
                platform_info["platform_version"] = spark.version

                conf = spark.sparkContext.getConf()
                platform_info["configuration"]["spark_master"] = conf.get("spark.master")
                platform_info["configuration"]["spark_app_id"] = spark.sparkContext.applicationId

                try:
                    sc = spark.sparkContext
                    executor_ids = sc._jsc.sc().getExecutorIds()
                    if executor_ids:
                        platform_info["configuration"]["num_executors"] = executor_ids.size()
                except Exception:
                    pass

            except Exception as e:
                self.logger.debug(f"Error collecting Spark platform info: {e}")
                if platform_info.get("platform_version") is None:
                    platform_info["platform_version"] = None
        else:
            platform_info["platform_version"] = None

        return platform_info

    def get_target_dialect(self) -> str:
        return "spark"

    def _get_spark_conf(self) -> dict[str, Any]:
        conf = {
            "spark.app.name": self.app_name,
            "spark.driver.memory": self.driver_memory,
            "spark.executor.memory": self.executor_memory,
            "spark.executor.cores": str(self.executor_cores),
            "spark.sql.legacy.createHiveTableByDefault": "false",
        }

        conf.update(
            spark_session_tuning_conf_entries(
                self.shuffle_partitions, self.adaptive_enabled, tuning_enabled=self.tuning_enabled
            )
        )

        if self.broadcast_threshold is not None:
            conf[_SPARK_AUTO_BROADCAST_THRESHOLD] = str(self.broadcast_threshold)

        if self.num_executors is not None:
            conf["spark.executor.instances"] = str(self.num_executors)

        if self.warehouse_dir:
            conf["spark.sql.warehouse.dir"] = self.warehouse_dir

        if self.disable_cache:
            conf["spark.sql.inMemoryColumnarStorage.enabled"] = "false"

        reads_delta_data = self.requested_table_format == "delta" and self.table_format != "iceberg"
        if self.table_format == "delta" or reads_delta_data:
            conf["spark.sql.extensions"] = "io.delta.sql.DeltaSparkSessionExtension"
            conf["spark.sql.catalog.spark_catalog"] = "org.apache.spark.sql.delta.catalog.DeltaCatalog"

        if self.table_format == "iceberg":
            conf["spark.sql.extensions"] = "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions"
            conf["spark.sql.catalog.spark_catalog"] = "org.apache.iceberg.spark.SparkSessionCatalog"
            conf["spark.sql.catalog.spark_catalog.type"] = "hive"

        conf.update(self.spark_config)

        return conf

    def check_server_database_exists(self, **connection_config) -> bool:
        try:
            if self._spark_session is None:
                return False

            database = connection_config.get("database", self.database)
            databases = [db.name for db in self._spark_session.catalog.listDatabases()]
            return database.lower() in [db.lower() for db in databases]

        except Exception as e:
            self.logger.debug(f"Error checking database existence: {e}")
            return self._existence_check_failed(e)

    def drop_database(self, **connection_config) -> None:
        database = connection_config.get("database", self.database)

        if not validate_spark_identifier(database):
            raise ValueError(f"Invalid database identifier: {database}")

        if not self.check_server_database_exists(database=database):
            self.log_verbose(f"Database {database} does not exist - nothing to drop")
            return

        try:
            self._spark_session.sql(f"DROP DATABASE IF EXISTS {database} CASCADE")
            self.logger.info(f"Dropped database {database}")

        except Exception as e:
            raise RuntimeError(f"Failed to drop Spark database {database}: {e}") from e

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start("Spark session")

        java_home = _ensure_compatible_java(self.java_home)
        if java_home:
            self.log_verbose(f"Using JAVA_HOME: {java_home}")

        builder = SparkSession.builder.master(self.master)

        spark_conf = self._get_spark_conf()
        for key, value in spark_conf.items():
            builder = builder.config(key, value)

        if self.enable_hive:
            builder = builder.enableHiveSupport()

        self.log_very_verbose(f"Spark config: master={self.master}, database={self.database}")

        try:
            borrowed = self._session_to_borrow()
            spark = (
                borrowed
                if borrowed is not None
                else create_session_with_default_codecs(builder, SparkSession, spark_conf)
            )
            self._spark_session = spark
            self.capture_effective_session_config(spark, "session_created")

            self._configure_runtime_logging(spark)

            self.handle_existing_database(**connection_config)

            target_database = connection_config.get("database", self.database)

            if not self.database_was_reused:
                database_exists = self.check_server_database_exists(database=target_database)

                if not database_exists:
                    self.log_verbose(f"Creating database: {target_database}")
                    spark.sql(f"CREATE DATABASE IF NOT EXISTS {target_database}")
                    self.logger.info(f"Created database {target_database}")

            spark.sql(f"USE {target_database}")

            self.logger.info(f"Connected to Spark with master {self.master}")

            self.log_operation_complete("Spark session", details=f"Connected to {self.master}")

            if borrowed is not None:
                self._borrowed_session_count += 1

            return spark

        except Exception as e:
            self.logger.error(f"Failed to create Spark session: {e}")
            raise

    def _configure_runtime_logging(self, spark: Any) -> None:
        spark_log_level = "WARN" if self.verbose else "ERROR"
        spark.sparkContext.setLogLevel(spark_log_level)
        suppress_window_exec_warning(spark)

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()

        spark = connection

        try:
            self.claim_database_for_schema(benchmark, spark)
            schema_sql = self._create_schema_with_tuning(benchmark, source_dialect="spark")
            fmt = self.table_format
            statements = spark_schema_statements(
                schema_sql, table_format=fmt, strip_constraints=spark_format_strips_constraints(fmt)
            )
            if not self.may_replace_schema_tables(spark):
                statements = self.schema_statements(statements)
            created = (extract_spark_table_name(normalize_spark_table_name_in_sql(sql)) for sql in statements)
            self._clear_own_orphaned_tables(spark, filter(None, created), benchmark)
            run_spark_schema_creation_loop(
                spark,
                statements,
                logger=self.logger,
                require_ownership_to_drop=self.require_ownership_to_drop,
                on_created=lambda statement: self._record_primitive_ddl(benchmark, spark, statement),
            )
            self.logger.info("Schema created")

        except Exception as e:
            self.logger.error(f"Schema creation failed: {e}")
            raise

        return elapsed_seconds(start_time)

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        self.record_harness_spark_conf(
            connection,
            (
                "spark.app.name",
                "spark.driver.memory",
                "spark.executor.memory",
                "spark.executor.cores",
                "spark.executor.instances",
                "spark.sql.inMemoryColumnarStorage.enabled",
                "spark.sql.warehouse.dir",
                "spark.sql.extensions",
                "spark.sql.catalog.spark_catalog",
                "spark.sql.catalog.spark_catalog.type",
            ),
        )
        if self.tuning_enabled:
            self.apply_olap_runtime_conf(connection, benchmark_type, "Spark")
            from benchbox.platforms._spark_helpers import apply_tuned_spark_session_config

            apply_tuned_spark_session_config(self, connection)

    def _warehouse_table_dir(self, spark: Any, table_name: str) -> Path | None:
        try:
            warehouse_dir = spark.conf.get("spark.sql.warehouse.dir", "spark-warehouse")
            warehouse_path = Path(warehouse_dir.removeprefix("file:")).resolve()
            *qualifier, leaf_name = (part.strip("`") for part in table_name.split("."))
            if len(qualifier) == 2 and qualifier[0].lower() == "spark_catalog":
                del qualifier[0]
            if len(qualifier) > 1:
                return None
            database = qualifier[0] if qualifier else spark.catalog.currentDatabase()
            if not (validate_spark_identifier(database) and validate_spark_identifier(leaf_name)):
                return None
            if spark.conf.get("spark.sql.caseSensitive", "false") != "true":
                leaf_name, database = leaf_name.lower(), database.lower()
            database_path = warehouse_path if database == "default" else warehouse_path / f"{database}.db"
            table_dir = database_path / leaf_name
            return table_dir if table_dir.is_symlink() or table_dir.exists() else None
        except Exception as e:
            self.log_verbose(f"Could not locate the warehouse folder of {table_name}: {e}")
        return None

    def _remove_orphaned_table_location(self, spark: Any, table_name: str) -> None:
        if table_dir := self._warehouse_table_dir(spark, table_name):
            try:
                shutil.rmtree(table_dir)
                self.log_verbose(f"Removed orphaned table location: {table_dir}")
            except OSError as e:
                self.log_verbose(f"Could not remove orphaned location for {table_name}: {e}")

    def _is_orphaned_location(self, spark: Any, table_name: str) -> bool:
        table_dir = self._warehouse_table_dir(spark, table_name)
        if table_dir is None or (not table_dir.is_symlink() and table_dir.is_dir() and not any(table_dir.iterdir())):
            return False
        return spark.catalog.tableExists(table_name) is False

    @staticmethod
    def _stored_files(folder: Path) -> Iterable[Path]:
        for entry in folder.iterdir():
            if entry.is_symlink():
                raise RuntimeError(f"Refusing to remove a link in the stored table: {entry}")
            if entry.is_dir():
                if entry.name != "_temporary":
                    yield from SparkAdapter._stored_files(entry)
            elif not entry.is_file():
                raise ValueError(f"unsupported file {entry}")
            elif entry.name not in {"_SUCCESS", ".DS_Store"} and not (
                entry.name.startswith(".") and entry.suffix == ".crc"
            ):
                yield entry

    @staticmethod
    def _stored_rows(spark: Any, folder: Path) -> int:
        import pyarrow.parquet as pq

        snapshot = None
        if os.path.lexists(folder / "_delta_log"):
            snapshot = "delta"
        elif os.path.lexists(folder / "metadata"):
            snapshot = "iceberg"

        total = 0
        for entry in SparkAdapter._stored_files(folder):
            if snapshot:
                continue
            if entry.suffix == ".parquet":
                total += pq.read_metadata(entry).num_rows
            elif entry.suffix == ".orc":
                import pyarrow.orc as orc

                total += orc.ORCFile(entry).nrows
            else:
                raise ValueError(f"unsupported file {entry}")
        if not snapshot:
            return total

        if snapshot == "iceberg" and not (folder / "metadata" / "version-hint.text").is_file():
            raise ValueError("cannot identify the committed Iceberg snapshot without the original catalog")

        from py4j.protocol import Py4JError
        from pyspark.errors import PySparkException

        try:
            reader = spark.read.format(snapshot).options(ignoreMissingFiles=False, ignoreCorruptFiles=False)
            return reader.load(folder.as_uri()).count()
        except (Py4JError, PySparkException) as exc:
            raise ValueError(f"unreadable {snapshot} snapshot: {exc}") from exc

    def _check_orphaned_tables(self, spark: Any, names: list[str], benchmark: Any) -> None:
        from benchbox.platforms.base.validation import benchmark_scale, excess_rows, row_count_strategy

        scale = benchmark_scale(benchmark, self)
        strategy = row_count_strategy(benchmark, scale) if scale is not None else None
        extra = []
        for name in names:
            table = name.rsplit(".", 1)[-1].strip("`").lower()
            folder = self._warehouse_table_dir(spark, name)
            if folder is None or table in BOOKKEEPING_TABLES:
                continue
            try:
                count = self._stored_rows(spark, folder)
            except (OSError, ValueError) as exc:
                raise RuntimeError(
                    f"Cannot check stored Spark table {table} in {folder}: {exc}. Nothing was removed. "
                    "Use a different warehouse or --force datagen to rebuild."
                ) from exc
            bounds = strategy.get_expected_range(table) if strategy else None
            if bounds and count > bounds[1]:
                extra.append(excess_rows(table, count, bounds[1]))
        self._refuse_excess_rows(tuple(extra), "the Spark warehouse")

    def _clear_own_orphaned_tables(self, spark: Any, table_names: Iterable[str], benchmark: Any = None) -> None:
        if (
            self.is_dry_run
            or getattr(self, "skip_database_management", False)
            or getattr(self, "table_mode", "native") == "external"
        ):
            return
        names = (name.replace("`", "") for name in table_names)
        orphaned = {name for name in names if self._is_orphaned_location(spark, name)}
        if not orphaned:
            return
        self._refuse_linked_folders(spark, orphaned)
        ordered = sorted(orphaned)
        if not self.force_recreate:
            if unmarked := {name for name in orphaned if not self._has_database_marker(spark, name)}:
                self._refuse_to_replace(unmarked)
            self._check_orphaned_tables(spark, ordered, benchmark or self._current_benchmark())
        self._warn_before_rebuild(
            "the Spark warehouse", f"stored tables are missing from the catalog: {', '.join(ordered)}"
        )
        for name in ordered:
            self._remove_orphaned_table_location(spark, name)
            if table_dir := self._warehouse_table_dir(spark, name):
                raise RuntimeError(
                    f"Could not remove the files an earlier run left in {table_dir}. "
                    "Remove that folder yourself or use another output folder; loading now could keep its old rows."
                )

    def _has_database_marker(self, spark: Any, table_name: str) -> bool:
        qualifier, dot, _ = table_name.rpartition(".")
        marker_dir = self._warehouse_table_dir(spark, f"{qualifier}{dot}{DATABASE_MARKER}")
        return marker_dir is not None and marker_dir.resolve() == marker_dir and marker_dir.is_dir()

    def _refuse_linked_folders(self, spark: Any, table_names: Iterable[str]) -> None:
        folders = (self._warehouse_table_dir(spark, name) for name in sorted(table_names))
        if linked := [str(folder) for folder in folders if folder and folder.resolve() != folder]:
            raise RuntimeError(
                f"refusing to load over {', '.join(linked)}: each is a link or is reached through one. BenchBox will "
                "not delete through a link or load into the folder it points to. Nothing was removed. Remove the "
                "link yourself, or use another database name or output folder."
            )

    @staticmethod
    def _staging_locations(benchmark: Any) -> frozenset[str]:
        from benchbox.core.transactional.benchmark_base import TransactionalBenchmarkBase

        target = getattr(benchmark, "_impl", benchmark)
        if not isinstance(target, TransactionalBenchmarkBase):
            return frozenset()
        return STAGING_MANIFEST_TABLES.union(target._STAGING_TABLE_NAMES)

    def _drop_leftover_records(self, connection: Any) -> None:
        from benchbox.core.validation.expected_tables import created_table_names

        benchmark = self._current_benchmark()
        tables = created_table_names(benchmark)
        tables.update(self._staging_locations(benchmark), BOOKKEEPING_TABLES - {DATABASE_MARKER})
        self._clear_own_orphaned_tables(connection, tables, benchmark)
        super()._drop_leftover_records(connection)

    def _staging_ownership_claim(self, benchmark: Any, connection: Any) -> None:
        if staging := self._staging_locations(benchmark):
            from benchbox.core.validation.expected_tables import created_table_names

            tables = staging.union(created_table_names(benchmark))
            self._clear_own_orphaned_tables(self._raw_schema_connection(connection), tables, benchmark)
        super()._staging_ownership_claim(benchmark, connection)

    def _publish_server_marker(self, connection: Any, should_commit: bool) -> None:
        if self._is_orphaned_location(connection, DATABASE_MARKER):
            self._refuse_linked_folders(connection, [DATABASE_MARKER])
            self._remove_orphaned_table_location(connection, DATABASE_MARKER)
        super()._publish_server_marker(connection, should_commit)

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        return get_spark_query_plan(connection, query, logger=self.logger)

    def begin_task_attempt_count(self, connection: Any) -> None:
        if self.master.startswith("local"):
            self._failed_task_baseline = failed_task_total(connection)

    def failed_task_attempts(self, connection: Any) -> int | str | None:
        if not self.master.startswith("local"):
            return None
        return failed_task_attempts(connection, getattr(self, "_failed_task_baseline", None))

    def close_connection(self, connection: Any) -> None:
        try:
            if self._return_borrowed_session():
                return
            if connection and hasattr(connection, "stop"):
                connection.stop()
                self._spark_session = None
        except Exception as e:
            self.logger.warning(f"Error closing Spark session: {e}")

    def test_connection(self) -> bool:
        try:
            _ensure_compatible_java(self.java_home)

            builder = SparkSession.builder.master(self.master)
            spark_conf = self._get_spark_conf()
            for key, value in spark_conf.items():
                builder = builder.config(key, value)

            existing = (self._spark_session, SparkSession.getActiveSession())
            spark = builder.getOrCreate()
            borrowed = any(session is spark for session in existing)
            self._configure_runtime_logging(spark)

            try:
                spark.sql("SELECT 1").collect()
                return True
            finally:
                if not borrowed:
                    spark.stop()
        except Exception as e:
            self.logger.debug(f"Connection test failed: {e}")
            return False

    _supported_tuning_type_names = ("PARTITIONING", "SORTING")

    def generate_tuning_clause(self, table_tuning) -> str:
        if not table_tuning or not table_tuning.has_any_tuning():
            return ""

        clauses = []

        try:
            from benchbox.core.tuning.interface import TuningType

            partition_columns = table_tuning.get_columns_by_type(TuningType.PARTITIONING)
            if partition_columns:
                sorted_cols = sorted(partition_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                clauses.append(f"PARTITIONED BY ({', '.join(column_names)})")

            sort_columns = table_tuning.get_columns_by_type(TuningType.SORTING)
            if sort_columns and self.table_format == "delta":
                sorted_cols = sorted(sort_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                clauses.append(f"CLUSTER BY ({', '.join(column_names)})")

        except ImportError:
            pass

        return " ".join(clauses)

    def apply_table_tunings(self, table_tuning, connection: Any) -> None:
        if not table_tuning or not table_tuning.has_any_tuning():
            return

        table_name = self.resolve_physical_table(table_tuning.table_name, connection)
        self.logger.info(f"Applying Spark tunings for table: {table_name}")

        spark = connection

        try:
            from benchbox.core.tuning.interface import TuningType

            if self.table_format == "delta":
                sort_columns = table_tuning.get_columns_by_type(TuningType.SORTING)
                if sort_columns:
                    sorted_cols = sorted(sort_columns, key=lambda col: col.order)
                    column_names = [col.name for col in sorted_cols]
                    zorder_cols = ", ".join(column_names)
                    try:
                        spark.sql(f"OPTIMIZE {table_name} ZORDER BY ({zorder_cols})")
                        self.logger.info(f"Applied Z-ORDER optimization for {table_name}: {zorder_cols}")
                    except Exception as e:
                        self.logger.warning(f"Failed to apply Z-ORDER for {table_name}: {e}")

            partition_columns = table_tuning.get_columns_by_type(TuningType.PARTITIONING)
            if partition_columns:
                sorted_cols = sorted(partition_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                self.logger.info(f"Partitioning for {table_name}: {', '.join(column_names)}")

        except ImportError:
            self.logger.warning("Tuning interface not available - skipping tuning application")

    def _get_existing_tables(self, connection: Any) -> list[str]:
        return list_spark_tables(connection)

    def analyze_table(self, connection: Any, table_name: str) -> None:
        analyze_spark_table(connection, table_name, logger=self.logger)


_build_spark_config = make_registered_platform_config_builder(
    "spark",
    __name__,
    "Apache Spark",
    "pyspark",
    [
        "master",
        "app_name",
        "deploy_mode",
        "driver_memory",
        "executor_memory",
        "executor_cores",
        "num_executors",
        "shuffle_partitions",
        "broadcast_threshold",
        "adaptive_enabled",
        "table_format",
        "enable_hive",
        "spark_config",
        "java_home",
        "staging_root",
    ],
)
