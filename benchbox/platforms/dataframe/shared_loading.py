from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Iterable, Iterator, Protocol, cast, runtime_checkable

from benchbox.core.dataframe.csv_dialect import (
    dialect_preserves_empty_strings as dialect_preserves_empty_strings,
)
from benchbox.core.dataframe.schema_utils import (
    column_name,
    column_sql_type,
    get_benchmark_schema_columns,
    iter_schema_columns,
)

if TYPE_CHECKING:
    from benchbox.platforms.base.data_loading import CsvDialect


@dataclass(frozen=True)
class DirectFileSources:
    entries: dict[Path, tuple[str, dict[str, Any]]]

    def csv_dialects(self, table_name: str, benchmark: Any, supported: frozenset[str]) -> dict[Path, CsvDialect]:
        from benchbox.core.dataframe.data_loader import DataFrameDataLoader

        dialects: dict[Path, CsvDialect] = {}
        for path, (format_type, entry) in self.entries.items():
            if format_type == "parquet":
                continue
            dialect = DataFrameDataLoader._resolve_source_dialect(
                benchmark, table_name, path, format_type, entry.get("metadata")
            )
            unsupported = (
                ("csv_quote", dialect.quote not in (None, '"')),
                ("csv_encoding", dialect.encoding.lower().replace("_", "-") not in ("utf-8", "utf8")),
                ("csv_normalize_booleans", dialect.normalize_booleans),
                ("csv_null_marker", bool(dialect.null_marker)),
            )
            if fields := ", ".join(name for name, active in unsupported if active and name not in supported):
                raise ValueError(
                    f"{path}: Direct DataFrame loading does not support {fields}; use Parquet preparation."
                )
            dialects[path] = dialect
        return dialects


@runtime_checkable
class LoadableAdapter(Protocol):
    platform_name: str
    table_mode: str
    platform_config: dict[str, Any]

    def load_table(
        self,
        ctx: Any,
        table_name: str,
        files: list[Path],
        column_names: list[str] | None = None,
        *,
        format_hint: str | None = None,
    ) -> int: ...
    def _log_verbose(self, msg: str) -> None: ...


def resolve_dataframe_csv_dialect(
    *,
    data_source: Any | None,
    table_name: str,
    first_file: Path,
    benchmark: Any | None,
    format_type: str,
    default_has_header: bool,
) -> tuple[str | None, bool]:
    if isinstance(data_source, DirectFileSources):
        data_source = None

    if data_source is not None:
        from benchbox.platforms.base.data_loading import NO_BENCHMARK, resolve_csv_dialect

        bm = benchmark if benchmark is not None else NO_BENCHMARK
        dialect = resolve_csv_dialect(data_source, table_name, first_file, bm)
        return dialect.null_marker, dialect.has_header

    if benchmark is not None:
        from benchbox.platforms.base.data_loading import DataSource, resolve_csv_dialect

        dialect = resolve_csv_dialect(
            DataSource(source_type="benchmark_instance", tables={}),
            table_name,
            first_file,
            benchmark,
        )
        return dialect.null_marker, dialect.has_header

    return ("" if format_type == "tbl" else None), default_has_header


def csv_column_names(names: list[str] | None, file_dialects: dict[Path, CsvDialect] | None) -> list[str] | None:
    if not file_dialects or all(dialect.has_header for dialect in file_dialects.values()):
        return names

    from benchbox.utils.compression import CompressionManager

    manager = None
    for path, dialect in file_dialects.items():
        if not dialect.has_header:
            continue
        if manager is None:
            manager = CompressionManager()
        compressor = manager.get_compressor(manager.detect_compression(path) or "none")
        with (
            compressor.open_for_read(path, mode="rb") as stream,
            io.TextIOWrapper(cast(BinaryIO, stream), encoding=dialect.encoding, newline="") as text,
        ):
            quote = '"' if dialect.quote is None else dialect.quote or None
            reader = csv.reader(text, delimiter=dialect.delimiter, quotechar=quote)
            header = next((row for row in reader if row), None)
        if header is None:
            continue
        if names is None:
            names = header
        elif header != names:
            raise ValueError(f"{path}: Inconsistent CSV header in mixed-header shards: expected {names}, got {header}")
    return names


def csv_file_options(
    paths: list[Path],
    delimiter: str,
    has_header: bool,
    null_marker: str | None,
    file_headers: Mapping[str, bool] | None,
    file_dialects: dict[Path, CsvDialect] | None,
) -> Iterator[tuple[Path, str, bool, str | None, dict[str, Any]]]:
    for path in paths:
        if file_dialects and (dialect := file_dialects.get(path)):
            options = {}
            if dialect.quote not in (None, '"'):
                options["quote"] = dialect.quote
            if dialect.encoding.lower().replace("_", "-") not in ("utf-8", "utf8"):
                options["encoding"] = dialect.encoding
            yield path, dialect.delimiter, dialect.has_header, dialect.null_marker, options
        else:
            header = file_headers.get(path.name, has_header) if file_headers else has_header
            yield path, delimiter, header, null_marker, {}


def csv_null_options(null_marker: str | None) -> dict[str, Any]:
    return {"keep_default_na": False, "na_values": [""] if not null_marker else ["", null_marker]}


def declared_load_columns(benchmark: Any | None, table_name: str) -> list[str] | None:
    provider = getattr(benchmark, "get_dataframe_load_columns", None)
    if not callable(provider):
        return None
    return provider(table_name.lower())


def _declared_column_types(
    benchmark: Any | None,
    table_name: str,
    column_names: list[str] | None,
) -> dict[str, str]:
    if benchmark is None or not column_names:
        return {}

    try:
        schema = get_benchmark_schema_columns(benchmark)
    except Exception:
        return {}

    table_schema = schema.get(table_name.lower()) or schema.get(table_name)
    if not table_schema:
        return {}

    types_by_name: dict[str, str] = {}
    columns = list(table_schema) if isinstance(table_schema, (list, tuple)) else iter_schema_columns(table_schema)
    for column in columns:
        name = column_name(column)
        if name:
            types_by_name[name.lower()] = column_sql_type(column, default="")
    return {name: sql_type for name in column_names if (sql_type := types_by_name.get(name.lower()))}


def declared_string_columns(
    benchmark: Any | None,
    table_name: str,
    column_names: list[str] | None,
) -> list[str]:
    from benchbox.core.dataframe.data_loader import SchemaMapper

    return [
        name
        for name, sql_type in _declared_column_types(benchmark, table_name, column_names).items()
        if SchemaMapper.sql_type_to_pyarrow(sql_type) == "string"
    ]


def declared_temporal_columns(
    benchmark: Any | None,
    table_name: str,
    column_names: list[str] | None,
) -> dict[str, str]:
    from benchbox.core.dataframe.data_loader import SchemaMapper

    temporal_columns: dict[str, str] = {}
    for name, sql_type in _declared_column_types(benchmark, table_name, column_names).items():
        normalized_type = SchemaMapper.sql_type_to_pyarrow(sql_type)
        if normalized_type in {"date32", "timestamp[us]"}:
            temporal_columns[name] = normalized_type
    return temporal_columns


def resolve_empty_string_restore_columns(
    string_columns: list[str] | None,
    null_marker: str | None,
    available_columns: Iterable[str],
) -> list[str]:
    if not dialect_preserves_empty_strings(null_marker) or not string_columns:
        return []
    available = set(available_columns)
    return [column for column in string_columns if column in available]


def coerce_empty_string_columns(
    df: Any,
    string_columns: list[str] | None,
    null_marker: str | None,
) -> Any:
    for column in resolve_empty_string_restore_columns(string_columns, null_marker, df.columns):
        df[column] = df[column].fillna("")
    return df


def load_tables_from_data_source_impl(
    adapter: LoadableAdapter,
    ctx: Any,
    data_dir: Path,
    schema_info: dict[str, Any] | None = None,
) -> dict[str, int]:
    from benchbox.platforms.base.data_loading import DataSource, DataSourceResolver

    resolver = DataSourceResolver(
        platform_name=adapter.platform_name,
        table_mode=adapter.table_mode,
        platform_config=adapter.platform_config,
        requested_format=getattr(adapter, "requested_table_format", None),
    )

    class MinimalBenchmark:
        tables: dict = {}

    benchmark = MinimalBenchmark()
    data_source = resolver.resolve(benchmark, data_dir)

    if not data_source or not data_source.tables:
        raise ValueError(f"No data files found in {data_dir}")

    table_stats: dict[str, int] = {}
    for table_name, file_paths in data_source.tables.items():
        valid_files = [Path(f) if not isinstance(f, Path) else f for f in file_paths]
        valid_files = [f for f in valid_files if f.exists()]

        if not valid_files:
            adapter._log_verbose(f"Skipping {table_name} - no valid data files")
            continue

        column_names = None
        if schema_info and table_name.lower() in schema_info:
            columns = iter_schema_columns(schema_info[table_name.lower()])
            column_names = [name for column in columns if (name := column_name(column))]

        table_formats = getattr(data_source, "table_formats", {}) or {}
        format_hint = table_formats.get(table_name) or table_formats.get(table_name.lower())
        typed_ds = data_source if isinstance(data_source, DataSource) else None
        row_count = adapter.load_table(
            ctx,
            table_name.lower(),
            valid_files,
            column_names,
            format_hint=format_hint,
            data_source=typed_ds,
        )
        table_stats[table_name.lower()] = row_count

    return table_stats
