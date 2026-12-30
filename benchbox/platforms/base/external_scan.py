from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

from benchbox.core.dataframe.schema_utils import extract_schema_columns, get_benchmark_schema_columns
from benchbox.platforms.base.data_loading import (
    DUCKDB_NO_NULL_CONVERSION_SENTINEL,
    NO_BENCHMARK,
    DataSource,
    DataSourceResolver,
    escape_sql_string_literal,
    resolve_csv_dialect,
)
from benchbox.utils.duckdb_paths import duckdb_csv_source, duckdb_path_list, duckdb_path_literal
from benchbox.utils.hive_paths import hive_parquet_select, hive_partition_keys
from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file


class ExternalScan(NamedTuple):
    expression: str
    format: str
    extension: str | None


def resolve_external_data_source(benchmark: Any, data_dir: Path, *, platform_name: str, adapter: Any = None) -> Any:
    return DataSourceResolver(
        platform_name=platform_name,
        table_mode=getattr(adapter, "table_mode", "native") if adapter else "native",
        platform_config=getattr(adapter, "config", None) if adapter else None,
        requested_format=getattr(adapter, "requested_table_format", None) if adapter else None,
    ).resolve(benchmark, data_dir)


def is_ducklake_dir(path: Path) -> bool:
    return (path / "metadata.ducklake").exists()


def delta_scan_expression(source_paths: list[Path]) -> str | None:
    if len(source_paths) != 1 or not source_paths[0].is_dir() or not (source_paths[0] / "_delta_log").is_dir():
        return None
    return f"delta_scan('{escape_sql_string_literal(str(source_paths[0]))}')"


def iceberg_scan_expression(source_paths: list[Path]) -> str | None:
    if len(source_paths) != 1 or not source_paths[0].is_dir() or not (source_paths[0] / "metadata").is_dir():
        return None
    target = resolve_iceberg_metadata_file(source_paths[0]) or source_paths[0]
    return f"iceberg_scan('{escape_sql_string_literal(str(target))}')"


def parquet_scan_expression(source_paths: list[Path]) -> str | None:
    from benchbox.utils.file_format import detect_data_format

    parquet_paths: list[Path] = []
    for path in source_paths:
        if path.is_dir():
            parquet_paths.extend(sorted(path.glob("*.parquet")))
        elif detect_data_format(path) == "parquet":
            parquet_paths.append(path)
    if not parquet_paths:
        return None

    source = duckdb_path_literal(parquet_paths[0]) if len(parquet_paths) == 1 else duckdb_path_list(parquet_paths)
    return f"read_parquet({source}, hive_partitioning=false)"


def text_scan(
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
        build_csv_scan_expression(
            text_paths,
            column_names,
            data_source=data_source,
            table_name=table_name,
            benchmark=benchmark,
        ),
        detected_fmt,
    )


def _hive_scan_expression(source_paths: list[Path], table_name: str | None, benchmark: Any | None) -> str | None:
    from benchbox.utils.file_format import detect_data_format

    if detect_data_format(source_paths[0]) != "parquet" or not hive_partition_keys(source_paths[0]):
        return None
    schemas = {name.casefold(): columns for name, columns in get_benchmark_schema_columns(benchmark).items()}
    columns = {column["name"]: column["type"] for column in schemas.get((table_name or "").casefold(), [])}
    select = hive_parquet_select(source_paths, columns)
    if select is None and columns == {}:
        raise ValueError(f"No declared schema for Hive-partitioned Parquet table {table_name!r}")
    return f"({select})" if select else None


def detect_external_scan(
    source_paths: list[Path],
    *,
    column_names: list[str] | None = None,
    data_source: Any | None = None,
    table_name: str | None = None,
    benchmark: Any | None = None,
) -> ExternalScan | None:
    delta = delta_scan_expression(source_paths)
    if delta:
        return ExternalScan(delta, "delta", "delta")

    iceberg = iceberg_scan_expression(source_paths)
    if iceberg:
        return ExternalScan(iceberg, "iceberg", "iceberg")

    partitioned = _hive_scan_expression(source_paths, table_name, benchmark)
    if partitioned:
        return ExternalScan(partitioned, "parquet", None)

    parquet = parquet_scan_expression(source_paths)
    if parquet:
        return ExternalScan(parquet, "parquet", None)

    text = text_scan(source_paths, column_names, data_source=data_source, table_name=table_name, benchmark=benchmark)
    if text:
        return ExternalScan(text[0], text[1], None)
    return None


def build_csv_scan_expression(
    text_paths: list[Path],
    column_names: list[str] | None,
    *,
    data_source: Any | None = None,
    table_name: str | None = None,
    benchmark: Any | None = None,
) -> str:
    from benchbox.core.manifest.file_headers import partition_files_by_header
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
            build_csv_scan_expression(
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
    path_expr = duckdb_csv_source(text_paths)

    decimal_types = _declared_decimal_types(benchmark, table_name or text_paths[0].stem, column_names)
    csv_params = [
        f"delim='{escape_sql_string_literal(delimiter)}'",
        f"header={str(dialect.has_header).lower()}",
        f"ignore_errors={str(not decimal_types).lower()}",
        "hive_partitioning=false",
    ]
    if decimal_types:
        types_param = ", ".join(
            f"'{escape_sql_string_literal(name)}': '{sql_type}'" for name, sql_type in decimal_types.items()
        )
        csv_params.append(f"types={{{types_param}}}")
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


def _benchmark_table_columns(benchmark: Any, table_name: str) -> list[dict[str, str]] | None:
    for source in (getattr(benchmark, "_impl", None), benchmark):
        if hasattr(source, "get_schema"):
            schema = extract_schema_columns(source.get_schema())
            if schema:
                return schema.get(table_name.lower())
    return None


def _declared_decimal_types(benchmark: Any, table_name: str, column_names: list[str] | None) -> dict[str, str]:
    if not column_names:
        return {}
    return {
        column["name"]: column["type"]
        for column in _benchmark_table_columns(benchmark, table_name) or ()
        if column["name"] in column_names and column["type"].upper().startswith(("DECIMAL", "NUMERIC"))
    }


def get_benchmark_column_names(benchmark: Any, table_name: str) -> list[str] | None:
    columns = _benchmark_table_columns(benchmark, table_name)
    return [column["name"] for column in columns] if columns else None
