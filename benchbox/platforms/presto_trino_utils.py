from __future__ import annotations

import datetime
import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.exceptions import ConfigurationError

if TYPE_CHECKING:
    from benchbox.platforms.base.data_loading import CsvDialect

_MAX_INSERT_TEXT_CHARS = 500_000
_MAX_INSERT_ROWS = 1000
_PARQUET_READ_ROWS = 1000
_BOOLEAN_TRUE = frozenset({"true", "t", "1"})
_BOOLEAN_FALSE = frozenset({"false", "f", "0"})
_STRUCTURED_BASE_TYPES = frozenset({"array", "map", "row", "json"})


def base_type(type_name: str) -> str:
    return type_name.strip().lower().split("(", 1)[0].strip()


def python_cell_to_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, datetime.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


def _jsonable(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return python_cell_to_text(value)


def _structured_cell(value: Any) -> Any:
    if not isinstance(value, str):
        return _jsonable(value)
    text = value.strip()
    if not text or text.lower() == "null":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def json_cell(value: Any, type_name: str, null_token: str | None, *, typed: bool = False) -> Any:
    if value is None:
        return None
    kind = base_type(type_name)
    if kind in _STRUCTURED_BASE_TYPES:
        return _structured_cell(value)
    text = value if isinstance(value, str) else python_cell_to_text(value)
    if kind in {"varchar", "char"}:
        if null_token is not None and text == null_token:
            return None
        limit = _varchar_limit(type_name)
        if limit is not None and len(text) > limit:
            raise ValueError(f"value of length {len(text)} does not fit {type_name}")
        return text
    if not typed:
        text = text.strip()
        if text == (null_token or "") or text.lower() == "null":
            return None
    if kind == "boolean":
        lowered = text.lower()
        if lowered in _BOOLEAN_TRUE:
            return "true"
        if lowered in _BOOLEAN_FALSE:
            return "false"
    return text


def _varchar_limit(type_name: str) -> int | None:
    match = re.search(r"\((\d+)\)", type_name)
    return int(match.group(1)) if match else None


def _carrier_type(type_name: str) -> str:
    return type_name if base_type(type_name) in _STRUCTURED_BASE_TYPES else "varchar"


def _column_expression(name: str, type_name: str) -> str:
    kind = base_type(type_name)
    if kind in _STRUCTURED_BASE_TYPES or (kind == "varchar" and _varchar_limit(type_name) is None):
        return name
    if kind == "varbinary":
        return f"from_hex({name})"
    return f"CAST({name} AS {type_name})"


def build_insert_sql(qualified_table: str, column_types: Sequence[str], rows_json: str) -> str:
    names = [f"c{index}" for index in range(len(column_types))]
    carrier = ", ".join(f"{name} {_carrier_type(kind)}" for name, kind in zip(names, column_types))
    projection = ", ".join(_column_expression(name, kind) for name, kind in zip(names, column_types))
    literal = rows_json.replace("'", "''")
    return (
        f"INSERT INTO {qualified_table} SELECT {projection} "
        f"FROM UNNEST(CAST(json_parse('{literal}') AS ARRAY(ROW({carrier})))) AS u({', '.join(names)})"
    )


def fetch_columns(cursor: Any, qualified_table: str) -> list[tuple[str, str]]:
    cursor.execute(f"DESCRIBE {qualified_table}")
    return [(str(row[0]), str(row[1])) for row in cursor.fetchall()]


def _run_insert(cursor: Any, sql: str) -> None:
    cursor.execute(sql)
    cursor.fetchall()


def _flush_inserts(cursor: Any, qualified_table: str, column_types: Sequence[str], row_jsons: list[str]) -> None:
    budget = _MAX_INSERT_TEXT_CHARS - len(build_insert_sql(qualified_table, column_types, ""))
    chunk: list[str] = []
    size = 0
    for row_json in row_jsons:
        cost = len(row_json) + 1
        if chunk and size + cost > budget:
            _run_insert(cursor, build_insert_sql(qualified_table, column_types, "[" + ",".join(chunk) + "]"))
            chunk = []
            size = 0
        chunk.append(row_json)
        size += cost
    if chunk:
        _run_insert(cursor, build_insert_sql(qualified_table, column_types, "[" + ",".join(chunk) + "]"))


def _iter_delimited_rows(
    file_path: Path, column_count: int, dialect: CsvDialect, delimiter: str
) -> Iterator[list[tuple[Any, ...]]]:
    from benchbox.platforms.base.data_loading import FileFormatRegistry, RowBatchProcessor

    compression_handler = FileFormatRegistry.get_compression_handler(file_path)
    processor = RowBatchProcessor(batch_size=_MAX_INSERT_ROWS)
    with compression_handler.open(
        file_path, newline="" if dialect.quote else None, encoding=dialect.encoding
    ) as file_handle:
        for batch, _ in processor.process_file(
            file_handle,
            delimiter,
            column_count,
            quote=dialect.quote,
            has_header=dialect.has_header,
        ):
            yield batch


def _iter_parquet_rows(file_path: Path, names: Sequence[str]) -> Iterator[list[list[Any]]]:
    import pyarrow.parquet as pq

    with pq.ParquetFile(file_path) as parquet_file:
        source = parquet_file.schema_arrow.names
        if len(source) != len(names):
            raise ValueError(f"{file_path.name} has {len(source)} columns; target table has {len(names)}")
        indices = _column_indices(source, names, file_path.name)
        for batch in parquet_file.iter_batches(batch_size=_PARQUET_READ_ROWS):
            yield from _batch_rows(batch, indices)


def default_dialect(file_path: Path) -> CsvDialect:
    from benchbox.platforms.base.data_loading import CsvDialect as _CsvDialect
    from benchbox.utils.file_format import get_data_extension, get_delimiter_for_file

    is_tpc = get_data_extension(file_path) in (".tbl", ".dat")
    return _CsvDialect(
        delimiter=get_delimiter_for_file(file_path),
        has_header=False,
        null_marker="" if is_tpc else None,
        normalize_booleans=False,
        quote=None,
    )


def has_structured_type(column_types: Sequence[str]) -> bool:
    return any(base_type(type_name) in _STRUCTURED_BASE_TYPES for type_name in column_types)


def _insert_batches(
    cursor: Any,
    qualified_table: str,
    column_types: Sequence[str],
    batches: Iterable[Sequence[Sequence[Any]]],
    null_token: str | None,
    *,
    typed: bool,
) -> int:
    rows_loaded = 0
    for batch in batches:
        row_jsons = [
            json.dumps(
                [json_cell(cell, kind, null_token, typed=typed) for cell, kind in zip(cells, column_types)],
                separators=(",", ":"),
            )
            for cells in batch
        ]
        _flush_inserts(cursor, qualified_table, column_types, row_jsons)
        rows_loaded += len(row_jsons)
    return rows_loaded


@contextmanager
def _open_table_batches(table_dir: Path, table_name: str) -> Iterator[Iterable[Any]]:
    from benchbox.platforms.base.data_loading import is_delta_table_dir, open_delta_table, open_iceberg_table

    if is_delta_table_dir(table_dir):
        from pyarrow.fs import LocalFileSystem, SubTreeFileSystem

        files = SubTreeFileSystem(str(table_dir.resolve()), LocalFileSystem())
        dataset = open_delta_table(table_dir).to_pyarrow_dataset(filesystem=files)
        yield dataset.scanner(batch_size=_PARQUET_READ_ROWS).to_batches()
        return
    with open_iceberg_table(table_dir, table_name) as table:
        yield _iceberg_batches_by_file(table.scan())


def _iceberg_batches_by_file(scan: Any) -> Iterator[Any]:
    from pyiceberg.io.pyarrow import ArrowScan

    reader = ArrowScan(scan.table_metadata, scan.io, scan.projection(), scan.row_filter, scan.case_sensitive)
    for task in scan.plan_files():
        yield from reader.to_record_batches([task])


def _column_indices(source: Sequence[str], names: Sequence[str], label: str) -> list[int]:
    by_lower: dict[str, int] = {}
    for index, name in enumerate(source):
        key = name.lower()
        by_lower[key] = -1 if key in by_lower else index
    ambiguous = [name for name in names if by_lower.get(name.lower()) == -1]
    if ambiguous:
        raise ValueError(f"{label} has ambiguous columns: {', '.join(ambiguous)}")
    missing = [name for name in names if name.lower() not in by_lower]
    if missing:
        raise ValueError(f"{label} is missing columns: {', '.join(missing)}")
    return [by_lower[name.lower()] for name in names]


def _batch_rows(batch: Any, indices: Sequence[int]) -> Iterator[list[list[Any]]]:
    for offset in range(0, batch.num_rows, _PARQUET_READ_ROWS):
        chunk = batch.slice(offset, _PARQUET_READ_ROWS)
        columns = [chunk.column(index).to_pylist() for index in indices]
        yield [list(row) for row in zip(*columns)]


def _rows_by_column_name(batches: Iterable[Any], names: Sequence[str], label: str) -> Iterator[list[list[Any]]]:
    for batch in batches:
        yield from _batch_rows(batch, _column_indices(batch.schema.names, names, label))


def load_table_folder(
    cursor: Any,
    table_dir: Path,
    qualified_table: str,
    *,
    columns: Sequence[tuple[str, str]],
) -> int:
    with _open_table_batches(table_dir, qualified_table.rsplit(".", 1)[-1]) as batches:
        rows = _rows_by_column_name(batches, [name for name, _ in columns], f"Table folder {table_dir.name}")
        return _insert_batches(cursor, qualified_table, [type_name for _, type_name in columns], rows, None, typed=True)


def load_file_batches(
    cursor: Any,
    file_path: Path,
    qualified_table: str,
    *,
    dialect: CsvDialect | None = None,
    columns: Sequence[tuple[str, str]] | None = None,
) -> int:
    from benchbox.utils.file_format import get_data_extension

    if columns is None:
        columns = fetch_columns(cursor, qualified_table)
    column_types = [type_name for _, type_name in columns]
    batches: Iterator[Sequence[Sequence[Any]]]

    typed = get_data_extension(file_path) == ".parquet"
    if typed:
        batches = _iter_parquet_rows(file_path, [name for name, _ in columns])
        null_token: str | None = None
    else:
        if dialect is None:
            dialect = default_dialect(file_path)
        batches = _iter_delimited_rows(file_path, len(columns), dialect, dialect.delimiter)
        null_token = dialect.null_marker

    return _insert_batches(cursor, qualified_table, column_types, batches, null_token, typed=typed)


def normalize_existing_files(file_paths: Any) -> list[Path]:
    normalized_paths = file_paths if isinstance(file_paths, list) else [file_paths]
    valid_files: list[Path] = []
    for file_path in normalized_paths:
        path = Path(file_path)
        if path.is_dir() or (path.exists() and path.stat().st_size > 0):
            valid_files.append(path)
    return valid_files


def show_tables_lower(connection: Any) -> list[str]:
    cursor = connection.cursor()
    try:
        cursor.execute("SHOW TABLES")
        return [row[0].lower() for row in cursor.fetchall()]
    finally:
        cursor.close()


def validate_catalog_exists(
    catalog: str | None,
    *,
    platform_name: str,
    auto_select_catalog: Callable[[], str | None],
    get_available_catalogs: Callable[[], list[str]],
    logger: Logger,
) -> tuple[str, bool]:
    auto_selected = False

    if not catalog:
        catalog = auto_select_catalog()
        if catalog:
            auto_selected = True
            logger.info(f"Auto-selected catalog '{catalog}' for benchmarking")
        else:
            available = get_available_catalogs()
            if available:
                catalog_list = ", ".join(sorted(available))
                raise ConfigurationError(
                    f"No usable data catalogs found on {platform_name} server.\n"
                    f"Available catalogs ({catalog_list}) are system-only and cannot store data.\n"
                    f"Configure a data catalog (hive, iceberg, delta, or memory) on your {platform_name} server,\n"
                    "or specify a catalog explicitly with --platform-option catalog=<name>"
                )
            raise ConfigurationError(
                f"{platform_name} requires a catalog but server is unreachable.\n"
                "Ensure the server is running, then either:\n"
                "  1. Run again (catalog will be auto-selected)\n"
                "  2. Specify explicitly: --platform-option catalog=<name>\n"
                "  3. Configure default: benchbox platforms setup"
            )

    available_catalogs = get_available_catalogs()
    if not available_catalogs:
        logger.debug("Could not query available catalogs - proceeding with specified catalog")
        return catalog, auto_selected

    if catalog in available_catalogs:
        return catalog, auto_selected

    catalog_list = ", ".join(sorted(available_catalogs))
    raise ConfigurationError(
        f"Catalog '{catalog}' does not exist on the {platform_name} server.\n"
        f"Available catalogs: {catalog_list}\n"
        "Specify a valid catalog with --platform-option catalog=<name> (e.g., --platform-option catalog=hive)"
    )


def execute_schema_statements(
    statements: list[str],
    connection: Any,
    logger: Logger,
    extract_table_name: Callable[[str], str | None],
    log_notice: Callable[[str], None],
    require_ownership_to_drop: Callable[[Any, str], None],
) -> None:
    cursor = connection.cursor()

    try:
        for statement in statements:
            try:
                cursor.execute(statement)
                logger.debug(f"Executed schema statement: {statement[:100]}...")
            except Exception as e:
                if "already exists" in str(e).lower():
                    table_name = extract_table_name(statement)
                    if table_name:
                        require_ownership_to_drop(connection, table_name)
                        log_notice(f"Dropping existing table before recreate: {table_name}")
                        cursor.execute(f"DROP TABLE IF EXISTS {table_name}")
                        cursor.execute(statement)
                    else:
                        raise
                else:
                    raise

        logger.info("Schema created")

    except Exception as e:
        logger.error(f"Schema creation failed: {e}")
        raise
    finally:
        cursor.close()
