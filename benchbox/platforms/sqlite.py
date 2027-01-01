# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.results.platform_timing import is_throughput_stream_active
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY, RequestLedger, outside_query_timer
from benchbox.core.tuning.metadata import read_rows
from benchbox.utils.clock import elapsed_seconds, mono_time

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import (
        ForeignKeyConfiguration,
        PlatformOptimizationConfiguration,
        PrimaryKeyConfiguration,
        TableTuning,
        TuningColumn,
        UnifiedTuningConfiguration,
    )

from .base import DriverIsolationCapability, PlatformAdapter
from .base.connection_wrappers import _make_stream_cursor
from .base.ddl_helpers import translate_schema_with_tpcds_fk_strip

try:
    import sqlite3
except ImportError:
    sqlite3 = None

_SQLITE_VERSION_ERRORS: tuple[type[Exception], ...]
if sqlite3 is not None:
    _SQLITE_VERSION_ERRORS = (sqlite3.Error, AttributeError, IndexError, TypeError)
else:
    _SQLITE_VERSION_ERRORS = (AttributeError, IndexError, TypeError)

_ScriptConnectionBase: type = sqlite3.Connection if sqlite3 is not None else object


def _split_sqlite_script(sql: str) -> list[str]:
    statements: list[str] = []
    start = 0
    for index, char in enumerate(sql):
        if char == ";" and sqlite3.complete_statement(sql[start : index + 1]):
            statements.append(sql[start : index + 1].strip())
            start = index + 1
    tail = sql[start:].strip()
    if tail:
        statements.append(tail)
    return [statement for statement in statements if statement.strip("; \t\r\n")]


_BENCHBOX_APPLICATION_ID = int.from_bytes(b"BBox", "big")


class _SQLiteScriptConnection(_ScriptConnectionBase):
    def execute(self, sql, parameters=()):
        if parameters or ";" not in sql:
            return super().execute(sql, parameters)
        statements = _split_sqlite_script(sql)
        if len(statements) <= 1:
            return super().execute(statements[0] if statements else sql)
        for statement in statements[:-1]:
            super().execute(statement)
        return super().execute(statements[-1])


_TPCH_TABLES: frozenset[str] = frozenset(
    {"customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"}
)

_TPCH_HELPER_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_lineitem_order_supp_dates "
    "ON lineitem (l_orderkey, l_suppkey, l_receiptdate, l_commitdate)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_orders_status_order ON orders (o_orderstatus, o_orderkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_supplier_nation_supp ON supplier (s_nationkey, s_suppkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_nation_name_key ON nation (n_name, n_nationkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_customer_nation_cust ON customer (c_nationkey, c_custkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_orders_date_order_customer ON orders (o_orderdate, o_orderkey, o_custkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_orders_customer_date ON orders (o_custkey, o_orderdate, o_orderkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_lineitem_part_supp_dates_qty "
    "ON lineitem (l_partkey, l_suppkey, l_shipdate, l_quantity)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_partsupp_part_supp_cost "
    "ON partsupp (ps_partkey, ps_suppkey, ps_supplycost)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_lineitem_supp_ship_revenue "
    "ON lineitem (l_suppkey, l_shipdate, l_extendedprice, l_discount)",
)

_TPCHAVOC_HELPER_INDEXES: tuple[str, ...] = (
    *_TPCH_HELPER_INDEXES,
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_orders_key_cust_date ON orders (o_orderkey, o_custkey, o_orderdate)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_customer_key_nation ON customer (c_custkey, c_nationkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_supplier_key_nation ON supplier (s_suppkey, s_nationkey)",
    "CREATE INDEX IF NOT EXISTS idx_bb_tpch_part_key_name ON part (p_partkey, p_name)",
)

_JOINORDER_TABLES: frozenset[str] = frozenset(
    {
        "aka_name",
        "aka_title",
        "cast_info",
        "char_name",
        "comp_cast_type",
        "company_name",
        "company_type",
        "complete_cast",
        "info_type",
        "keyword",
        "kind_type",
        "link_type",
        "movie_companies",
        "movie_info",
        "movie_info_idx",
        "movie_keyword",
        "movie_link",
        "name",
        "person_info",
        "role_type",
        "title",
    }
)

_JOINORDER_HELPER_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_bb_job_company_name_country_id ON company_name (country_code, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_company_type_kind_id ON company_type (kind, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_info_type_info_id ON info_type (info, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_keyword_keyword_id ON keyword (keyword, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_kind_type_kind_id ON kind_type (kind, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_link_type_link_id ON link_type (link, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_role_type_role_id ON role_type (role, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_comp_cast_type_kind_id ON comp_cast_type (kind, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_title_year_kind_id ON title (production_year, kind_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_title_kind_year_id ON title (kind_id, production_year, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_name_name_id ON name (name, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_name_pcode_gender_id ON name (name_pcode_cf, gender, id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_aka_name_person_id ON aka_name (person_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_aka_title_movie_kind ON aka_title (movie_id, kind_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_cast_info_person_movie ON cast_info (person_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_cast_info_movie_person ON cast_info (movie_id, person_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_cast_info_role_movie ON cast_info (role_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_cast_info_person_role_movie ON cast_info (person_role_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_complete_cast_movie_subject_status "
    "ON complete_cast (movie_id, subject_id, status_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_companies_type_movie_company "
    "ON movie_companies (company_type_id, movie_id, company_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_companies_company_movie_type "
    "ON movie_companies (company_id, movie_id, company_type_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_companies_movie_type_company "
    "ON movie_companies (movie_id, company_type_id, company_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_info_type_movie ON movie_info (info_type_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_info_movie_type ON movie_info (movie_id, info_type_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_info_idx_type_movie ON movie_info_idx (info_type_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_info_idx_movie_type ON movie_info_idx (movie_id, info_type_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_keyword_keyword_movie ON movie_keyword (keyword_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_keyword_movie_keyword ON movie_keyword (movie_id, keyword_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_link_link_movie_linked "
    "ON movie_link (link_type_id, movie_id, linked_movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_movie_link_linked_link_movie "
    "ON movie_link (linked_movie_id, link_type_id, movie_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_person_info_person_type ON person_info (person_id, info_type_id)",
    "CREATE INDEX IF NOT EXISTS idx_bb_job_person_info_type_person ON person_info (info_type_id, person_id)",
)


class _SQLiteStdDev:
    def __init__(self) -> None:
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def step(self, value: Any) -> None:
        if value is None:
            return
        value = float(value)
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        self.m2 += delta * (value - self.mean)

    def finalize(self) -> float | None:
        if self.count < 2:
            return None
        return math.sqrt(self.m2 / (self.count - 1))


class _SQLitePercentileCont:
    def __init__(self) -> None:
        self.percentile: float | None = None
        self.values: list[float] = []

    def step(self, percentile: Any, value: Any) -> None:
        if percentile is None or value is None:
            return
        current_percentile = float(percentile)
        if not 0.0 <= current_percentile <= 1.0:
            raise ValueError("percentile must be between 0 and 1")
        if self.percentile is None:
            self.percentile = current_percentile
        elif self.percentile != current_percentile:
            raise ValueError("percentile must be constant within an aggregate")
        self.values.append(float(value))

    def finalize(self) -> float | None:
        if not self.values:
            return None
        self.values.sort()
        percentile = self.percentile or 0.0
        position = (len(self.values) - 1) * percentile
        lower = math.floor(position)
        upper = math.ceil(position)
        if lower == upper:
            return self.values[lower]
        weight = position - lower
        return self.values[lower] + (self.values[upper] - self.values[lower]) * weight


def _sqlite_regexp_replace(value: Any, pattern: Any, replacement: Any) -> str | None:
    if value is None or pattern is None or replacement is None:
        return None
    return re.sub(str(pattern), str(replacement), str(value))


def _register_sqlite_compatibility_functions(connection: Any) -> None:
    connection.create_function("REGEXP_REPLACE", 3, _sqlite_regexp_replace)
    connection.create_aggregate("STDDEV", 1, _SQLiteStdDev)
    connection.create_aggregate("STDDEV_SAMP", 1, _SQLiteStdDev)
    connection.create_aggregate("PERCENTILE_CONT", 2, _SQLitePercentileCont)


class SQLiteAdapter(PlatformAdapter):
    declared_decimal_money_type = "float"
    driver_isolation_capability = DriverIsolationCapability.NOT_APPLICABLE
    timing_method = TIMING_METHOD_QUERY_ONLY
    plan_capture_phase_eligible = True
    supports_refresh_functions = True
    database_marker_write_sql = f"PRAGMA application_id = {_BENCHBOX_APPLICATION_ID}"
    database_marker_replaceable_sql = (
        f"SELECT application_id = {_BENCHBOX_APPLICATION_ID} OR NOT EXISTS (SELECT 1 FROM sqlite_master) "
        "FROM pragma_application_id"
    )

    @property
    def platform_name(self) -> str:
        return "SQLite"

    @staticmethod
    def add_cli_arguments(parser) -> None:
        if not hasattr(parser, "add_argument"):
            return
        try:
            parser.add_argument(
                "--sqlite-database",
                dest="database_path",
                help="SQLite database path (auto-generated when --benchmark/--scale provided)",
            )
            parser.add_argument(
                "--sqlite-timeout",
                dest="timeout",
                type=float,
                default=30.0,
                help="SQLite connection timeout in seconds",
            )
            parser.add_argument(
                "--sqlite-check-same-thread",
                dest="check_same_thread",
                action="store_true",
                help="Enable SQLite check_same_thread flag",
            )
        except Exception:
            pass

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from pathlib import Path

        from benchbox.utils.database_naming import generate_database_filename

        adapter_config = {}

        if config.get("database_path"):
            adapter_config["database_path"] = config["database_path"]
        elif config.get("connection_string"):
            adapter_config["database_path"] = config["connection_string"]
        elif config.get("benchmark") and config.get("scale_factor") is not None:
            from benchbox.utils.path_utils import get_benchmark_runs_databases_path

            if config.get("output_dir"):
                data_dir = get_benchmark_runs_databases_path(
                    config["benchmark"],
                    config["scale_factor"],
                    base_dir=Path(config["output_dir"]) / "databases",
                )
            else:
                data_dir = get_benchmark_runs_databases_path(config["benchmark"], config["scale_factor"])

            if config.get("database_name"):
                db_filename = f"{config['database_name']}.db"
            else:
                db_filename = generate_database_filename(
                    benchmark_name=config["benchmark"],
                    scale_factor=config["scale_factor"],
                    platform="sqlite",
                    tuning_config=config.get("tuning_config"),
                )
            adapter_config["database_path"] = str(data_dir / db_filename)
            data_dir.mkdir(parents=True, exist_ok=True)
        else:
            from ..core.exceptions import ConfigurationError

            raise ConfigurationError(
                "SQLite requires database path configuration.\n"
                "Either pass --platform-option database_path=<path> or provide --benchmark and --scale."
            )

        adapter_config["timeout"] = config.get("timeout", 30.0)
        adapter_config["check_same_thread"] = config.get("check_same_thread", False)

        _opts = config.get("options") or {}
        adapter_config["force_recreate"] = bool(
            config.get("force_recreate") or _opts.get("force_recreate") or config.get("force")
        )

        from benchbox.platforms.base.config_utils import PLAN_FORWARD_KEYS

        for key in PLAN_FORWARD_KEYS:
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
        ]:
            if key in config:
                adapter_config[key] = config[key]

        return cls(**adapter_config)

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "sqlite",
            "platform_name": "SQLite",
            "connection_mode": "memory" if self.database_path == ":memory:" else "file",
            "configuration": {
                "database_path": self.database_path,
                "timeout": self.timeout,
                "check_same_thread": self.check_same_thread,
            },
        }

        try:
            import sqlite3

            platform_info["client_library_version"] = "builtin"
            platform_info["platform_version"] = sqlite3.sqlite_version
        except (ImportError, AttributeError):
            platform_info["client_library_version"] = None
            platform_info["platform_version"] = None

        if connection is not None:
            try:
                engine_version = connection.execute("SELECT sqlite_version()").fetchone()[0]
                if isinstance(engine_version, str) and engine_version:
                    platform_info["engine_version"] = engine_version
                    platform_info["engine_version_source"] = "sql_query"
            except _SQLITE_VERSION_ERRORS:
                pass

        return platform_info

    def loaded_column_types(self, connection: Any, table: str) -> list[tuple[str, str]]:
        name = table.replace("'", "''")
        return read_rows(self, connection, f"SELECT name, type FROM pragma_table_info('{name}')")

    def get_target_dialect(self) -> str:
        return "sqlite"

    def enforced_primary_key_tables(self, connection: Any, tables: Sequence[str]) -> list[str]:
        enforced = []
        for table in tables:
            row = connection.execute(f"SELECT COUNT(*) FROM pragma_table_info('{table}') WHERE pk > 0").fetchone()
            if row is not None and row[0] > 0:
                enforced.append(table)
        return sorted(enforced)

    def __init__(self, **config):
        super().__init__(**config)
        if sqlite3 is None:
            raise ImportError("SQLite not available (should be included with Python)")

        self.database_path = config.get("database_path", ":memory:")
        self.timeout = config.get("timeout", 30.0)
        self.check_same_thread = config.get("check_same_thread", False)

    def get_database_path(self, **connection_config) -> str | None:
        db_path = connection_config.get("database_path")
        if db_path is not None:
            return db_path
        return self.database_path

    def _open_connection(self, db_path: str | None) -> Any:
        conn = sqlite3.connect(
            db_path,
            timeout=self.timeout,
            check_same_thread=self.check_same_thread,
            cached_statements=0,
            factory=_SQLiteScriptConnection,
        )

        _register_sqlite_compatibility_functions(conn)

        conn.execute("PRAGMA foreign_keys = ON")
        if not getattr(self, "_validating_database", False):
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = 10000")
        conn.execute("PRAGMA temp_store = MEMORY")
        return conn

    @staticmethod
    def _main_database_file(connection: Any) -> str:
        for _seq, name, file in connection.execute("PRAGMA database_list").fetchall():
            if name == "main":
                return file or ""
        return ""

    _IN_MEMORY_REQUIRES_FILE_MESSAGE = (
        "SQLite throughput requires a file-backed database: an in-memory database cannot be "
        "shared by independent stream connections. Use a database_path on disk."
    )

    def ensure_stream_sessions_supported(self, connection: Any = None) -> None:
        if connection is not None:
            in_memory = not self._main_database_file(connection)
        else:
            database_path = str(self.get_database_path() or "")
            in_memory = database_path in {"", ":memory:"} or database_path.startswith("file::memory:")
        if in_memory:
            raise RuntimeError(self._IN_MEMORY_REQUIRES_FILE_MESSAGE)

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Any:
        database_file = self._main_database_file(connection)
        if not database_file:
            return _make_stream_cursor(connection)
        stream_connection = self._open_connection(database_file)
        try:
            if benchmark_type is not None:
                self.configure_for_benchmark(stream_connection, benchmark_type)
        except Exception:
            stream_connection.close()
            raise
        return stream_connection

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start("SQLite connection")

        self.handle_existing_database(**connection_config)

        db_path = self.get_database_path(**connection_config)
        self.log_very_verbose(f"SQLite database path: {db_path}")

        conn = self._open_connection(db_path)

        optimizations_applied = [
            "foreign_keys=ON",
            "journal_mode=WAL",
            "synchronous=NORMAL",
            "cache_size=10000",
            "temp_store=MEMORY",
        ]

        self.log_operation_complete("SQLite connection", details=f"Applied: {', '.join(optimizations_applied)}")

        return conn

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()
        self.log_operation_start("Schema creation", f"benchmark: {benchmark.__class__.__name__}")

        from benchbox.utils.dialect_utils import split_sql_statements

        schema_sql = translate_schema_with_tpcds_fk_strip(self, benchmark, "sqlite")

        self.log_very_verbose(f"Executing schema creation script ({len(schema_sql)} characters)")

        self.claim_database_for_schema(benchmark, self._raw_schema_connection(connection))
        statements = split_sql_statements(schema_sql, "sqlite")
        before = self.tables_before_create(connection, statements)
        connection.executescript(schema_sql)
        for statement in statements:
            self._record_primitive_ddl(benchmark, connection, statement, before=before)
        connection.commit()

        duration = elapsed_seconds(start_time)
        self.log_operation_complete("Schema creation", duration, "Schema and tables created")
        return duration

    def apply_table_tunings(self, table_tuning: TableTuning, connection: Any) -> None:
        pass

    def generate_tuning_clause(self, table_tuning: TableTuning) -> str:
        return ""

    def apply_unified_tuning(self, unified_config: UnifiedTuningConfiguration, connection: Any) -> None:
        pass

    def apply_platform_optimizations(self, platform_config: PlatformOptimizationConfiguration, connection: Any) -> None:
        pass

    def apply_constraint_configuration(
        self,
        primary_key_config: PrimaryKeyConfiguration,
        foreign_key_config: ForeignKeyConfiguration,
        connection: Any,
    ) -> None:
        if foreign_key_config and hasattr(foreign_key_config, "enabled"):
            if foreign_key_config.enabled:
                connection.execute("PRAGMA foreign_keys = ON")
            else:
                connection.execute("PRAGMA foreign_keys = OFF")

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        from benchbox.platforms.base.data_loading import (
            DataLoader,
            DataSource,
            DelimitedFileHandler,
            FileFormatRegistry,
            resolve_csv_dialect,
        )

        def sqlite_handler_factory(file_path, adapter, benchmark_instance, table_name=None, data_source=None):
            if FileFormatRegistry.get_base_data_extension(file_path) not in (".tbl", ".dat", ".csv"):
                return None
            dialect_source = data_source or DataSource(source_type="sqlite_handler", tables={})
            dialect = resolve_csv_dialect(dialect_source, table_name or file_path.stem, file_path, benchmark_instance)
            return DelimitedFileHandler(
                dialect.delimiter,
                null_marker=dialect.null_marker,
                quote=dialect.quote,
                has_header=dialect.has_header,
            )

        loader = DataLoader(
            adapter=self,
            benchmark=benchmark,
            connection=connection,
            data_dir=data_dir,
            handler_factory=sqlite_handler_factory,
            tuning_config=self.unified_tuning_configuration if self.tuning_enabled else None,
        )
        table_stats, loading_time = loader.load()
        helper_index_time = self._apply_benchmark_helper_indexes(benchmark, connection)
        return table_stats, loading_time + helper_index_time, None

    def _setup_reused_database_phases(self, benchmark, connection: Any) -> tuple:
        if self.table_mode != "external":
            self._apply_benchmark_helper_indexes(benchmark, connection, required=True)
        return super()._setup_reused_database_phases(benchmark, connection)

    def _apply_benchmark_helper_indexes(self, benchmark: Any, connection: Any, *, required: bool = False) -> float:
        if _is_tpch_benchmark(benchmark):
            is_havoc = _is_tpchavoc_benchmark(benchmark)
            return self._apply_helper_index_set(
                benchmark_name="TPC-H",
                required_tables=_TPCH_TABLES,
                statements=_TPCHAVOC_HELPER_INDEXES if is_havoc else _TPCH_HELPER_INDEXES,
                connection=connection,
                analyze=is_havoc,
                required=required,
            )
        if _is_joinorder_benchmark(benchmark):
            return self._apply_helper_index_set(
                benchmark_name="JoinOrder",
                required_tables=_JOINORDER_TABLES,
                statements=_JOINORDER_HELPER_INDEXES,
                connection=connection,
                analyze=True,
                required=required,
            )
        if _is_datavault_benchmark(benchmark):
            required_tables, statements = _datavault_helper_index_set()
            return self._apply_helper_index_set(
                benchmark_name="Data Vault",
                required_tables=required_tables,
                statements=statements,
                connection=connection,
                analyze=True,
                required=required,
            )

        return 0.0

    def _get_existing_indexes(self, connection: Any) -> set[str]:
        try:
            return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        except TypeError:
            return set()

    @staticmethod
    def _helper_index_name(statement: str) -> str | None:
        name = statement.removeprefix("CREATE INDEX IF NOT EXISTS").strip().split(" ON ", 1)[0].strip()
        return name.strip('"[]`') or None

    def _apply_helper_index_set(
        self,
        *,
        benchmark_name: str,
        required_tables: frozenset[str],
        statements: tuple[str, ...],
        connection: Any,
        analyze: bool,
        required: bool = False,
    ) -> float:
        existing_tables = set(self._get_existing_tables(connection))
        if not required_tables.issubset(existing_tables):
            missing = ", ".join(sorted(required_tables - existing_tables))
            if required:
                raise RuntimeError(f"Cannot restore SQLite {benchmark_name} helper indexes; missing tables: {missing}")
            self.log_very_verbose(f"Skipping SQLite {benchmark_name} helper indexes; missing tables: {missing}")
            return 0.0
        start_time = mono_time()
        existing_indexes = self._get_existing_indexes(connection) if required else set()
        created = 0
        for statement in statements:
            name = self._helper_index_name(statement)
            if name and name in existing_indexes:
                continue
            try:
                connection.execute(statement)
                created += 1
            except Exception as exc:
                if required:
                    raise RuntimeError(f"Cannot restore SQLite {benchmark_name} helper indexes: {exc}") from exc
                self.logger.warning("SQLite helper index creation failed: %s", exc)
        if created and analyze:
            try:
                connection.execute("ANALYZE")
            except Exception as exc:
                self.logger.warning("SQLite ANALYZE after helper indexes failed: %s", exc)

        if created:
            connection.commit()
            self.log_verbose(f"Applied {created} SQLite {benchmark_name} helper index(es)")

        return elapsed_seconds(start_time)

    def _build_ctas_sort_sql(self, table_name: str, sort_columns: list[TuningColumn]) -> str | None:
        return None

    def unlisted_objects_in_database(self, connection: Any) -> list[str]:
        from .base.validation import SchemaValidator

        cursor = connection.cursor()
        cursor.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('view', 'trigger') AND name NOT LIKE 'sqlite!_%' ESCAPE '!'"
        )
        objects = cursor.fetchall()
        views = SchemaValidator(self, {}).unrelated_tables({name.lower() for kind, name in objects if kind == "view"})
        return [f"{kind} {name}" for kind, name in objects if kind == "trigger" or name.lower() in views]

    def _refuse_loads_written_elsewhere(self, connection: Any, names: set[str], existing: set[str]) -> None:
        databases = connection.execute("PRAGMA database_list").fetchall()
        if not isinstance(databases, list):
            return

        def held(database: str) -> set[str]:
            quoted = database.replace('"', '""')
            rows = connection.execute(
                f"SELECT lower(name) FROM \"{quoted}\".sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
            return {row[0] for row in rows}

        attached = set().union(*(held(name) for _, name, _ in databases if name not in ("main", "temp")))
        self._refuse_elsewhere(
            names & (held("temp") | (attached - held("main"))),
            "an unqualified insert would write to a temporary or attached table; drop or rename that table, "
            "or detach that database",
        )

    def _get_existing_tables(self, connection) -> list[str]:
        cursor = connection.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite!_%' ESCAPE '!'")
        return [row[0].lower() for row in cursor.fetchall()]

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        if benchmark_type == "olap":
            connection.execute("PRAGMA query_only = false")
            connection.execute("PRAGMA read_uncommitted = true")
        elif benchmark_type == "oltp":
            connection.execute("PRAGMA synchronous = FULL")

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        if callable(getattr(connection, "cursor", None)):
            cursor = connection.cursor()
            _owns_cursor = True
        elif hasattr(connection, "connection") and callable(getattr(connection.connection, "cursor", None)):
            cursor = connection.connection.cursor()
            _owns_cursor = True
        else:
            cursor = connection
            _owns_cursor = False
        try:
            cursor.execute(f"EXPLAIN QUERY PLAN {query}")
            rows = cursor.fetchall()
            return _format_sqlite_query_plan(rows) if rows else None
        except Exception as e:
            from benchbox.platforms.base.result_capture import note_explain_error

            note_explain_error(e)
            self.logger.debug(f"Failed to get SQLite query plan: {e}")
            return None
        finally:
            if _owns_cursor and cursor is not None:
                cursor.close()

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.sqlite import SQLiteQueryPlanParser

        return SQLiteQueryPlanParser()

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
        ledger = RequestLedger()
        self.log_verbose(f"Executing query {query_id}")
        self.log_very_verbose(f"Query SQL (first 200 chars): {query[:200]}{'...' if len(query) > 200 else ''}")

        cursor = None
        _owns_cursor = False
        start_time = mono_time()
        try:
            _owns_cursor = callable(getattr(connection, "cursor", None))
            with outside_query_timer():
                cursor = connection.cursor() if _owns_cursor else connection
            start_time = mono_time()
            ledger.add_request()
            cursor.execute(query)
            results = cursor.fetchall()

            execution_time = elapsed_seconds(start_time)
            actual_row_count = len(results)

            validation_result = None
            with outside_query_timer():
                if validate_row_count and benchmark_type:
                    validation_result = self._validate_row_count_and_log(
                        benchmark_type, query_id, actual_row_count, scale_factor, stream_id
                    )

            timing_fields = self.timing_fields_for(
                connection,
                ledger,
                rows=results,
                elapsed_seconds=execution_time,
                is_throughput=is_throughput_stream_active(),
            )

            result = self._build_query_result_with_validation(
                query_id=query_id,
                execution_time=execution_time,
                actual_row_count=actual_row_count,
                first_row=results[0] if results else None,
                validation_result=validation_result,
                materialized_rows=results,
                timing_fields=timing_fields,
            )
            result["results"] = results

        except Exception as e:
            return self._build_query_failure_result(query_id, start_time, e)
        finally:
            if _owns_cursor and cursor is not None:
                cursor.close()

        if not self.capture_plans:
            with outside_query_timer():
                self.display_query_plan_if_enabled(connection, query, query_id)

        self._merge_plan_capture_into_result(result, connection, query, query_id)

        return result

    def run_power_test(self, benchmark, **kwargs) -> dict[str, Any]:
        raise NotImplementedError("Power test not implemented for SQLite adapter")

    def run_throughput_test(self, benchmark, **kwargs) -> dict[str, Any]:
        raise NotImplementedError("Throughput test not implemented for SQLite adapter")

    def run_maintenance_test(self, benchmark, **kwargs) -> dict[str, Any]:
        raise NotImplementedError("Maintenance test not implemented for SQLite adapter")


def _format_sqlite_query_plan(rows: list) -> str | None:
    if not rows:
        return None
    lines = ["QUERY PLAN"]
    for row in rows:
        detail = " ".join(str(row[3]).split())
        lines.append(f"{int(row[0])}|{int(row[1])}|{detail}")
    return "\n".join(lines)


def _is_tpch_benchmark(benchmark: Any) -> bool:
    benchmark_id = str(getattr(benchmark, "benchmark_id", "") or getattr(benchmark, "id", "")).lower()
    if benchmark_id in {"tpch", "tpc-h"}:
        return True
    class_name = benchmark.__class__.__name__.lower()
    display_name = str(getattr(benchmark, "_name", "") or getattr(benchmark, "name", "")).lower()
    return "tpch" in class_name or "tpc-h" in display_name


def _is_tpchavoc_benchmark(benchmark: Any) -> bool:
    benchmark_id = str(getattr(benchmark, "benchmark_id", "") or getattr(benchmark, "id", "")).lower()
    return benchmark_id == "tpchavoc" or "tpchavoc" in benchmark.__class__.__name__.lower()


def _is_joinorder_benchmark(benchmark: Any) -> bool:
    benchmark_id = str(getattr(benchmark, "benchmark_id", "") or getattr(benchmark, "id", "")).lower()
    if benchmark_id in {"joinorder", "join-order"}:
        return True
    class_name = benchmark.__class__.__name__.lower()
    display_name = str(getattr(benchmark, "_name", "") or getattr(benchmark, "name", "")).lower()
    return "joinorder" in class_name or "join order" in display_name


def _is_datavault_benchmark(benchmark: Any) -> bool:
    benchmark_id = str(getattr(benchmark, "benchmark_id", "") or getattr(benchmark, "id", "")).lower()
    if benchmark_id in {"datavault", "data-vault", "data_vault"}:
        return True
    class_name = benchmark.__class__.__name__.lower()
    display_name = str(getattr(benchmark, "_name", "") or getattr(benchmark, "name", "")).lower()
    return "datavault" in class_name or "data vault" in display_name


def _datavault_helper_index_set() -> tuple[frozenset[str], tuple[str, ...]]:
    from benchbox.core.datavault.schema import HUBS, LINKS, SATELLITES

    statements: list[str] = []
    for table in HUBS:
        key = table.columns[0].name
        statements.append(f"CREATE INDEX IF NOT EXISTS idx_bb_dv_{table.name}_{key} ON {table.name} ({key})")
    for table in LINKS:
        for column in table.columns:
            if column.name.startswith("hk_"):
                statements.append(
                    f"CREATE INDEX IF NOT EXISTS idx_bb_dv_{table.name}_{column.name} ON {table.name} ({column.name})"
                )
    for table in SATELLITES:
        key = table.columns[0].name
        statements.append(
            f"CREATE INDEX IF NOT EXISTS idx_bb_dv_{table.name}_{key} ON {table.name} ({key}, load_end_dts)"
        )
    return frozenset(table.name for table in (*HUBS, *LINKS, *SATELLITES)), tuple(statements)
