from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from benchbox.core.execution_variant import FLOAT_MONEY, MONEY_TYPE_KEY, NO_MONEY, UNKNOWN_MONEY
from benchbox.core.results.corpus_rule import normalize_benchmark_id
from benchbox.core.results.execution_variant import MONEY_BENCHMARKS
from benchbox.core.tuning.metadata import is_spark_session
from benchbox.utils.file_format import (
    DATA_FORMAT_EXTENSIONS,
    detect_compression,
    detect_data_format,
    strip_compression_suffix,
)

logger = logging.getLogger(__name__)

_DECLARED_DECIMAL = re.compile(r"(?:DECIMAL|NUMERIC|MONEY)\b", re.I)
_UNDECLARED_MONEY_COLUMNS = {
    "ssb": {"lineorder": ("lo_extendedprice", "lo_ordtotalprice", "lo_revenue", "lo_supplycost")},
}
_MIXED_STORAGE = "mixed"
_DATA_SUFFIXES = DATA_FORMAT_EXTENSIONS | {".txt", ".tsv", ".psv"}


def money_columns(benchmark: Any, benchmark_id: str) -> dict[str, list[str]]:
    from benchbox.core.dataframe.schema_utils import get_benchmark_schema_columns

    undeclared = _UNDECLARED_MONEY_COLUMNS.get(normalize_benchmark_id(benchmark_id) or "", {})
    found: dict[str, list[str]] = {}
    for table, columns in get_benchmark_schema_columns(benchmark).items():
        names = [
            column["name"]
            for column in columns
            if _DECLARED_DECIMAL.match(column["type"]) or column["name"].lower() in undeclared.get(table, ())
        ]
        if names:
            found[table] = names
    return found


def _money_type(kinds: Iterable[str | None]) -> str:
    seen = set(kinds) or {None}
    if FLOAT_MONEY in seen:
        return FLOAT_MONEY
    if None in seen:
        return UNKNOWN_MONEY
    return "decimal" if "decimal" in seen else "integer"


def _kind_of_type(type_name: str) -> str | None:
    lowered = type_name.strip().lower()
    while lowered.startswith(("nullable(", "lowcardinality(")):
        lowered = lowered.split("(", 1)[1]
    if lowered.startswith(("decimal", "numeric", "number", "bignumeric", "money", "smallmoney")):
        return "decimal"
    if lowered.startswith(("float", "double", "real")):
        return FLOAT_MONEY
    if lowered.removeprefix("u").startswith(("int", "bigint", "smallint", "tinyint", "hugeint", "long")):
        return "integer"
    return None


def frame_column_types(frame: Any) -> dict[str, str]:
    collect_schema = getattr(frame, "collect_schema", None)
    if callable(collect_schema):
        return {name: str(dtype) for name, dtype in collect_schema().items()}
    dtypes = getattr(frame, "dtypes", None)
    if isinstance(dtypes, list):
        return dict(dtypes)
    if dtypes is not None:
        return {name: str(dtype) for name, dtype in dtypes.items()}
    schema = getattr(frame, "schema", None)
    if callable(schema):
        return {field.name: str(field.type) for field in schema()}
    return {}


def _money_without_columns(benchmark_id: str) -> str:
    return UNKNOWN_MONEY if normalize_benchmark_id(benchmark_id) in MONEY_BENCHMARKS else NO_MONEY


def _measured_money_type(benchmark: Any) -> str | None:
    measured = getattr(type(benchmark), "measured_money_type", None)
    return measured(benchmark) if callable(measured) else None


def dataframe_money_type(benchmark: Any, benchmark_id: str, ctx: Any) -> str:
    if (measured := _measured_money_type(benchmark)) is not None:
        return measured
    columns = money_columns(benchmark, benchmark_id)
    if not columns:
        return _money_without_columns(benchmark_id)
    kinds: list[str | None] = []
    loaded = {name.lower(): name for name in ctx.list_tables()}
    for table, names in columns.items():
        if table not in loaded:
            continue
        try:
            types = {
                name.lower(): dtype for name, dtype in frame_column_types(ctx.get_native_table(loaded[table])).items()
            }
        except Exception as error:
            logger.warning("Could not read the column types of %s: %s", table, error)
            types = {}
        kinds.extend(_kind_of_type(types.get(name.lower(), "")) for name in names)
    return _money_type(kinds)


def catalog_column_types(connection: Any, table: str) -> Iterable[tuple[str, str]]:
    if is_spark_session(connection):
        return ((field.name, field.dataType.simpleString()) for field in connection.table(table).schema.fields)
    return ()


def _in_transaction(connection: Any) -> bool:
    status = getattr(connection, "get_transaction_status", None)
    if callable(status):
        return status() != 0
    return getattr(connection, "in_transaction", True)


@contextmanager
def _confined_read(connection: Any) -> Iterator[None]:
    transaction = getattr(connection, "transaction", None)
    if callable(transaction):
        with transaction():
            yield
    elif getattr(connection, "autocommit", None) is False:
        if _in_transaction(connection):
            raise RuntimeError("The catalogue cannot be read without joining the caller's transaction")
        try:
            yield
        finally:
            if _in_transaction(connection):
                connection.rollback()
    else:
        yield


def sql_money_type(
    benchmark: Any,
    benchmark_id: str,
    connection: Any,
    tables: Iterable[str],
    column_types: Callable[[Any, str], Iterable[tuple[str, str]]],
    declared_decimal_kind: str | None = None,
) -> str:
    if (measured := _measured_money_type(benchmark)) is not None:
        return measured
    columns = money_columns(benchmark, benchmark_id)
    if not columns:
        return _money_without_columns(benchmark_id)
    kinds: list[str | None] = []
    loaded = {name.lower(): name for name in tables}
    for table, names in columns.items():
        if table not in loaded:
            continue
        found: dict[str, set[str | None]] = {}
        try:
            with _confined_read(connection):
                for column, type_name in column_types(connection, loaded[table]):
                    found.setdefault(str(column).lower(), set()).add(_kind_of_type(str(type_name)))
        except Exception as error:
            logger.warning("Could not read the money types of %s: %s", table, error)
            kinds.append(None)
        for name in names:
            seen = found.get(name.lower(), set())
            kind = next(iter(seen)) if len(seen) == 1 else None
            kinds.append(declared_decimal_kind or kind if kind == "decimal" else kind)
    return _money_type(kinds)


def _file_codec(path: Path, data_format: str) -> str | None:
    if data_format != "parquet":
        return detect_compression(path) or "none"
    import pyarrow.parquet as pq

    metadata = pq.ParquetFile(path).metadata
    if not metadata.num_row_groups:
        return None
    codec = metadata.row_group(0).column(0).compression.lower()
    return "none" if codec == "uncompressed" else codec


def _is_data_file(path: Path) -> bool:
    if path.name.startswith((".", "_")) or not path.is_file():
        return False
    name = strip_compression_suffix(path)
    if name.suffix[1:].isdecimal():
        name = strip_compression_suffix(name.with_suffix(""))
    return name.suffix.lower() in _DATA_SUFFIXES


def _data_files(path: Path) -> list[Path]:
    if not path.is_dir():
        return [path]
    return sorted(file for file in path.rglob("*") if _is_data_file(file))


def _is_iceberg_table(path: Path) -> bool:
    return path.is_dir() and any(path.glob("metadata/*.metadata.json"))


def _add_table_storage(sources: Iterable[Any], formats: set[str], codecs: set[str]) -> None:
    sampled = False
    for source in sources:
        path = Path(source)
        if path.is_dir() and (path / "_delta_log").is_dir():
            formats.add("delta")
            continue
        iceberg = _is_iceberg_table(path)
        if iceberg:
            formats.add("iceberg")
        for file in _data_files(path):
            data_format = detect_data_format(file)
            if not iceberg:
                formats.add(data_format)
            has_footer = data_format == "parquet"
            if has_footer and (sampled or len(codecs) > 1):
                continue
            if codec := _file_codec(file, data_format):
                codecs.add(codec)
                sampled = sampled or has_footer


def loaded_storage(data_paths: Mapping[str, Any]) -> dict[str, str]:
    formats: set[str] = set()
    codecs: set[str] = set()
    try:
        for entry in data_paths.values():
            _add_table_storage(entry if isinstance(entry, list) else [entry], formats, codecs)
    except (OSError, ValueError) as error:
        logger.warning("Could not read the format of the loaded data: %s", error)
        return {}
    record: dict[str, str] = {}
    for key, values in (("table_format", formats), ("table_format_compression", codecs)):
        if values:
            record[key] = next(iter(values)) if len(values) == 1 else _MIXED_STORAGE
    return record


def _single_value(values: set[str]) -> str | None:
    if len(values) > 1:
        return _MIXED_STORAGE
    return next(iter(values), None)


def file_layout(files: Iterable[Path]) -> dict[str, Any]:
    formats: set[str] = set()
    codecs: set[str] = set()
    writers: set[str] = set()
    decimal_types: set[str] = set()
    row_group_size: int | None = None
    for file in files:
        data_format = detect_data_format(file)
        formats.add(data_format)
        if data_format != "parquet":
            codecs.add(detect_compression(file) or "none")
            continue
        import pyarrow.parquet as pq

        metadata = pq.read_metadata(file)
        writers.add(metadata.created_by)
        for group_index in range(metadata.num_row_groups):
            group = metadata.row_group(group_index)
            row_group_size = max(row_group_size or 0, group.num_rows)
            for column_index in range(group.num_columns):
                codec = group.column(column_index).compression.lower()
                codecs.add("none" if codec == "uncompressed" else codec)
        for column_index in range(metadata.num_columns):
            column = metadata.schema.column(column_index)
            if column.logical_type.type == "DECIMAL":
                decimal_types.add(column.physical_type)
    return {
        "format": _single_value(formats),
        "codec": _single_value(codecs),
        "row_group_size": row_group_size,
        "writer": _single_value(writers),
        "decimal_type": _single_value(decimal_types),
    }


def queried_file_layout(data_paths: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    layouts: dict[str, dict[str, Any]] = {}
    try:
        for table, entry in data_paths.items():
            files: list[Path] = []
            iceberg = False
            for source in entry if isinstance(entry, list) else [entry]:
                path = Path(source)
                if path.is_dir() and (path / "_delta_log").is_dir():
                    break
                iceberg = iceberg or _is_iceberg_table(path)
                files.extend(_data_files(path))
            else:
                layouts[table.lower()] = file_layout(files) | ({"format": "iceberg"} if iceberg else {})
    except (OSError, ValueError) as error:
        logger.warning("Could not read the layout of the queried files: %s", error)
        return {}
    return layouts


def money_record(money_type: str) -> dict[str, str]:
    return {MONEY_TYPE_KEY: money_type}
