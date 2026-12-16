from __future__ import annotations

import importlib
import logging
import re
import uuid
import warnings
from collections.abc import Sequence
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.runtime_env import DriverResolution, DriverRuntimeStrategy, load_driver_module

duckdb: Any = None

from benchbox.core.benchmark_registry import get_benchmark_id_for_class_name
from benchbox.core.errors import PlanCaptureError
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY, RequestLedger, outside_query_timer
from benchbox.utils.cloud_storage import get_cloud_path_info, is_cloud_path
from benchbox.utils.duckdb_extensions import (
    duckdb_relation_arrow_supported,
    finish_unfinished_result,
)
from benchbox.utils.duckdb_lambda import duckdb_query_text
from benchbox.utils.printing import diagnostic, emit

from .base import DriverIsolationCapability, PlatformAdapter
from .base.arrow_result import ArrowRows, fetch_result
from .base.ddl_helpers import translate_schema_with_tpcds_fk_strip

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import TuningColumn

logger = logging.getLogger(__name__)

_DUCKDB_MEMORY_SIZE_PATTERN = (
    r"\s*[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\s*"
    r"(?:B|bytes?|K|KB|kilobytes?|M|MB|megabytes?|G|GB|gigabytes?|T|TB|terabytes?|KiB|MiB|GiB|TiB)\s*"
)


def _arrow_fetcher(result: Any, dbapi_arrow: bool) -> Any:
    if not dbapi_arrow:
        return getattr(result, "fetch_arrow_table", None)
    method = getattr(result, "to_arrow_table", None)
    if method is None:
        return None

    def fetch() -> Any:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Arrow output on a DB-API result", category=UserWarning)
            return method()

    return fetch


def _as_bool(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    from benchbox.core.hooks.platform_hooks import parse_bool

    return parse_bool(str(value))


_MEMORY_LIMIT_PATTERN = re.compile(
    rf"^{_DUCKDB_MEMORY_SIZE_PATTERN}$",
    re.IGNORECASE,
)
_MAX_TEMP_DIRECTORY_SIZE_PATTERN = re.compile(
    rf"^(?:{_DUCKDB_MEMORY_SIZE_PATTERN}|90%\s+of\s+available\s+disk\s+space)$",
    re.IGNORECASE,
)


def _normalize_duckdb_version(raw_version: Any) -> str | None:
    if raw_version is None:
        return None
    version = str(raw_version).strip()
    if not version:
        return None
    if version.startswith("v") and len(version) > 1 and version[1].isdigit():
        version = version[1:]
    return version


class DuckDBConnectionWrapper:
    def __init__(self, connection, platform_adapter):
        self._connection = connection
        self._platform_adapter = platform_adapter

    def execute(self, query: str, parameters=None):
        if self._platform_adapter.dry_run_mode and not self._platform_adapter._catalog_lookup_active:
            self._platform_adapter.capture_sql(query, "query", None)
            return DuckDBCursorWrapper([], self._platform_adapter)
        else:
            return self._connection.execute(query, parameters)

    def commit(self):
        if not self._platform_adapter.dry_run_mode and hasattr(self._connection, "commit"):
            self._connection.commit()

    def close(self):
        if not self._platform_adapter.dry_run_mode:
            self._connection.close()

    def __getattr__(self, name):
        return getattr(self._connection, name)


class DuckDBCursorWrapper:
    def __init__(self, rows, platform_adapter):
        self._rows = rows
        self._platform_adapter = platform_adapter

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return None if not self._rows else self._rows[0]

    def fetchmany(self, size=None):
        return self._rows[:size] if size else self._rows


def _duckdb_interval_to_timedelta(value: Any) -> timedelta:
    nanoseconds = value.nanoseconds
    microseconds = nanoseconds // 1000 if nanoseconds >= 0 else -(-nanoseconds // 1000)
    return timedelta(days=value.months * 30 + value.days, microseconds=microseconds)


_DUCKDB_ARROW_CELL_CONVERTERS = {
    "HUGEINT": int,
    "UHUGEINT": int,
    "UUID": uuid.UUID,
    "INTERVAL": _duckdb_interval_to_timedelta,
    "TIMESTAMP_NS": lambda value: value.to_pydatetime(warn=False) if hasattr(value, "to_pydatetime") else value,
}


def _duckdb_arrow_converters(description: Any) -> dict[int, Any]:
    converters: dict[int, Any] = {}
    for index, column in enumerate(description or ()):
        type_name = str(column[1])
        converter = dict if type_name.startswith("MAP(") else _DUCKDB_ARROW_CELL_CONVERTERS.get(type_name)
        if converter is not None:
            converters[index] = converter
    return converters


def _build_duckdb_ctas_sort_sql(table_name: str, sort_columns) -> str:
    from benchbox.core.tuning.ddl_generator import get_ddl_generator
    from benchbox.core.tuning.interface import TableTuning

    generator = get_ddl_generator("duckdb")
    table_tuning = TableTuning(table_name=table_name, sorting=list(sort_columns))
    clauses = generator.generate_tuning_clauses(table_tuning)
    return generator.generate_ctas_ddl(
        table_name=table_name,
        source_query=f"SELECT * FROM {table_name}",
        tuning=clauses,
        or_replace=True,
    )


def _quote_duckdb_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _duckdb_index_sql(table_name: str, column_names: list[str], suffix: str) -> str:
    index_name = f"idx_{table_name.lower()}_{suffix}"
    columns = ", ".join(_quote_duckdb_identifier(column) for column in column_names)
    return f"CREATE INDEX IF NOT EXISTS {index_name} ON {_quote_duckdb_identifier(table_name)} ({columns})"


def _duckdb_sort_index_sql(table_name: str, column_names: list[str]) -> str:
    return _duckdb_index_sql(table_name, column_names, "sort")


def _duckdb_cluster_index_sql(table_name: str, column_names: list[str]) -> str:
    return _duckdb_index_sql(table_name, column_names, "cluster")


def _duckdb_handler_factory(file_path, adapter, benchmark_instance, table_name=None, data_source=None):
    from benchbox.platforms.base.data_loading import (
        DataSource,
        DuckDBDeltaHandler,
        DuckDBDuckLakeHandler,
        DuckDBNativeHandler,
        DuckDBParquetHandler,
        DuckDBVortexHandler,
        FileFormatRegistry,
        IcebergFileHandler,
        resolve_csv_dialect,
    )

    if file_path.is_dir():
        if (file_path / "metadata.ducklake").exists():
            return DuckDBDuckLakeHandler(adapter)
        if (file_path / "_delta_log").is_dir():
            return DuckDBDeltaHandler(adapter)
        if (file_path / "metadata").is_dir():
            return IcebergFileHandler()

    base_ext = FileFormatRegistry.get_base_data_extension(file_path)

    if base_ext in (".tbl", ".dat", ".csv"):
        dialect_source = data_source or DataSource(source_type="duckdb_handler", tables={})
        dialect = resolve_csv_dialect(dialect_source, table_name or file_path.stem, file_path, benchmark_instance)
        return DuckDBNativeHandler(
            dialect.delimiter,
            adapter,
            benchmark_instance,
            null_marker=dialect.null_marker,
            has_header=dialect.has_header,
        )
    if base_ext == ".parquet":
        return DuckDBParquetHandler(adapter)
    if base_ext == ".vortex":
        return DuckDBVortexHandler(adapter)
    return None


def _resolve_external_data_source(benchmark: Any, data_dir: Path, adapter: Any = None) -> Any:
    from benchbox.platforms.base.data_loading import DataSourceResolver

    return DataSourceResolver(
        platform_name="duckdb",
        table_mode=getattr(adapter, "table_mode", "native") if adapter else "native",
        platform_config=getattr(adapter, "config", None) if adapter else None,
        requested_format=getattr(adapter, "requested_table_format", None) if adapter else None,
    ).resolve(benchmark, data_dir)


def _external_table_sources_from_data_source(source: Any) -> dict[str, list[Path]]:
    from benchbox.platforms.base.data_loading import is_table_format_dir, normalize_table_paths

    if source is None:
        return {}

    table_sources: dict[str, list[Path]] = {}
    for table_name, raw_paths in source.tables.items():
        paths = normalize_table_paths(raw_paths)
        if not paths:
            raise ValueError(f"DuckDB external table {table_name!r} has no source paths")
        for path in paths:
            if not path.exists():
                raise FileNotFoundError(f"DuckDB external table {table_name!r} is missing source {path}")
            if len(paths) > 1 and is_table_format_dir(path):
                raise ValueError(f"DuckDB external table {table_name!r} requires a single table root: {path}")
            if (path / "metadata.ducklake").exists():
                raise ValueError(f"DuckDB external table {table_name!r} cannot scan DuckLake table {path}")
        table_sources[table_name] = paths

    return table_sources


def _try_delta_scan(
    connection: Any,
    source_paths: list[Path],
    ext_loaded: bool,
) -> tuple[str, bool] | None:
    from benchbox.platforms.base.data_loading import escape_sql_string_literal

    if len(source_paths) != 1 or not source_paths[0].is_dir() or not (source_paths[0] / "_delta_log").is_dir():
        return None
    if not ext_loaded:
        connection.execute("INSTALL delta")
        connection.execute("LOAD delta")
    escaped = escape_sql_string_literal(str(source_paths[0]))
    return f"delta_scan('{escaped}')", True


def _try_iceberg_scan(
    connection: Any,
    source_paths: list[Path],
    ext_loaded: bool,
) -> tuple[str, bool] | None:
    from benchbox.platforms.base.data_loading import escape_sql_string_literal

    if len(source_paths) != 1 or not source_paths[0].is_dir() or not (source_paths[0] / "metadata").is_dir():
        return None
    if not ext_loaded:
        connection.execute("INSTALL iceberg")
        connection.execute("LOAD iceberg")
    escaped = escape_sql_string_literal(str(source_paths[0]))
    return f"iceberg_scan('{escaped}')", True


def _try_vortex_scan(
    connection: Any,
    source_paths: list[Path],
    ext_loaded: bool,
) -> tuple[str, bool] | None:
    from benchbox.platforms.base.data_loading import escape_sql_string_literal

    vortex_paths: list[Path] = []
    for path in source_paths:
        if path.is_dir():
            vortex_paths.extend(sorted(path.glob("*.vortex")))
        elif path.suffix.lower() == ".vortex":
            vortex_paths.append(path)
    if not vortex_paths:
        return None

    if not ext_loaded:
        try:
            connection.execute("INSTALL vortex")
            connection.execute("LOAD vortex")
        except Exception as e:
            raise RuntimeError(
                "DuckDB external table mode for Vortex files requires the DuckDB vortex extension. "
                "Install/load failed. Ensure your DuckDB runtime supports the extension, "
                "or use --table-mode native."
            ) from e

    escaped_paths = [escape_sql_string_literal(str(p)) for p in vortex_paths]
    if len(escaped_paths) == 1:
        scan_expr = f"read_vortex('{escaped_paths[0]}')"
    else:
        union_terms = [f"SELECT * FROM read_vortex('{p}')" for p in escaped_paths]
        scan_expr = "(" + " UNION ALL ".join(union_terms) + ")"

    try:
        connection.execute(f"SELECT * FROM {scan_expr} LIMIT 1").fetchall()
    except Exception as probe_error:
        raise RuntimeError(
            "DuckDB cannot read these Vortex files. This typically occurs when files were "
            "written by Python Vortex bindings instead of the DuckDB vortex extension. "
            "Re-run with --force datagen to regenerate files using the DuckDB extension writer, "
            "or use --table-mode native to load data into DuckDB tables directly."
        ) from probe_error

    return scan_expr, True


def _try_parquet_scan(source_paths: list[Path]) -> str | None:
    from benchbox.platforms.base.data_loading import escape_sql_string_literal

    parquet_paths: list[Path] = []
    for path in source_paths:
        if path.is_dir():
            parquet_paths.extend(sorted(path.glob("*.parquet")))
        elif path.suffix.lower() == ".parquet":
            parquet_paths.append(path)
    if not parquet_paths:
        return None

    escaped = [escape_sql_string_literal(str(p)) for p in parquet_paths]
    if len(escaped) == 1:
        return f"read_parquet('{escaped[0]}')"
    path_array = "[" + ", ".join(f"'{p}'" for p in escaped) + "]"
    return f"read_parquet({path_array})"


def _try_text_scan(
    source_paths: list[Path],
    column_names: list[str] | None,
    *,
    data_source: Any | None = None,
    table_name: str | None = None,
    benchmark: Any | None = None,
) -> tuple[str, str] | None:
    from benchbox.utils.file_format import detect_data_format

    text_paths: list[Path] = []
    detected_fmt = "csv"
    for path in source_paths:
        if not path.is_dir():
            fmt = detect_data_format(path)
            if fmt in ("tbl", "csv"):
                text_paths.append(path)
                detected_fmt = fmt
    if not text_paths:
        return None

    return (
        _build_csv_scan_expression(
            text_paths,
            column_names,
            data_source=data_source,
            table_name=table_name,
            benchmark=benchmark,
        ),
        detected_fmt,
    )


def _build_duckdb_external_scan_expression(
    connection: Any,
    source_paths: list[Path],
    *,
    delta_extension_loaded: bool,
    vortex_extension_loaded: bool,
    iceberg_extension_loaded: bool = False,
    column_names: list[str] | None = None,
    data_source: Any | None = None,
    table_name: str | None = None,
    benchmark: Any | None = None,
) -> tuple[str, bool, bool, bool, str]:
    result = _try_delta_scan(connection, source_paths, delta_extension_loaded)
    if result:
        return result[0], True, vortex_extension_loaded, iceberg_extension_loaded, "delta"

    result = _try_iceberg_scan(connection, source_paths, iceberg_extension_loaded)
    if result:
        return result[0], delta_extension_loaded, vortex_extension_loaded, True, "iceberg"

    result = _try_vortex_scan(connection, source_paths, vortex_extension_loaded)
    if result:
        return result[0], delta_extension_loaded, True, iceberg_extension_loaded, "vortex"

    parquet_expr = _try_parquet_scan(source_paths)
    if parquet_expr:
        return parquet_expr, delta_extension_loaded, vortex_extension_loaded, iceberg_extension_loaded, "parquet"

    text_result = _try_text_scan(
        source_paths,
        column_names,
        data_source=data_source,
        table_name=table_name,
        benchmark=benchmark,
    )
    if text_result:
        return text_result[0], delta_extension_loaded, vortex_extension_loaded, iceberg_extension_loaded, text_result[1]

    formatted_sources = ", ".join(str(path) for path in source_paths)
    raise RuntimeError(
        "DuckDB external table mode requires Parquet, Vortex, Delta, Iceberg, "
        f"or delimited text files (TBL/CSV/DAT). Received: {formatted_sources}"
    )


def _build_csv_scan_expression(
    text_paths: list[Path],
    column_names: list[str] | None,
    *,
    data_source: Any | None = None,
    table_name: str | None = None,
    benchmark: Any | None = None,
) -> str:
    from benchbox.core.manifest.file_headers import partition_files_by_header
    from benchbox.platforms.base.data_loading import (
        DUCKDB_NO_NULL_CONVERSION_SENTINEL,
        NO_BENCHMARK,
        DataSource,
        escape_sql_string_literal,
        resolve_csv_dialect,
    )
    from benchbox.utils.file_format import (
        get_column_names_with_trailing,
        has_trailing_delimiter,
    )

    dialect_source = data_source or DataSource(source_type="external_scan", tables={})
    groups = partition_files_by_header(
        text_paths, dialect_source.table_metadata.get((table_name or text_paths[0].stem).lower())
    )
    if len(groups) > 1:
        scans = [
            _build_csv_scan_expression(
                group, column_names, data_source=data_source, table_name=table_name, benchmark=benchmark
            )
            for group in groups
        ]
        return "(" + " UNION ALL ".join(f"SELECT * FROM {scan}" for scan in scans) + ")"
    dialect = resolve_csv_dialect(
        dialect_source,
        table_name or text_paths[0].stem,
        text_paths[0],
        benchmark if benchmark is not None else NO_BENCHMARK,
    )
    delimiter = dialect.delimiter
    escaped_paths = [escape_sql_string_literal(str(p)) for p in text_paths]
    if len(escaped_paths) == 1:
        path_expr = f"'{escaped_paths[0]}'"
    else:
        path_expr = "[" + ", ".join(f"'{p}'" for p in escaped_paths) + "]"

    csv_params = [
        f"delim='{escape_sql_string_literal(delimiter)}'",
        f"header={str(dialect.has_header).lower()}",
        "ignore_errors=true",
    ]
    null_marker = dialect.null_marker
    if null_marker is None:
        null_marker = DUCKDB_NO_NULL_CONVERSION_SENTINEL
    csv_params.append(f"nullstr='{escape_sql_string_literal(null_marker)}'")

    if column_names and not dialect.has_header:
        trailing = dialect.null_marker is not None and has_trailing_delimiter(text_paths[0], delimiter, column_names)
        all_names = get_column_names_with_trailing(column_names, trailing)
        names_param = ", ".join(f"'{col}'" for col in all_names)
        csv_params.extend([f"names=[{names_param}]", "null_padding=true"])
        scan_expr = f"read_csv({path_expr}, {', '.join(csv_params)})"
        if trailing:
            select_cols = ", ".join(f'"{col}"' for col in column_names)
            return f"(SELECT {select_cols} FROM {scan_expr})"
        return scan_expr

    csv_params.append("auto_detect=true")
    return f"read_csv({path_expr}, {', '.join(csv_params)})"


def _get_benchmark_column_names(benchmark: Any, table_name: str) -> list[str] | None:
    schema: dict | None = None
    if hasattr(benchmark, "_impl") and hasattr(benchmark._impl, "get_schema"):
        raw = benchmark._impl.get_schema()
        if isinstance(raw, dict):
            schema = raw
    if schema is None and hasattr(benchmark, "get_schema"):
        raw = benchmark.get_schema()
        if isinstance(raw, dict):
            schema = raw
    if not schema:
        return None
    table_def = schema.get(table_name)
    if not table_def or "columns" not in table_def:
        return None
    return [col["name"] for col in table_def["columns"]]


def _create_duckdb_external_views(
    adapter: Any,
    benchmark: Any,
    connection: Any,
    data_dir: Path,
) -> tuple[dict[str, int], float, dict[str, Any] | None]:
    from benchbox.platforms.base.data_loading import validate_sql_identifier

    start_time = mono_time()
    data_dir = Path(data_dir)
    source = _resolve_external_data_source(benchmark, data_dir, adapter=adapter)
    table_sources = _external_table_sources_from_data_source(source)
    if not table_sources:
        raise RuntimeError(f"No external source files found under {data_dir}")

    if hasattr(benchmark, "get_table_loading_order"):
        ordered_tables = benchmark.get_table_loading_order(list(table_sources.keys()))
    else:
        ordered_tables = sorted(table_sources.keys())

    table_stats: dict[str, int] = {}
    delta_loaded = False
    vortex_loaded = False
    iceberg_loaded = False
    detected_format: str | None = None
    for table_name in ordered_tables:
        if table_name not in table_sources:
            continue

        validated_table = validate_sql_identifier(table_name, "table name")
        col_names = _get_benchmark_column_names(benchmark, table_name)
        scan_expr, delta_loaded, vortex_loaded, iceberg_loaded, fmt = _build_duckdb_external_scan_expression(
            connection,
            table_sources[table_name],
            delta_extension_loaded=delta_loaded,
            vortex_extension_loaded=vortex_loaded,
            iceberg_extension_loaded=iceberg_loaded,
            column_names=col_names,
            data_source=source,
            table_name=table_name,
            benchmark=benchmark,
        )
        if detected_format is None:
            detected_format = fmt

        existing = connection.execute(
            f"SELECT table_type FROM information_schema.tables "
            f"WHERE table_schema = 'main' AND table_name = '{validated_table}'"
        ).fetchone()
        if existing:
            if existing[0] == "BASE TABLE":
                connection.execute(f"DROP TABLE {validated_table}")
            else:
                connection.execute(f"DROP VIEW {validated_table}")
        connection.execute(f"CREATE VIEW {validated_table} AS SELECT * FROM {scan_expr}")
        row = connection.execute(f"SELECT COUNT(*) FROM {scan_expr}").fetchone()
        table_stats[table_name] = int(row[0]) if row else 0

    if detected_format is not None:
        adapter.external_format = detected_format
    loading_time = elapsed_seconds(start_time)
    return table_stats, loading_time, None


class DuckDBAdapter(PlatformAdapter):
    driver_isolation_capability = DriverIsolationCapability.SUPPORTED
    timing_method = TIMING_METHOD_QUERY_ONLY
    supports_external_tables = True
    supports_refresh_functions = True
    supports_native_refresh_ingest = True
    plan_capture_phase_eligible = True
    physical_identifier_case = "lower"
    default_fetch_mode = FETCH_MODE_ARROW
    applied_system_defaults = frozenset({"memory_limit", "thread_limit"})
    index_ddl_unsupported_reason: str | None = None
    _catalog_lookup_active: bool = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "default_fetch_mode" not in cls.__dict__:
            cls.default_fetch_mode = FETCH_MODE_ROWS

    @property
    def platform_name(self) -> str:
        return "DuckDB"

    def _drop_unsupported_index_intent(self, kind: str, table_name: str) -> None:
        ledger = getattr(self, "_applied_tuning_ledger", None)
        if ledger is not None and self.index_ddl_unsupported_reason is not None:
            ledger.record_dropped(f"{kind}:{table_name}", self.index_ddl_unsupported_reason)

    def _catalog_identifier(self, connection: Any, sql: str, params: list[str], logical: str) -> str | None:
        target = connection if connection is not None else self.connection
        if target is None:
            return None
        self._catalog_lookup_active = True
        try:
            names = [row[0] for row in target.execute(sql, params).fetchall()]
        except Exception:
            return None
        finally:
            self._catalog_lookup_active = False
        if logical in names:
            return logical
        return names[0] if names else None

    def resolve_physical_table(self, logical_name: str, connection: Any = None) -> str:
        found = self._catalog_identifier(
            connection,
            "SELECT table_name FROM duckdb_tables() WHERE database_name = current_database() "
            "AND schema_name = current_schema() AND lower(table_name) = lower(?) ORDER BY table_name",
            [logical_name],
            logical_name,
        )
        return found if found is not None else super().resolve_physical_table(logical_name, connection)

    def resolve_physical_column(self, table_name: str, logical_column: str, connection: Any = None) -> str:
        found = self._catalog_identifier(
            connection,
            "SELECT column_name FROM duckdb_columns() WHERE database_name = current_database() "
            "AND schema_name = current_schema() AND lower(table_name) = lower(?) "
            "AND lower(column_name) = lower(?) ORDER BY column_name",
            [table_name, logical_column],
            logical_column,
        )
        return found if found is not None else super().resolve_physical_column(table_name, logical_column, connection)

    def get_tuning_introspector(self):
        from benchbox.platforms.base import tuning_trust

        return tuning_trust.duckdb_tuning_introspector()

    @staticmethod
    def add_cli_arguments(parser) -> None:
        duckdb_group = parser.add_argument_group("DuckDB Arguments")
        duckdb_group.add_argument("--duckdb-database-path", type=str, help="Path to DuckDB database file")
        duckdb_group.add_argument("--memory-limit", type=str, default="4GB", help="DuckDB memory limit")

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from pathlib import Path

        from benchbox.utils.database_naming import generate_database_filename

        adapter_config = {}

        if config.get("database_path"):
            adapter_config["database_path"] = config["database_path"]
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
                platform="duckdb",
                tuning_config=config.get("tuning_config"),
            )
            adapter_config["database_path"] = str(data_dir / db_filename)
            data_dir.mkdir(parents=True, exist_ok=True)

        adapter_config["memory_limit"] = config.get("memory_limit", "4GB")

        adapter_config["force_recreate"] = config.get("force", False)

        for key in [
            "thread_limit",
            "temp_directory",
            "max_temp_directory_size",
            "progress_bar",
        ]:
            if key in config:
                adapter_config[key] = config[key]
        third_party = config.get("allow_third_party_extensions")
        if third_party is None:
            third_party = (config.get("options") or {}).get("allow_third_party_extensions")
        if third_party is not None:
            adapter_config["allow_third_party_extensions"] = third_party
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
        ]:
            if key in config:
                adapter_config[key] = config[key]
        for key in [
            "driver_package",
            "driver_version",
            "driver_version_requested",
            "driver_version_resolved",
            "driver_version_actual",
            "driver_runtime_strategy",
            "driver_runtime_path",
            "driver_runtime_python_executable",
            "driver_auto_install",
            "driver_auto_install_used",
        ]:
            if key in config:
                adapter_config[key] = config[key]

        return cls(**adapter_config)

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "duckdb",
            "platform_name": "DuckDB",
            "connection_mode": "memory" if self.database_path == ":memory:" else "file",
            "configuration": {
                "database_path": self.database_path,
                "memory_limit": self.memory_limit,
                "thread_limit": self.thread_limit,
                "max_temp_directory_size": self.max_temp_directory_size,
                "enable_progress_bar": self.enable_progress_bar,
                "result_cache_enabled": False,
            },
        }
        if self.allow_third_party_extensions:
            platform_info["configuration"]["allow_third_party_extensions"] = True
        if self.temp_directory:
            platform_info["configuration"]["temp_directory"] = self.temp_directory

        module_version = None
        if self._duckdb_module is not None:
            module_version = _normalize_duckdb_version(getattr(self._duckdb_module, "__version__", None))
            platform_info["client_library_version"] = module_version
            platform_info["platform_version"] = module_version
        else:
            platform_info["client_library_version"] = None
            platform_info["platform_version"] = None

        live_version = self._detect_connection_version(connection)
        if live_version:
            platform_info["platform_version"] = live_version
            platform_info["engine_version"] = live_version
            platform_info["engine_version_source"] = "sql_query"
            platform_info["driver_version_actual"] = live_version
            self.driver_version_actual = live_version
        elif self.driver_version_actual:
            platform_info["driver_version_actual"] = self.driver_version_actual
        elif module_version:
            platform_info["driver_version_actual"] = module_version

        if self.driver_runtime_strategy:
            platform_info["driver_runtime_strategy"] = self.driver_runtime_strategy
        if self.driver_version_requested:
            platform_info["driver_version_requested"] = self.driver_version_requested
        if self.driver_version_resolved:
            platform_info["driver_version_resolved"] = self.driver_version_resolved
        if self.driver_version_actual:
            platform_info["driver_version_actual"] = self.driver_version_actual

        return platform_info

    def __init__(self, **config):
        self._vector_probe: Any = None
        super().__init__(**config)
        self._duckdb_module = self._initialize_duckdb_runtime(config)
        self.database_path = config.get("database_path", ":memory:")
        raw_memory = config.get("memory_limit", "4GB")
        if raw_memory is not None:
            if not isinstance(raw_memory, str) or not _MEMORY_LIMIT_PATTERN.fullmatch(raw_memory):
                raise ValueError("memory_limit must use a bounded memory size (e.g., '4GB')")
        self.memory_limit = raw_memory
        raw_temp = config.get("max_temp_directory_size")
        if raw_temp is not None:
            if not isinstance(raw_temp, str) or not _MAX_TEMP_DIRECTORY_SIZE_PATTERN.fullmatch(raw_temp):
                raise ValueError(
                    "max_temp_directory_size must use a DuckDB size (e.g., '4GB' or '90% of available disk space')"
                )
        self.max_temp_directory_size = raw_temp
        self._warned_tpchavoc_spill = False
        raw_temp_directory = config.get("temp_directory")
        self.temp_directory = str(raw_temp_directory) if raw_temp_directory else None
        raw_threads = config.get("thread_limit")
        if raw_threads is not None:
            try:
                raw_threads = int(raw_threads)
            except (TypeError, ValueError) as exc:
                raise ValueError("thread_limit must be an integer") from exc
        self.thread_limit = raw_threads
        self.enable_progress_bar = config.get("progress_bar", False)
        self.allow_third_party_extensions = _as_bool(config.get("allow_third_party_extensions"))

    def _initialize_duckdb_runtime(self, config: dict[str, Any]):
        global duckdb

        requested = config.get("driver_version_requested") or config.get("driver_version")
        has_runtime_contract = any(
            config.get(key) is not None
            for key in (
                "driver_runtime_strategy",
                "driver_runtime_path",
                "driver_version_requested",
                "driver_version_resolved",
                "driver_version",
            )
        )

        if not has_runtime_contract:
            if duckdb is None:
                try:
                    duckdb = importlib.import_module("duckdb")
                except ImportError as exc:
                    raise ImportError("DuckDB not installed. Install with: pip install duckdb") from exc
            return duckdb

        resolution = DriverResolution(
            package=(config.get("driver_package") or "duckdb"),
            requested=requested,
            resolved=config.get("driver_version_resolved") or requested,
            actual=config.get("driver_version_actual"),
            auto_install_used=bool(config.get("driver_auto_install_used", False)),
            runtime_strategy=config.get("driver_runtime_strategy") or DriverRuntimeStrategy.CURRENT_PROCESS.value,
            runtime_path=config.get("driver_runtime_path"),
            runtime_python_executable=config.get("driver_runtime_python_executable"),
        )

        try:
            module = load_driver_module(
                import_name="duckdb",
                resolution=resolution,
                strict_version_check=bool(requested),
            )
        except Exception as exc:
            raise ImportError(
                f"DuckDB runtime initialization failed: {exc} "
                "Install duckdb or provide a valid isolated runtime for the requested version."
            ) from exc

        duckdb = module

        module_version = getattr(module, "__version__", None)
        if module_version:
            self.driver_version_actual = str(module_version)

        return module

    def _detect_connection_version(self, connection: Any) -> str | None:
        if connection is None:
            return None
        try:
            row = connection.execute("SELECT version()").fetchone()
        except Exception:
            return None
        if not row:
            return None
        if isinstance(row, (tuple, list)):
            if not row:
                return None
            candidate = row[0]
        elif isinstance(row, (str, bytes)):
            candidate = row
        else:
            return None
        return _normalize_duckdb_version(candidate)

    def get_database_path(self, **connection_config) -> str:
        db_path = connection_config.get("database_path")
        if db_path is not None:
            return db_path
        if self.database_path is not None:
            return self.database_path
        return ":memory:"

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start("DuckDB connection")

        self.handle_existing_database(**connection_config)

        db_path = self.get_database_path(**connection_config)
        self.log_very_verbose(f"DuckDB database path: {db_path}")

        if getattr(getattr(self, "benchmark", None), "benchmark_name", None) == "Semi-Structured":
            if self.database_was_reused:
                raise ValueError("Semi-Structured requires a fresh database to prove the input layout")
            conn = self._duckdb_module.connect(db_path, config={"storage_compatibility_version": "latest"})
        else:
            conn = self._duckdb_module.connect(db_path)
        self.log_very_verbose("DuckDB connection established")

        live_version = self._detect_connection_version(conn)
        if live_version:
            self.driver_version_actual = live_version

        if self.driver_version_requested and live_version and self.driver_version_requested != live_version:
            raise RuntimeError(
                f"DuckDB runtime version mismatch: requested {self.driver_version_requested}, but live connection reports {live_version}."
            )

        from benchbox.platforms.base.data_loading import escape_sql_string_literal

        config_applied = []
        if self.memory_limit:
            memory_limit = escape_sql_string_literal(str(self.memory_limit))
            conn.execute(f"SET memory_limit = '{memory_limit}'")
            config_applied.append(f"memory_limit={self.memory_limit}")
            self.log_very_verbose(f"DuckDB memory limit set to: {self.memory_limit}")

        if self.temp_directory:
            temp_directory = escape_sql_string_literal(self.temp_directory)
            conn.execute(f"SET temp_directory = '{temp_directory}'")
            config_applied.append(f"temp_directory={self.temp_directory}")
            self.log_very_verbose(f"DuckDB temp directory set to: {self.temp_directory}")

        if self.max_temp_directory_size:
            max_temp_directory_size = escape_sql_string_literal(str(self.max_temp_directory_size))
            conn.execute(f"SET max_temp_directory_size = '{max_temp_directory_size}'")
            config_applied.append(f"max_temp_directory_size={self.max_temp_directory_size}")
            self.log_very_verbose(f"DuckDB max temp directory size set to: {self.max_temp_directory_size}")

        if self.thread_limit is not None:
            conn.execute(f"SET threads TO {self.thread_limit}")
            config_applied.append(f"threads={self.thread_limit}")
            self.log_very_verbose(f"DuckDB thread limit set to: {self.thread_limit}")

        if self.enable_progress_bar:
            conn.execute("SET enable_progress_bar = true")
            config_applied.append("progress_bar=enabled")
            self.log_very_verbose("DuckDB progress bar enabled")

        conn.execute("SET default_order = 'ASC'")
        config_applied.append("OLAP optimizations")
        self.log_very_verbose("DuckDB OLAP optimizations applied")

        if self.show_query_plans and not self.capture_plans:
            conn.execute("SET enable_profiling = 'query_tree_optimizer'")
            config_applied.append("query profiling")
            self.log_very_verbose("DuckDB query profiling enabled")

        self.log_operation_complete("DuckDB connection", details=f"Applied: {', '.join(config_applied)}")

        if self.dry_run_mode:
            return DuckDBConnectionWrapper(conn, self)
        return conn

    def _rewrite_schema_statement(self, statement: str) -> str:
        return statement

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()
        self.log_operation_start("Schema creation", f"benchmark: {benchmark.__class__.__name__}")

        enable_primary_keys, enable_foreign_keys = self._get_constraint_configuration()
        self._log_constraint_configuration(enable_primary_keys, enable_foreign_keys)
        self.log_verbose(
            f"Schema constraints - Primary keys: {enable_primary_keys}, Foreign keys: {enable_foreign_keys}"
        )

        schema_sql = translate_schema_with_tpcds_fk_strip(self, benchmark, "duckdb")

        statements = []
        current_statement = []

        for line in schema_sql.split("\n"):
            if line.strip().startswith("CREATE TABLE") and current_statement:
                statements.append("\n".join(current_statement))
                current_statement = [line]
            else:
                current_statement.append(line)

        if current_statement:
            statements.append("\n".join(current_statement))

        tables_created = 0
        for statement in statements:
            if statement.strip():
                statement = self._rewrite_schema_statement(statement)

                import re

                table_name = "unknown"
                match = re.search(r"CREATE TABLE\s+\"?(\w+)", statement, re.IGNORECASE)
                if match:
                    table_name = match.group(1)

                if self.dry_run_mode:
                    self.capture_sql(statement, "create_table", table_name)
                    self.log_very_verbose(f"Captured CREATE TABLE statement for {table_name}")
                else:
                    try:
                        connection.execute(statement)
                        tables_created += 1
                        self.log_very_verbose(f"Created table: {table_name}")
                    except Exception as e:
                        raise Exception(f"Failed to create table {table_name}: {e}") from e

        duration = elapsed_seconds(start_time)
        self.log_operation_complete("Schema creation", duration, f"{tables_created} tables created")
        return duration

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        from benchbox.platforms.base.data_loading import DataLoader

        if getattr(benchmark, "benchmark_name", None) == "Semi-Structured" and not self.dry_run_mode:
            from benchbox.platforms.duckdb_semi_structured import load_events

            return load_events(benchmark, connection, external=False)

        if is_cloud_path(str(data_dir)):
            path_info = get_cloud_path_info(str(data_dir))
            self.log_verbose(f"Loading data from cloud storage: {path_info['provider']} bucket '{path_info['bucket']}'")
            emit(f"  Loading data from {path_info['provider']} cloud storage")

        loader = DataLoader(
            adapter=self,
            benchmark=benchmark,
            connection=connection,
            data_dir=data_dir,
            handler_factory=_duckdb_handler_factory,
            tuning_config=self.unified_tuning_configuration if self.tuning_enabled else None,
        )
        table_stats, loading_time = loader.load()
        return table_stats, loading_time, None

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        if getattr(benchmark, "benchmark_name", None) == "Semi-Structured" and not self.dry_run_mode:
            from benchbox.platforms.duckdb_semi_structured import load_events

            self.external_format = "parquet"
            return load_events(benchmark, connection, external=True)
        return _create_duckdb_external_views(self, benchmark, connection, data_dir)

    def _build_ctas_sort_sql(self, table_name: str, sort_columns: list[TuningColumn]) -> str | None:
        return _build_duckdb_ctas_sort_sql(table_name, sort_columns)

    def apply_ctas_sort(self, table_name: str, tuning_config: Any, connection: Any) -> bool:
        applied = super().apply_ctas_sort(table_name, tuning_config, connection)
        if applied and not self.dry_run_mode:
            self._recreate_sort_index_after_ctas(table_name, tuning_config, connection)
        return applied

    def _recreate_sort_index_after_ctas(self, table_name: str, tuning_config: Any, connection: Any) -> None:
        sort_columns = self._resolve_ctas_sort_columns(table_name, tuning_config)
        if not sort_columns or self.index_ddl_unsupported_reason is not None:
            return
        sorted_cols = sorted(sort_columns, key=lambda col: col.order)
        physical_table = self.resolve_physical_table(table_name, connection)
        physical_columns = [self.resolve_physical_column(table_name, col.name, connection) for col in sorted_cols]
        index_sql = _duckdb_sort_index_sql(physical_table, physical_columns)
        try:
            connection.execute(index_sql)
            self.log_verbose(f"Re-created sort index on {physical_table} after CTAS sort")
        except Exception as exc:
            self.logger.warning(f"Failed to re-create sort index on {physical_table} after CTAS: {exc}")
            self._record_sort_index_layout_op(index_sql, physical_table, status="failed", error=exc)
            return
        if self._record_kept_sort_index(index_sql, physical_table):
            return
        self._record_sort_index_layout_op(index_sql, physical_table, status="applied")

    def _record_kept_sort_index(self, index_sql: str, physical_table: str) -> bool:
        ledger = getattr(self, "_applied_tuning_ledger", None)
        if ledger is None or not self._requires_constraint_preserving_ctas_sort:
            return False
        original = ledger.executed_statement_index(lambda statement: statement.statement == index_sql)
        if original is None:
            return False
        ledger.record_satisfied(
            f"sort_index:{physical_table}",
            original,
            "the in-place sort rewrite keeps the existing sort index, so its re-create is a no-op",
        )
        return True

    def _record_sort_index_layout_op(
        self, statement: str, table: str, *, status: str, error: Exception | None = None
    ) -> None:
        from benchbox.core.tuning.applied_ledger import PHASE_POST_LOAD

        ops = getattr(self, "_applied_layout_operations", None)
        if ops is None:
            ops = []
            self._applied_layout_operations = ops
        ops.append(
            {
                "statement": statement,
                "phase": PHASE_POST_LOAD,
                "status": status,
                "mechanism": "sort_index",
                "table": table,
                "error_message": str(error) if error is not None else None,
            }
        )

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        benchmark = getattr(self, "benchmark", None)
        transaction_benchmark = getattr(benchmark, "_benchmark_label", "").lower() == "transaction primitives"
        if benchmark_type.lower() == "transaction_primitives" or transaction_benchmark:
            connection.execute("SET threads TO 1")

        if self.show_query_plans and not self.capture_plans:
            connection.execute("SET enable_profiling = 'query_tree'")

    @staticmethod
    def _score_vector_probe(result: dict[str, Any], probe: Any, rows: Any) -> None:
        if probe is not None and result["status"] == "SUCCESS":
            result["ann_recall"] = probe.score(rows)

    def _resolve_vector_probe(self, query_id: str, query: str) -> Any:
        probe = self._vector_probe if query_id == "Q5" else None
        if callable(probe):
            try:
                probe = self._vector_probe = probe()
            except QuerySkippedError as exc:
                probe = self._vector_probe = exc
        if isinstance(probe, QuerySkippedError):
            return {
                "query_id": query_id,
                "status": "SKIPPED",
                "execution_time_seconds": 0.0,
                "rows_returned": 0,
                "error": str(probe),
            }
        if probe is not None and probe.sql != query:
            raise ValueError("Q5 SQL differs from the verified HNSW plan")
        return probe

    def _warn_tpchavoc_spill(self, query_id: str, benchmark_type: str | None) -> None:
        if (
            query_id != "5_v1"
            or benchmark_type != "tpchavoc"
            or self.platform_name != "DuckDB"
            or self._warned_tpchavoc_spill
        ):
            return
        self._warned_tpchavoc_spill = True
        diagnostic(
            "Warning: TPC-Havoc 5_v1 exhausted about 83 GiB of temporary storage on DuckDB 2.0.1 at SF1. "
            "Limit spill space with --platform-option max_temp_directory_size=4GB (example). "
            "See duckdb/duckdb#30056."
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

        query = duckdb_query_text(query, getattr(self._duckdb_module, "__version__", None))

        if self.dry_run_mode:
            self.capture_sql(query, "query", None)
            return self._build_dry_run_result(query_id)

        self._warn_tpchavoc_spill(query_id, benchmark_type)

        probe = self._resolve_vector_probe(query_id, query)
        if isinstance(probe, dict):
            return probe

        ledger = RequestLedger()
        start_time = mono_time()

        try:
            if self.show_query_plans and not self.capture_plans:
                with outside_query_timer():
                    connection.execute("PRAGMA enable_profiling = 'query_tree'")
                logger.debug("DuckDB query profiling enabled for this query")

            via_relation = self.fetch_mode == FETCH_MODE_ARROW and duckdb_relation_arrow_supported(
                getattr(self._duckdb_module, "__version__", None)
            )
            if via_relation:
                finish_unfinished_result(connection)

            start_time = mono_time()
            ledger.add_request()
            result = connection.execute(query)
            fetched = fetch_result(
                self.fetch_mode, fetch_rows=result.fetchall, fetch_arrow=_arrow_fetcher(result, via_relation)
            )

            execution_time = elapsed_seconds(start_time)
            actual_row_count = fetched.row_count
            if isinstance(fetched.rows, ArrowRows):
                fetched.rows.convert_columns(_duckdb_arrow_converters(result.description))
            logger.debug(f"Query {query_id} completed in {execution_time:.3f}s, returned {actual_row_count} rows")

            validation_result = None
            result_digest = None
            with outside_query_timer():
                if not self.capture_plans:
                    self.display_query_plan_if_enabled(connection, query, query_id)

                if validate_row_count and benchmark_type:
                    validation_result = self._validate_row_count_and_log(
                        benchmark_type, query_id, actual_row_count, scale_factor, stream_id
                    )

                from benchbox.core.results.result_digest import compute_result_digest, result_digest_enabled

                if result_digest_enabled() and stream_id in (None, 0):
                    result_digest = compute_result_digest(fetched.rows)

            timing_fields = self.timing_fields_for(
                connection, ledger, rows=fetched.rows, elapsed_seconds=execution_time
            )

            result = self._build_query_result_with_validation(
                query_id=query_id,
                execution_time=execution_time,
                actual_row_count=actual_row_count,
                first_row=fetched.first_row,
                validation_result=validation_result,
                result_digest=result_digest,
                materialized_rows=fetched.rows,
                fetch_mode=fetched.fetch_mode,
                timing_fields=timing_fields,
            )

            self._merge_plan_capture_into_result(result, connection, query, query_id)
            self._score_vector_probe(result, probe, fetched.rows)

            return result

        except PlanCaptureError:
            raise
        except Exception as e:
            execution_time = elapsed_seconds(start_time)
            logger.error(f"Query {query_id} failed after {execution_time:.3f}s: {e}", exc_info=True)

            return {
                "query_id": query_id,
                "status": "FAILED",
                "execution_time_seconds": execution_time,
                "rows_returned": 0,
                "error": str(e),
                "error_type": type(e).__name__,
            }
        finally:
            if self.show_query_plans and not self.capture_plans:
                with outside_query_timer():
                    connection.execute("PRAGMA disable_profiling")

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        from benchbox.platforms.base.result_capture import is_dml_query

        analyze = self.analyze_plans
        if analyze and is_dml_query(query):
            analyze = False
        explain_options = "ANALYZE, FORMAT JSON" if analyze else "FORMAT JSON"
        try:
            rows = connection.execute(f"EXPLAIN ({explain_options}) {query}").fetchall()
            parts = [str(row[1]) for row in rows if len(row) > 1]
            if parts:
                return "\n".join(parts)
        except Exception:
            pass
        return None

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser

        return DuckDBQueryPlanParser()

    def _get_platform_metadata(self, connection: Any) -> dict[str, Any]:
        metadata = {
            "platform": self.platform_name,
            "duckdb_version": getattr(self._duckdb_module, "__version__", "unknown"),
            "result_cache_enabled": False,
        }

        try:
            settings = connection.execute("PRAGMA show_all_settings").fetchall()
            metadata["settings"] = {setting[0]: setting[1] for setting in settings}

            memory_info = connection.execute("PRAGMA database_size").fetchall()
            metadata["database_size"] = memory_info

        except Exception as e:
            metadata["metadata_error"] = str(e)

        return metadata

    def analyze_tables(self, connection: Any) -> None:
        try:
            tables = connection.execute("""
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = 'main' AND table_type = 'BASE TABLE'
            """).fetchall()

            for (table_name,) in tables:
                connection.execute(f"ANALYZE {table_name}")

            emit(f"✅ Analyzed {len(tables)} tables for query optimization")

        except Exception as e:
            emit(f"⚠️️  Could not analyze tables: {e}")

    def get_target_dialect(self) -> str:
        return "duckdb"

    def tpcdi_hooks(self) -> Any:
        if type(self) is not DuckDBAdapter:
            return None
        from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks

        return DuckDBTPCDIHooks(self)

    def _execute_queries_by_type(self, benchmark, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        if not self.is_dry_run and get_benchmark_id_for_class_name(type(benchmark).__name__) == "vector_search":
            from benchbox.core.vector_search.ann import ann_metrics, prepare_ann

            impl = getattr(benchmark, "_impl", benchmark)
            impl.ann_metrics = None
            subset = run_config.get("query_subset")
            if not subset or "Q5" in subset:
                with ExitStack() as stack:
                    self._vector_probe = lambda: stack.enter_context(
                        prepare_ann(connection, benchmark.get_query("Q5"), benchmark.get_query("Q1"))
                    )
                    try:
                        results = super()._execute_queries_by_type(benchmark, connection, run_config)
                    finally:
                        self._vector_probe = None
                samples = []
                for row in results:
                    recall = row.pop("ann_recall", None)
                    if recall is not None and row.get("run_type") != "warmup" and row["status"] == "SUCCESS":
                        samples.append((row["execution_time_seconds"], recall))
                impl.ann_metrics = ann_metrics(samples)
                return results
        return super()._execute_queries_by_type(benchmark, connection, run_config)

    def enforced_primary_key_tables(self, connection: Any, tables: Sequence[str]) -> list[str]:
        wanted = {table.lower() for table in tables}
        rows = connection.execute(
            "SELECT DISTINCT table_name FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY' "
            "AND database_name = current_database() AND schema_name = current_schema()"
        ).fetchall()
        return sorted(name.lower() for (name,) in rows if name.lower() in wanted)

    def ingest_refresh_file(
        self,
        connection: Any,
        table_name: str,
        columns: Sequence[tuple[str, str]],
        path: Path,
        null_marker: str | None = None,
    ) -> int:
        typed_columns = [
            f"'{name}': '{sql_type if sql_type in {'DECIMAL(15,2)', 'INTEGER', 'DATE'} else 'VARCHAR'}'"
            for name, sql_type in columns
        ]
        has_trailing_delimiter = False
        if null_marker is None:
            with path.open(encoding="utf-8") as source:
                has_trailing_delimiter = source.readline().rstrip("\r\n").endswith("|")
        if has_trailing_delimiter:
            typed_columns.append("'_trailing_delimiter': 'VARCHAR'")
        column_names = ", ".join(name for name, _ in columns)
        literal_path = str(path).replace("'", "''")
        literal_null = (null_marker if null_marker is not None else "__BENCHBOX_NO_NULL__").replace("'", "''")
        statement = (
            f"INSERT INTO {table_name} ({column_names}) SELECT {column_names} FROM read_csv('{literal_path}', "
            f"delim='|', header=false, quote='\"', escape='\"', nullstr='{literal_null}', "
            f"auto_detect=false, columns={{{', '.join(typed_columns)}}})"
        )
        row = connection.execute(statement).fetchone()
        if row is None:
            raise RuntimeError(f"DuckDB did not report the rows ingested into {table_name}")
        return int(row[0])

    def supports_tuning_type(self, tuning_type) -> bool:
        try:
            from benchbox.core.tuning.interface import TuningType

            return tuning_type in {TuningType.SORTING, TuningType.PARTITIONING}
        except ImportError:
            return False

    def generate_tuning_clause(self, table_tuning) -> str:
        if not table_tuning:
            return ""

        clauses = []

        return " ".join(clauses) if clauses else ""

    def preview_tuning_statements(self, table_name: str, table_tuning: Any) -> list[str]:
        from benchbox.core.tuning.interface import TuningType

        statements: list[str] = []
        index_supported = self.index_ddl_unsupported_reason is None
        sort_columns = sorted(table_tuning.get_columns_by_type(TuningType.SORTING), key=lambda col: col.order)
        if sort_columns:
            sort_names = [col.name for col in sort_columns]
            if index_supported:
                statements.append(_duckdb_sort_index_sql(table_name, sort_names))
            statements.append("BEGIN TRANSACTION;")
            statements.extend(self._build_fk_safe_ctas_sort_sql(table_name, sort_columns) or [])
            statements.append("COMMIT;")
            if index_supported:
                statements.append(_duckdb_sort_index_sql(table_name, sort_names))
        cluster_columns = sorted(table_tuning.get_columns_by_type(TuningType.CLUSTERING), key=lambda col: col.order)
        if cluster_columns and index_supported:
            statements.append(_duckdb_cluster_index_sql(table_name, [col.name for col in cluster_columns]))
        return statements

    def apply_table_tunings(self, table_name: str, table_tuning, connection: Any) -> None:
        if not table_tuning or not table_tuning.has_any_tuning():
            return

        table_name_upper = table_name.upper()
        self.logger.info(f"Applying DuckDB tunings for table: {table_name_upper}")

        try:
            from benchbox.core.tuning.interface import TuningType

            sort_columns = table_tuning.get_columns_by_type(TuningType.SORTING)
            if sort_columns:
                sorted_cols = sorted(sort_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]

                if self.index_ddl_unsupported_reason is not None:
                    self._drop_unsupported_index_intent("sorting", table_name_upper)
                else:
                    index_sql = _duckdb_sort_index_sql(
                        self.resolve_physical_table(table_name, connection),
                        [self.resolve_physical_column(table_name, name, connection) for name in column_names],
                    )

                    try:
                        connection.execute(index_sql)
                        self.logger.info(f"Created sort index on {table_name_upper}: {', '.join(column_names)}")
                    except Exception as e:
                        self.logger.warning(f"Failed to create sort index on {table_name_upper}: {e}")

            cluster_columns = table_tuning.get_columns_by_type(TuningType.CLUSTERING)
            if cluster_columns:
                sorted_cols = sorted(cluster_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]

                if self.index_ddl_unsupported_reason is not None:
                    self._drop_unsupported_index_intent("clustering", table_name_upper)
                else:
                    index_sql = _duckdb_cluster_index_sql(
                        self.resolve_physical_table(table_name, connection),
                        [self.resolve_physical_column(table_name, name, connection) for name in column_names],
                    )

                    try:
                        connection.execute(index_sql)
                        self.logger.info(f"Created cluster index on {table_name_upper}: {', '.join(column_names)}")
                    except Exception as e:
                        self.logger.warning(f"Failed to create cluster index on {table_name_upper}: {e}")

            partition_columns = table_tuning.get_columns_by_type(TuningType.PARTITIONING)
            if partition_columns:
                sorted_cols = sorted(partition_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                self.logger.info(
                    f"Partitioning strategy for {table_name_upper}: {', '.join(column_names)} (handled at data loading level)"
                )
                _ledger = getattr(self, "_applied_tuning_ledger", None)
                if _ledger is not None:
                    _ledger.record_dropped(
                        f"partitioning:{table_name_upper}",
                        "DuckDB applies partitioning at data-loading time, not via DDL",
                    )

            distribution_columns = table_tuning.get_columns_by_type(TuningType.DISTRIBUTION)
            if distribution_columns:
                self.logger.warning(
                    f"Distribution tuning not applicable for single-node DuckDB on table: {table_name_upper}"
                )
                _ledger = getattr(self, "_applied_tuning_ledger", None)
                if _ledger is not None:
                    _ledger.record_dropped(
                        f"distribution:{table_name_upper}",
                        "Distribution tuning is not applicable for single-node DuckDB",
                    )

        except ImportError:
            self.logger.warning("Tuning interface not available - skipping tuning application")
        except Exception as e:
            raise ValueError(f"Failed to apply tunings to DuckDB table {table_name_upper}: {e}") from e

    def apply_unified_tuning(self, tuning_config, connection) -> None:
        from benchbox.core.tuning.applied_ledger import PHASE_DDL, recording_connection

        recording = recording_connection(connection, getattr(self, "_applied_tuning_ledger", None), PHASE_DDL)
        try:
            for table_name, table_tuning in tuning_config.table_tunings.items():
                self.logger.info(f"Applying unified tuning to table: {table_name}")
                self.apply_table_tunings(table_name, table_tuning, recording)

            self.apply_platform_optimizations(tuning_config, recording)

            self.logger.info("Constraint configuration applied during schema creation")

        except Exception as e:
            self.logger.error(f"Failed to apply unified tuning configuration: {e}")
            raise

    def apply_platform_optimizations(self, tuning_config, connection) -> None:
        try:
            from benchbox.core.tuning.interface import TuningType

            if not tuning_config.platform_optimizations:
                self.logger.info("No platform optimizations configured")
                return

            self.logger.info("Platform optimization validation completed for DuckDB")

            unsupported_types = {
                TuningType.Z_ORDERING,
                TuningType.AUTO_OPTIMIZE,
                TuningType.BLOOM_FILTERS,
                TuningType.AUTO_COMPACT,
                TuningType.MATERIALIZED_VIEWS,
            }

            for table_name, table_tuning in tuning_config.table_tunings.items():
                all_tuning_types = [
                    TuningType.PARTITIONING,
                    TuningType.CLUSTERING,
                    TuningType.DISTRIBUTION,
                    TuningType.SORTING,
                ]
                for tuning_type in all_tuning_types:
                    if tuning_type in unsupported_types:
                        columns = table_tuning.get_columns_by_type(tuning_type)
                        if columns:
                            self.logger.warning(
                                f"Tuning type {tuning_type.value} not supported on DuckDB for table {table_name}"
                            )

        except Exception as e:
            self.logger.error(f"Failed to apply platform optimizations: {e}")
            raise

    def apply_constraint_configuration(self, tuning_config, table_name: str, connection) -> None:
        try:
            if not tuning_config.primary_keys.enabled:
                self.logger.info(f"Primary keys disabled for table {table_name}")

            if not tuning_config.foreign_keys.enabled:
                self.logger.info(f"Foreign keys disabled for table {table_name}")

            if not tuning_config.unique_constraints.enabled:
                self.logger.info(f"Unique constraints disabled for table {table_name}")

            if not tuning_config.check_constraints.enabled:
                self.logger.info(f"Check constraints disabled for table {table_name}")

        except Exception as e:
            self.logger.error(f"Failed to apply constraint configuration for table {table_name}: {e}")
            raise

    def _get_existing_tables(self, connection) -> list[str]:
        try:
            result = connection.execute("SHOW TABLES").fetchall()
            return [row[0].lower() for row in result]
        except Exception as e:
            self.logger.debug(f"Failed to get existing tables: {e}")
            return []

    def validate_platform_capabilities(self, benchmark_type: str):
        errors = []
        warnings = []

        if self._duckdb_module is None:
            errors.append("DuckDB library not available - install with 'pip install duckdb'")
        else:
            try:
                version = self._duckdb_module.__version__
                if version.startswith(("0.8", "0.9")):
                    warnings.append(f"DuckDB version {version} is older - consider upgrading for better performance")
            except AttributeError:
                warnings.append("Could not determine DuckDB version")

        if hasattr(self, "memory_limit") and self.memory_limit:
            try:
                if isinstance(self.memory_limit, str):
                    if self.memory_limit.lower().endswith("gb"):
                        memory_gb = float(self.memory_limit[:-2])
                    elif self.memory_limit.lower().endswith("mb"):
                        memory_gb = float(self.memory_limit[:-2]) / 1024
                    else:
                        memory_gb = float(self.memory_limit) / (1024**3)
                else:
                    memory_gb = float(self.memory_limit) / (1024**3)

                if memory_gb < 1.0:
                    warnings.append(f"Memory limit ({self.memory_limit}) may be insufficient for larger scale factors")
            except (ValueError, TypeError):
                warnings.append(f"Could not parse memory limit: {self.memory_limit}")

        platform_info = {
            "platform": self.platform_name,
            "benchmark_type": benchmark_type,
            "dry_run_mode": self.dry_run_mode,
            "duckdb_available": self._duckdb_module is not None,
            "database_path": getattr(self, "database_path", None),
            "memory_limit": getattr(self, "memory_limit", None),
            "thread_limit": getattr(self, "thread_limit", None),
        }

        if self._duckdb_module:
            platform_info["duckdb_version"] = getattr(self._duckdb_module, "__version__", "unknown")

        try:
            from benchbox.core.validation import ValidationResult

            return ValidationResult(
                is_valid=len(errors) == 0,
                errors=errors,
                warnings=warnings,
                details=platform_info,
            )
        except ImportError:
            return None

    def validate_connection_health(self, connection: Any):
        errors = []
        warnings = []
        connection_info = {}

        try:
            result = connection.execute("SELECT 1 as test_value").fetchone()
            if result[0] != 1:
                errors.append("Basic query execution test failed")
            else:
                connection_info["basic_query_test"] = "passed"

            try:
                memory_result = connection.execute("PRAGMA memory_limit").fetchone()
                if memory_result:
                    connection_info["memory_limit_setting"] = memory_result[0]
            except Exception:
                warnings.append("Could not query memory limit setting")

            try:
                threads_result = connection.execute("PRAGMA threads").fetchone()
                if threads_result:
                    connection_info["threads_setting"] = threads_result[0]
            except Exception:
                warnings.append("Could not query threads setting")

        except Exception as e:
            errors.append(f"Connection health check failed: {str(e)}")

        try:
            from benchbox.core.validation import ValidationResult

            return ValidationResult(
                is_valid=len(errors) == 0,
                errors=errors,
                warnings=warnings,
                details={
                    "platform": self.platform_name,
                    "connection_type": type(connection).__name__,
                    **connection_info,
                },
            )
        except ImportError:
            return None
