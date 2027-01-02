from __future__ import annotations

import bz2
import csv
import gzip
import lzma
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Protocol, runtime_checkable

if TYPE_CHECKING:
    import pyarrow as pa

from benchbox.core.dataframe.csv_dialect import (
    dialect_preserves_empty_strings as dialect_preserves_empty_strings,
)
from benchbox.core.dataframe.schema_utils import (
    column_name,
    column_sql_type,
    get_benchmark_schema_columns,
    iter_schema_columns,
)
from benchbox.utils.file_format import detect_compression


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
        data_source: Any | None = None,
        benchmark: Any | None = None,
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


def declared_table_types(benchmark: Any | None, table_name: str) -> dict[str, str]:
    schemas = {name.casefold(): columns for name, columns in get_benchmark_schema_columns(benchmark).items()}
    return {column["name"]: column["type"] for column in schemas.get(table_name.casefold(), [])}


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


def declared_arrow_types(
    benchmark: Any | None,
    table_name: str,
    column_names: list[str] | None,
) -> dict[str, pa.DataType]:
    import pyarrow as pa

    from benchbox.utils.format_converters.base import ArrowTypeMapper

    arrow_types: dict[str, pa.DataType] = {}
    for name, sql_type in _declared_column_types(benchmark, table_name, column_names).items():
        arrow_type = ArrowTypeMapper.map_sql_type_to_arrow(sql_type)
        if pa.types.is_floating(arrow_type):
            arrow_type = pa.float64()
        if not (pa.types.is_string(arrow_type) or pa.types.is_boolean(arrow_type)):
            arrow_types[name] = arrow_type
    return arrow_types


def decimal_arrow_types(column_types: Mapping[str, pa.DataType]) -> dict[str, pa.Decimal128Type]:
    import pyarrow as pa

    return {name: kind for name, kind in column_types.items() if pa.types.is_decimal(kind)}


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


def delimited_width(path: Path, delimiter: str) -> int | None:
    import zstandard

    openers = {None: open, "gzip": gzip.open, "bzip2": bz2.open, "xz": lzma.open, "zstd": zstandard.open}
    opener = openers.get(detect_compression(path))
    if opener is None:
        return None
    try:
        with opener(path, "rt", encoding="utf-8-sig", errors="replace", newline="") as handle:
            return next((len(record) for record in csv.reader(handle, delimiter=delimiter) if record), 0)
    except csv.Error:
        return None


def decimal_text_pattern(scale: int) -> str:
    fraction = rf"[0-9]{{0,{scale}}}0*"
    nonempty_fraction = rf"[0-9]{{1,{scale}}}0*" if scale else "0+"
    return rf"^\s*[+-]?(?:[0-9]+(?:\.{fraction})?|\.{nonempty_fraction})\s*\z"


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

        def get_schema(self) -> dict[str, Any]:
            return schema_info or {}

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
            benchmark=benchmark if schema_info else None,
        )
        table_stats[table_name.lower()] = row_count

    return table_stats
