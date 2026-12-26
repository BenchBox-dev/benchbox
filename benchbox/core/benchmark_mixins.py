# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import csv
import logging
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any, Optional, Union

from benchbox.core.connection import DatabaseConnection
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.duckdb_paths import duckdb_csv_source
from benchbox.utils.file_format import get_data_extension

_NO_NULL_SENTINEL = "<<benchbox-no-null>>"


def duckdb_insert_from_csv(
    connection: Any,
    table_name: str,
    file_path: Any,
    num_columns: int,
    *,
    delimiter: str = "|",
    skip_header: bool = False,
    null_if_empty: bool | list[bool] = False,
    trailing_delimiter: bool = False,
    skip_malformed: bool = True,
) -> int | None:
    try:
        import duckdb
    except ImportError:
        return None
    if not isinstance(connection, duckdb.DuckDBPyConnection):
        return None

    flags = null_if_empty if isinstance(null_if_empty, list) else [null_if_empty] * num_columns
    read_columns = num_columns + 1 if trailing_delimiter else num_columns
    columns = ", ".join(f"'c{i}': 'VARCHAR'" for i in range(read_columns))
    select = ", ".join(f"NULLIF(c{i}, '')" if flags[i] else f"c{i}" for i in range(num_columns))
    source = duckdb_csv_source([file_path])
    delim = delimiter.replace("'", "''")
    sql = (
        f"INSERT INTO {table_name} SELECT {select} FROM read_csv({source}, delim='{delim}', "
        f"header={str(skip_header).lower()}, columns={{{columns}}}, auto_detect=false, "
        f"nullstr='{_NO_NULL_SENTINEL}', quote='\"', escape='\"', hive_partitioning=false, "
        f"null_padding={str(trailing_delimiter).lower()}, ignore_errors={str(skip_malformed).lower()})"
    )
    row = connection.execute(sql).fetchone()
    return int(row[0]) if row else 0


def table_data_files(table_name: str, source: Any) -> list[Path]:
    paths = [Path(path) for path in (source if isinstance(source, list) else [source])]
    missing = [path for path in paths if not path.exists()]
    if missing and len(missing) < len(paths):
        raise FileNotFoundError(f"Table '{table_name}' is missing data file {missing[0]}")
    return [] if missing else paths


def _table_file_format(path: Path) -> str:
    if path.is_dir():
        if (path / "_delta_log").is_dir():
            return "delta"
        return "iceberg" if (path / "metadata").is_dir() else "directory"
    extension = get_data_extension(path)
    if extension in (".tbl", ".csv", ".dat"):
        return "delimited"
    return (extension or path.suffix).lstrip(".") or "unknown"


def require_table_format(table_name: str, files: list[Path], accepted: set[str]) -> str:
    formats = {_table_file_format(path) for path in files}
    if len(formats) != 1 or not formats <= accepted:
        raise ValueError(
            f"Cannot load table '{table_name}' from {', '.join(sorted(formats))} data with this connection "
            f"(supported here: {', '.join(sorted(accepted))}). Load it with the benchbox command line instead."
        )
    return formats.pop()


def _native_connection(connection: Any) -> Any:
    return connection.connection if isinstance(connection, DatabaseConnection) else connection


def _is_duckdb(connection: Any) -> bool:
    try:
        import duckdb
    except ImportError:
        return False
    return isinstance(connection, duckdb.DuckDBPyConnection)


def reads_duckdb_path_patterns(connection: Any) -> bool:
    adapter = getattr(connection, "platform_adapter", None)
    if adapter is not None:
        return adapter.reads_duckdb_path_patterns
    return _is_duckdb(_native_connection(connection))


def plan_table_loads(
    connection: Any, sources: Mapping[str, Any], table_names: Iterable[str]
) -> dict[str, tuple[str, list[Path]]]:
    accepted = {"delimited", "parquet"} if _is_duckdb(_native_connection(connection)) else {"delimited"}

    plan: dict[str, tuple[str, list[Path]]] = {}
    for table_name in table_names:
        if table_name not in sources:
            continue
        files = table_data_files(table_name, sources[table_name])
        file_format = require_table_format(table_name, files, accepted) if files else "delimited"
        plan[table_name] = (file_format, files)
    return plan


def open_delimited(path: Path) -> AbstractContextManager[Any]:
    from benchbox.platforms.base.data_loading import FileFormatRegistry

    return FileFormatRegistry.get_compression_handler(path).open(path, newline="")


def require_rows_loaded(table_name: str, path: Path, rows: int, *, skip_header: bool = False) -> int:
    if rows:
        return rows
    with open_delimited(path) as handle:
        if skip_header:
            next(handle, None)
        if any(line.strip() for line in handle):
            raise ValueError(f"Loaded 0 rows into table '{table_name}' from non-empty delimited file {path}")
    return rows


def load_planned_table(
    connection: Any,
    benchmark: Any,
    table_name: str,
    file_format: str,
    files: list[Path],
    load_delimited: Callable[[Path], int],
    *,
    skip_header: bool = False,
) -> int:
    if file_format != "parquet":
        return sum(
            require_rows_loaded(table_name, path, load_delimited(path), skip_header=skip_header) for path in files
        )

    from benchbox.platforms.base.data_loading import DuckDBParquetHandler

    return DuckDBParquetHandler(None).load_table_bulk(
        table_name, files, _native_connection(connection), benchmark, logging.getLogger(__name__)
    )


def order_available_tables(full_order: list[str], available_tables: list[str]) -> list[str]:
    available = set(available_tables)
    ordered = [table for table in full_order if table in available]
    placed = set(ordered)
    return ordered + [table for table in available_tables if table not in placed]


class DataGenerationMixin:
    tables: dict[str, Any]
    data_generator: Any

    def _get_table_schema(self) -> dict[str, Any]:
        raise NotImplementedError

    def _get_data_loading_batch_size(self) -> int | None:
        return None

    def generate_data(self, tables: Optional[list[str]] = None, output_format: str = "csv") -> dict[str, Any]:
        if output_format != "csv":
            raise ValueError(f"Unsupported output format: {output_format}")

        table_schema = self._get_table_schema()

        if tables is None:
            tables = list(table_schema.keys())

        invalid_tables = set(tables) - set(table_schema.keys())
        if invalid_tables:
            raise ValueError(f"Invalid table names: {invalid_tables}")

        self.tables = self.data_generator.generate_data(tables)
        return self.tables

    def load_data_to_database(self, connection: Any, tables: Optional[list[str]] = None) -> None:
        if not self.tables:
            raise ValueError("No data generated. Call generate_data() first.")

        if tables is None:
            tables = list(self.tables.keys())

        table_schema = self._get_table_schema()
        plan = plan_table_loads(connection, self.tables, [name for name in tables if name in table_schema])
        for table_name, (_, files) in plan.items():
            if not files:
                raise FileNotFoundError(f"Data file for table '{table_name}' does not exist: {self.tables[table_name]}")

        self._execute_schema_sql(connection)

        batch_size = self._get_data_loading_batch_size()

        for table_name, (file_format, files) in plan.items():
            load_delimited = partial(
                self._load_single_file,
                connection,
                table_name,
                table_def=table_schema[table_name],
                batch_size=batch_size,
            )
            load_planned_table(connection, self, table_name, file_format, files, load_delimited)

        if hasattr(connection, "commit"):
            connection.commit()

    def _execute_schema_sql(self, connection: Any) -> None:
        schema_sql = self.get_create_tables_sql()
        if hasattr(connection, "executescript"):
            connection.executescript(schema_sql)
        else:
            cursor = connection.cursor()
            for statement in schema_sql.split(";"):
                if statement.strip():
                    cursor.execute(statement)

    def _load_single_file(
        self, connection: Any, table_name: str, file_path: Path, *, table_def: dict, batch_size: int | None
    ) -> int:
        columns = [col["name"] for col in table_def["columns"]]

        copied = duckdb_insert_from_csv(connection, table_name, file_path, len(columns), skip_malformed=False)
        if copied is not None:
            return copied

        placeholders = ",".join(["?" for _ in columns])
        insert_sql = f"INSERT INTO {table_name} VALUES ({placeholders})"
        rows_loaded = 0

        with open_delimited(file_path) as handle:
            reader = csv.reader(handle, delimiter="|")

            if hasattr(connection, "executemany"):
                while batch := list(islice(reader, batch_size)):
                    connection.executemany(insert_sql, batch)
                    rows_loaded += len(batch)
            else:
                cursor = connection.cursor()
                for row in reader:
                    cursor.execute(insert_sql, row)
                    rows_loaded += 1

        return rows_loaded


class QueryCategoryFacadeMixin:
    _impl: Any

    def get_queries_by_category(self, category: str) -> dict[str, str]:
        return self._impl.get_queries_by_category(category)

    def get_query_categories(self) -> list[str]:
        return self._impl.get_query_categories()


class OperationCategoryFacadeMixin:
    _impl: Any

    def get_operations_by_category(self, category: str) -> dict[str, Any]:
        return self._impl.get_operations_by_category(category)

    def get_operation_categories(self) -> list[str]:
        return self._impl.get_operation_categories()


class QueryFacadeMixin:
    _impl: Any

    def get_queries(self, dialect: Optional[str] = None) -> dict[str, str]:
        return self._impl.get_queries(dialect=dialect)

    def get_query(
        self,
        query_id: Union[int, str],
        *,
        params: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        if params is None:
            return self._impl.get_query(query_id, **kwargs)
        return self._impl.get_query(query_id, params=params, **kwargs)


class CursorValidationQueryExecutionMixin:
    _REQUIRED_METHODS = ("_validate_row_count_and_log", "_build_query_result_with_validation")

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.__name__.endswith(("Mixin", "Base")):
            return
        for method_name in CursorValidationQueryExecutionMixin._REQUIRED_METHODS:
            providers = [
                c
                for c in cls.__mro__
                if c not in (cls, CursorValidationQueryExecutionMixin, object) and method_name in c.__dict__
            ]
            if not providers:
                raise TypeError(
                    f"{cls.__name__} uses CursorValidationQueryExecutionMixin but does not "
                    f"inherit a concrete implementation of {method_name}(). "
                    f"Ensure a parent class (e.g. PlatformAdapter) provides it."
                )

    def _build_query_stats(
        self,
        execution_time: float,
        *,
        connection: Any = None,
        query_id: str | None = None,
    ) -> dict[str, Any]:
        return {"execution_time_seconds": execution_time}

    def _format_query_error(self, exc: BaseException) -> str:
        return str(exc) or repr(exc) or type(exc).__name__

    def _attach_query_stats(self, result_dict: dict[str, Any], query_stats: dict[str, Any]) -> None:
        result_dict["query_statistics"] = query_stats
        result_dict["resource_usage"] = query_stats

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
        start_time = mono_time()
        cursor = connection.cursor()

        try:
            cursor.execute(query)
            result = cursor.fetchall()

            execution_time = elapsed_seconds(start_time)
            actual_row_count = len(result) if result else 0
            query_stats = self._build_query_stats(
                execution_time,
                connection=connection,
                query_id=query_id,
            )

            validation_result = None
            if validate_row_count and benchmark_type:
                validation_result = self._validate_row_count_and_log(
                    benchmark_type, query_id, actual_row_count, scale_factor, stream_id
                )

            result_dict = self._build_query_result_with_validation(
                query_id=query_id,
                execution_time=execution_time,
                actual_row_count=actual_row_count,
                first_row=result[0] if result else None,
                validation_result=validation_result,
                materialized_rows=result,
            )
            self._attach_query_stats(result_dict, query_stats)
            return result_dict

        except Exception as e:
            execution_time = elapsed_seconds(start_time)
            return {
                "query_id": query_id,
                "status": "FAILED",
                "execution_time_seconds": execution_time,
                "rows_returned": 0,
                "error": self._format_query_error(e),
                "error_type": type(e).__name__,
            }
        finally:
            cursor.close()
