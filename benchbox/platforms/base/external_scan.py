from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

from benchbox.core.dataframe.schema_utils import get_benchmark_schema_columns
from benchbox.platforms.base.data_loading import (
    DUCKDB_NO_NULL_CONVERSION_SENTINEL,
    NO_BENCHMARK,
    DataSource,
    DataSourceResolver,
    escape_sql_string_literal,
    is_table_format_dir,
    normalize_table_paths,
    resolve_csv_dialect,
)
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


def external_table_sources_from_data_source(
    source: Any, *, platform_label: str, allow_ducklake: bool = False
) -> dict[str, list[Path]]:
    from benchbox.platforms.base.dataset_upload import refuse_ignored_sources

    if source is None:
        return {}

    table_sources: dict[str, list[Path]] = {}
    for table_name, raw_paths in source.tables.items():
        paths = normalize_table_paths(raw_paths)
        if not paths:
            raise ValueError(f"{platform_label} external table {table_name!r} has no source paths")
        for path in paths:
            if not path.exists():
                raise FileNotFoundError(f"{platform_label} external table {table_name!r} is missing source {path}")
            if len(paths) > 1 and is_table_format_dir(path):
                raise ValueError(f"{platform_label} external table {table_name!r} requires a single table root: {path}")
            if not allow_ducklake and is_ducklake_dir(path):
                raise ValueError(f"{platform_label} external table {table_name!r} cannot scan DuckLake table {path}")
        file_format = _scanned_format(paths[0])
        refuse_ignored_sources(table_name, file_format, [p for p in paths if _scanned_format(p) != file_format])
        table_sources[table_name] = paths

    return table_sources


def _scanned_format(path: Path) -> str:
    from benchbox.utils.file_format import detect_data_format

    file_format = "parquet" if path.is_dir() else detect_data_format(path)
    if file_format in ("tbl", "csv"):
        return "delimited text"
    return file_format if path.is_dir() or path.suffix.lower() == f".{file_format}" else path.name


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
        return f"read_parquet('{escaped[0]}', hive_partitioning=false)"
    path_array = "[" + ", ".join(f"'{p}'" for p in escaped) + "]"
    return f"read_parquet({path_array}, hive_partitioning=false)"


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
    if not all(path.suffix == ".parquet" for path in source_paths) or not hive_partition_keys(source_paths[0]):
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
    escaped_paths = [escape_sql_string_literal(str(p)) for p in text_paths]
    if len(escaped_paths) == 1:
        path_expr = f"'{escaped_paths[0]}'"
    else:
        path_expr = "[" + ", ".join(f"'{p}'" for p in escaped_paths) + "]"

    csv_params = [
        f"delim='{escape_sql_string_literal(delimiter)}'",
        f"header={str(dialect.has_header).lower()}",
        "ignore_errors=true",
        "hive_partitioning=false",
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


def get_benchmark_column_names(benchmark: Any, table_name: str) -> list[str] | None:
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
