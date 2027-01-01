from __future__ import annotations

import io
import queue
import re
import threading
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Literal

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as csv
import pyarrow.parquet as pq

from benchbox.utils.arrow_rows import delimited_value_options
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE, CompressionManager
from benchbox.utils.file_format import (
    count_delimited_fields,
    delimited_encoding,
    delimited_quote,
    detect_compression,
    get_column_names_with_trailing,
    get_delimiter_for_file,
    has_trailing_delimiter,
    is_parquet_format,
)
from benchbox.utils.native_datagen import PARQUET_ROW_GROUP_ROWS

DEFAULT_STREAM_BLOCK_SIZE = 1 * 1024 * 1024
PARQUET_BATCH_ROWS = 4096
PARALLEL_FILE_READERS = 2
_READER_QUEUE_DEPTH = 8
_QUEUE_POLL_SECONDS = 0.1
_ARROW_STREAM_CODECS = {"zstd": "zstd", "gzip": "gzip"}
_LINE_COUNT_CHUNK_BYTES = 1024 * 1024
_NEWLINE = ord("\n")
_CARRIAGE_RETURN = ord("\r")

_SQL_DDL_TYPE_PREFIXES = (
    "INTEGER",
    "INT",
    "BIGINT",
    "SMALLINT",
    "TINYINT",
    "HUGEINT",
    "VARCHAR",
    "CHAR",
    "TEXT",
    "DECIMAL",
    "NUMERIC",
    "DATE",
    "TIMESTAMP",
    "DATETIME",
    "FLOAT_ARRAY",
    "FLOAT",
    "REAL",
    "DOUBLE",
    "BOOLEAN",
    "BOOL",
    "ARRAY",
    "JSON",
    "BINARY",
    "BLOB",
    "UUID",
    "TIME",
    "INTERVAL",
)

_SQL_COLUMN_DEF_RE = re.compile(
    r"^\s*\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s+"
    r"([A-Za-z_][A-Za-z0-9_]*(?:\s+PRECISION)?(?:\s*\([^)]*\))?)"
    r"(?:\s+(.*))?$",
    re.IGNORECASE,
)


def _parse_sql_column_definition(column_def: str) -> dict[str, Any] | None:
    match = _SQL_COLUMN_DEF_RE.match(column_def)
    if not match:
        return None
    col_name, sql_type, constraints = match.group(1), match.group(2).strip(), (match.group(3) or "").upper()
    sql_type_upper = sql_type.upper()
    if not any(
        sql_type_upper == prefix or sql_type_upper.startswith(f"{prefix}(") or sql_type_upper.startswith(f"{prefix} ")
        for prefix in _SQL_DDL_TYPE_PREFIXES
    ):
        return None
    return {
        "name": col_name,
        "type": sql_type,
        "nullable": "NOT NULL" not in constraints,
    }


def normalize_schema_columns(schema: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not schema:
        raise SchemaError("Schema is empty or None")

    if not isinstance(schema, dict) or "columns" not in schema:
        raise SchemaError("Schema missing 'columns' field")

    columns = schema["columns"]
    if isinstance(columns, dict):
        if not columns:
            raise SchemaError("Schema 'columns' must be a non-empty list or dict")
        normalized: list[dict[str, Any]] = []
        for col_name, col_spec in columns.items():
            if not isinstance(col_spec, dict):
                raise SchemaError(f"Column '{col_name}' specification is not a dictionary")
            if "type" not in col_spec:
                raise SchemaError(f"Column '{col_name}' missing 'type' field")
            normalized.append({"name": str(col_name), **col_spec})
        return normalized

    if not columns or not isinstance(columns, list):
        raise SchemaError("Schema 'columns' must be a non-empty list")

    normalized_list: list[dict[str, Any]] = []
    for i, col in enumerate(columns):
        if isinstance(col, dict):
            if "name" not in col:
                raise SchemaError(f"Column {i} missing 'name' field")
            if "type" not in col:
                raise SchemaError(f"Column {i} ({col.get('name', 'unknown')}) missing 'type' field")
            normalized_list.append(col)
        elif isinstance(col, str):
            parsed = _parse_sql_column_definition(col)
            if parsed is None:
                raise SchemaError(f"Column {i} is not a dictionary")
            normalized_list.append(parsed)
        else:
            raise SchemaError(f"Column {i} is not a dictionary")

    return normalized_list


class _DefaultNullMarker(str):
    pass


DEFAULT_NULL_MARKER = _DefaultNullMarker("")


@dataclass
class ConversionOptions:
    compression: str = DEFAULT_OUTPUT_COMPRESSION_TYPE
    row_group_size: int = PARQUET_ROW_GROUP_ROWS
    partition_cols: list[str] = field(default_factory=list)
    merge_shards: bool = True
    output_dir: Path | None = None
    preserve_source: bool = True
    validate_row_count: bool = True
    strict_schema: bool = False
    data_page_version: Literal["1.0", "2.0"] | None = None
    delimiter: str | None = None
    has_header: bool | None = None
    file_headers: dict[str, bool] = field(default_factory=dict)
    null_marker: str | None = DEFAULT_NULL_MARKER
    quote: str | None = None
    encoding: str | None = None
    expected_row_count: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        valid_compressions = {"snappy", "gzip", "zstd", "none", None}
        if self.compression not in valid_compressions:
            raise ValueError(f"Invalid compression: {self.compression}. Must be one of {valid_compressions}")

        if self.row_group_size <= 0:
            raise ValueError(f"row_group_size must be positive, got {self.row_group_size}")

        if self.data_page_version is not None and self.data_page_version not in ("1.0", "2.0"):
            raise ValueError(f"Invalid data_page_version: {self.data_page_version!r}. Must be '1.0' or '2.0'.")

        if self.delimiter is not None and len(self.delimiter) != 1:
            raise ValueError(f"delimiter must be a single character, got {self.delimiter!r}")

        self.validate_row_count = bool(self.validate_row_count)


def _count_nonempty_lines(stream: Any) -> int:
    count = 0
    tail = np.array([_NEWLINE, _NEWLINE], dtype=np.uint8)
    while chunk := stream.read(_LINE_COUNT_CHUNK_BYTES):
        data = np.concatenate((tail, np.frombuffer(chunk, dtype=np.uint8)))
        newline = data[2:] == _NEWLINE
        previous = data[1:-1]
        blank = newline & ((previous == _NEWLINE) | ((previous == _CARRIAGE_RETURN) & (data[:-2] == _NEWLINE)))
        count += int(np.count_nonzero(newline)) - int(np.count_nonzero(blank))
        tail = data[-2:].copy()
    unterminated = tail[-1] != _NEWLINE and not (tail[-1] == _CARRIAGE_RETURN and tail[-2] == _NEWLINE)
    return count + int(unterminated)


def _check_decimal_precision(batch: pa.RecordBatch, arrow_schema: pa.Schema) -> None:
    for index, schema_field in enumerate(arrow_schema):
        if not pa.types.is_decimal(schema_field.type):
            continue
        extremes = pc.min_max(batch.column(index))
        limit = Decimal(10) ** (schema_field.type.precision - schema_field.type.scale)
        for value in (extremes["min"].as_py(), extremes["max"].as_py()):
            if value is not None and abs(value) >= limit:
                raise ConversionError(
                    f"Decimal overflow in column '{schema_field.name}': value {value} does not fit "
                    f"DECIMAL({schema_field.type.precision},{schema_field.type.scale})"
                )


def _open_source(file_path: Path) -> Any:
    compression_type = detect_compression(file_path)
    if compression_type is None or compression_type in _ARROW_STREAM_CODECS:
        return pa.input_stream(str(file_path), compression=_ARROW_STREAM_CODECS.get(compression_type))
    return CompressionManager().get_compressor(compression_type).open_for_read(file_path, mode="rb")


def _count_source_lines(file_path: Path) -> int:
    with _open_source(file_path) as raw_stream:
        return _count_nonempty_lines(raw_stream)


@dataclass
class ConversionResult:
    output_files: list[Path]
    row_count: int
    source_size_bytes: int
    output_size_bytes: int
    metadata: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    source_format: str = "tbl"
    converted_at: str | None = None
    conversion_options: dict[str, Any] = field(default_factory=dict)

    @property
    def compression_ratio(self) -> float:
        if self.output_size_bytes == 0:
            return 0.0
        return self.source_size_bytes / self.output_size_bytes

    @property
    def success(self) -> bool:
        return len(self.errors) == 0


class ConversionError(Exception):
    pass


class SchemaError(ConversionError):
    pass


class ArrowTypeMapper:
    @staticmethod
    def map_sql_type_to_arrow(sql_type: str, *, strict: bool = False) -> pa.DataType:
        sql_type_upper = sql_type.upper().strip()

        if sql_type_upper in ("INTEGER", "INT", "BIGINT", "SMALLINT", "TINYINT", "HUGEINT"):
            return pa.int64()

        if sql_type_upper.startswith(("DECIMAL", "NUMERIC")):
            if "(" in sql_type_upper:
                try:
                    params = sql_type_upper[sql_type_upper.index("(") + 1 : sql_type_upper.index(")")].split(",")
                    precision = int(params[0].strip())
                    scale = int(params[1].strip()) if len(params) > 1 else 0
                    return pa.decimal128(precision, scale)
                except (ValueError, IndexError) as e:
                    raise SchemaError(f"Invalid DECIMAL type specification: {sql_type}") from e
            else:
                return pa.decimal128(15, 2)

        if sql_type_upper == "DATE":
            return pa.date32()

        if sql_type_upper in ("TIMESTAMP", "DATETIME") or sql_type_upper.startswith("TIMESTAMP("):
            return pa.timestamp("us")

        if sql_type_upper.startswith(("VARCHAR", "CHAR")):
            return pa.string()

        if sql_type_upper in ("FLOAT", "REAL"):
            return pa.float32()
        if sql_type_upper in ("DOUBLE", "DOUBLE PRECISION"):
            return pa.float64()

        if sql_type_upper in ("BOOLEAN", "BOOL"):
            return pa.bool_()

        if sql_type_upper in ("TEXT", "FLOAT_ARRAY"):
            return pa.string()

        if strict:
            raise SchemaError(f"Unknown SQL type '{sql_type}' cannot be mapped to Arrow type in strict mode")
        return pa.string()

    @staticmethod
    def build_arrow_schema(schema: dict[str, Any] | None, *, strict: bool = False) -> pa.Schema:
        if not schema or not isinstance(schema, dict) or "columns" not in schema:
            raise SchemaError("Schema must contain 'columns' field")
        columns = normalize_schema_columns(schema)
        fields = []

        for col in columns:
            col_name = col["name"]
            sql_type = col["type"]
            nullable = col.get("nullable", True)

            try:
                arrow_type = ArrowTypeMapper.map_sql_type_to_arrow(sql_type, strict=strict)
                field = pa.field(col_name, arrow_type, nullable=nullable)
                fields.append(field)
            except Exception as e:
                raise SchemaError(f"Failed to map column '{col_name}' with type '{sql_type}': {e}") from e

        return pa.schema(fields)


class FormatConverter(ABC):
    @abstractmethod
    def convert(
        self,
        source_files: list[Path],
        table_name: str,
        schema: dict[str, Any],
        options: ConversionOptions | None = None,
        progress_callback: Callable[[str, float], None] | None = None,
    ) -> ConversionResult: ...

    @abstractmethod
    def validate_schema(self, schema: dict[str, Any]) -> bool: ...

    def get_output_path(
        self,
        table_name: str,
        source_dir: Path,
        options: ConversionOptions | None = None,
    ) -> Path:
        opts = options or ConversionOptions()
        output_dir = opts.output_dir or source_dir

        extension = self.get_file_extension()

        return output_dir / f"{table_name}{extension}"

    @abstractmethod
    def get_file_extension(self) -> str: ...

    @abstractmethod
    def get_format_name(self) -> str: ...


class BaseFormatConverter(FormatConverter):
    def validate_source_files(self, source_files: list[Path]) -> None:
        if not source_files:
            raise ConversionError("No source files provided")

        for file_path in source_files:
            if not file_path.exists():
                raise ConversionError(f"Source file not found: {file_path}")
            if not file_path.is_file():
                raise ConversionError(f"Source path is not a file: {file_path}")

    def validate_schema(self, schema: dict[str, Any] | None) -> bool:
        normalize_schema_columns(schema)
        return True

    def _map_sql_type_to_arrow(self, sql_type: str, *, strict: bool = False) -> pa.DataType:
        return ArrowTypeMapper.map_sql_type_to_arrow(sql_type, strict=strict)

    def _build_arrow_schema(self, schema: dict[str, Any], *, strict: bool = False) -> pa.Schema:
        return ArrowTypeMapper.build_arrow_schema(schema, strict=strict)

    def _source_arrow_schema(
        self, source_files: list[Path], schema: dict[str, Any], options: ConversionOptions | None
    ) -> pa.Schema:
        arrow_schema = self._build_arrow_schema(schema, strict=bool(options and options.strict_schema))
        if not source_files or not is_parquet_format(source_files[0]):
            return arrow_schema
        stored = pq.read_schema(source_files[0])
        lists = {
            field.name: pa.list_(field.type.value_field) if pa.types.is_fixed_size_list(field.type) else field.type
            for field in stored
            if pa.types.is_list(field.type)
            or pa.types.is_large_list(field.type)
            or pa.types.is_fixed_size_list(field.type)
        }
        return pa.schema(
            [field.with_type(lists[field.name]) if field.name in lists else field for field in arrow_schema]
        )

    def _peek_nonempty_lines(self, file_path: Path, count: int = 2, encoding: str = "utf-8") -> list[str]:
        lines: list[str] = []
        compression_type = detect_compression(file_path)
        source = (
            CompressionManager().get_compressor(compression_type).open_for_read(file_path, mode="rb")
            if compression_type
            else file_path.open("rb")
        )
        with io.TextIOWrapper(source, encoding=encoding, errors="replace") as handle:
            for line in handle:
                if line.strip():
                    lines.append(line.rstrip("\r\n"))
                    if len(lines) >= count:
                        break
        return lines

    @staticmethod
    def _line_matches_header(line: str, delimiter: str, column_names: list[str]) -> bool:
        tokens = [tok.strip().strip('"').lower() for tok in line.split(delimiter)]
        if len(tokens) == len(column_names) + 1 and tokens[-1] == "":
            tokens = tokens[:-1]
        return tokens == [name.lower() for name in column_names]

    def _resolve_file_csv_settings(
        self,
        file_path: Path,
        column_names: list[str],
        options: ConversionOptions | None = None,
    ) -> tuple[str, bool, bool, bool]:
        encoding = delimited_encoding(options.encoding if options else None)
        quote = delimited_quote(file_path, options.quote if options else None)
        preview = self._peek_nonempty_lines(file_path, count=2, encoding=encoding)
        if not preview:
            default_delim = (
                options.delimiter if options and options.delimiter is not None else get_delimiter_for_file(file_path)
            )
            return default_delim, False, False, True

        first_line = preview[0]
        if options and options.delimiter is not None:
            delimiter = options.delimiter
        else:
            delimiter = get_delimiter_for_file(file_path)
            if delimiter == "," and len(column_names) > 1:
                comma_parts = first_line.split(",")
                pipe_parts = first_line.split("|")
                if self._line_matches_header(first_line, "|", column_names) or (
                    len(comma_parts) < len(column_names)
                    and len(pipe_parts) in (len(column_names), len(column_names) + 1)
                ):
                    delimiter = "|"

        if options and file_path.name in options.file_headers:
            has_header = options.file_headers[file_path.name]
        elif options and options.has_header is not None:
            has_header = bool(options.has_header)
        else:
            has_header = self._line_matches_header(first_line, delimiter, column_names)

        if has_header:
            if len(preview) < 2:
                return delimiter, True, False, True
            data_line = preview[1]
            has_trailing = count_delimited_fields(data_line, delimiter, quote) > len(
                column_names
            ) and data_line.endswith(delimiter)
        else:
            has_trailing = has_trailing_delimiter(
                file_path, delimiter, column_names, quotechar=quote, encoding=encoding
            )

        return delimiter, has_header, has_trailing, False

    def iter_record_batches(
        self,
        source_files: list[Path],
        schema: dict[str, Any],
        *,
        options: ConversionOptions | None = None,
        progress_callback: Callable[[str, float], None] | None = None,
        progress_start: float = 0.0,
        progress_end: float = 0.8,
        block_size: int = DEFAULT_STREAM_BLOCK_SIZE,
        source_line_counter: list[int] | None = None,
        readers: int = PARALLEL_FILE_READERS,
    ) -> Iterator[pa.RecordBatch]:
        arrow_schema = self._source_arrow_schema(source_files, schema, options)
        total_files = len(source_files)
        progress_range = progress_end - progress_start
        stop = threading.Event()
        pending: deque[tuple[Path, queue.Queue[tuple[bool, Any]], threading.Thread, list[int] | None]] = deque()
        next_index = 0

        def start_next() -> None:
            nonlocal next_index
            file_path = source_files[next_index]
            line_count = [0] if source_line_counter is not None else None
            out: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=_READER_QUEUE_DEPTH)
            thread = threading.Thread(
                target=self._produce_file_batches,
                args=(file_path, arrow_schema, options, block_size, line_count, out, stop),
                name=f"benchbox-source-reader-{file_path.name}",
                daemon=True,
            )
            thread.start()
            pending.append((file_path, out, thread, line_count))
            next_index += 1

        try:
            while next_index < total_files and len(pending) < max(1, readers):
                start_next()
            consumed = 0
            while pending:
                file_path, out, thread, line_count = pending[0]
                if progress_callback:
                    progress_callback(
                        f"Reading {file_path.name}", progress_start + (consumed / total_files) * progress_range
                    )
                while True:
                    has_batch, value = out.get()
                    if not has_batch:
                        break
                    yield value
                pending.popleft()
                thread.join()
                if value is not None:
                    raise value
                consumed += 1
                if source_line_counter is not None and line_count is not None:
                    source_line_counter[0] += line_count[0]
                if next_index < total_files:
                    start_next()
        except Exception as e:
            raise ConversionError(f"Failed to read source files: {e}") from e
        finally:
            stop.set()
            for _, _, thread, _ in pending:
                thread.join()

    def _produce_file_batches(
        self,
        file_path: Path,
        arrow_schema: pa.Schema,
        options: ConversionOptions | None,
        block_size: int,
        line_count: list[int] | None,
        out: queue.Queue[tuple[bool, Any]],
        stop: threading.Event,
    ) -> None:
        def put(entry: tuple[bool, Any]) -> bool:
            while not stop.is_set():
                try:
                    out.put(entry, timeout=_QUEUE_POLL_SECONDS)
                    return True
                except queue.Full:
                    continue
            return False

        try:
            for batch in self._iter_file_batches(file_path, arrow_schema, options, block_size, line_count):
                if not put((True, batch)):
                    return
        except Exception as e:
            put((False, e))
            return
        put((False, None))

    def _iter_file_batches(
        self,
        file_path: Path,
        arrow_schema: pa.Schema,
        options: ConversionOptions | None,
        block_size: int,
        line_count: list[int] | None,
    ) -> Iterator[pa.RecordBatch]:
        column_names = [field.name for field in arrow_schema]
        if is_parquet_format(file_path):
            yield from self._iter_parquet_batches(file_path, arrow_schema, line_count)
            return
        delimiter, has_header, has_trailing, is_empty = self._resolve_file_csv_settings(
            file_path, column_names, options
        )
        if is_empty:
            return

        read_options = csv.ReadOptions(
            use_threads=False,
            column_names=get_column_names_with_trailing(column_names, has_trailing),
            autogenerate_column_names=False,
            skip_rows=1 if has_header else 0,
            block_size=block_size,
            encoding=delimited_encoding(options.encoding if options is not None else None),
        )
        parse_options, convert_options = delimited_value_options(
            delimiter=delimiter,
            quote=delimited_quote(file_path, options.quote if options is not None else None),
            null_marker=options.null_marker if options is not None else "",
            column_types=arrow_schema,
            include_columns=column_names,
        )

        def read_batches() -> Iterator[pa.RecordBatch]:
            try:
                yield from parse_batches()
            except pa.ArrowInvalid as e:
                message = str(e)
                if convert_options.strings_can_be_null or not ("''" in message or "Empty string" in message):
                    raise
                raise ConversionError(
                    f"{message}. No null marker is declared for this data; if empty values mean NULL, set "
                    f'"csv_null_marker": "" in the dataset manifest.'
                ) from e

        def parse_batches() -> Iterator[pa.RecordBatch]:
            with _open_source(file_path) as raw_stream:
                reader = csv.open_csv(
                    raw_stream,
                    read_options=read_options,
                    parse_options=parse_options,
                    convert_options=convert_options,
                )
                for batch in reader:
                    if batch.num_rows > 0:
                        _check_decimal_precision(batch, arrow_schema)
                        yield (
                            pa.RecordBatch.from_arrays(batch.columns, schema=arrow_schema)
                            if batch.schema != arrow_schema
                            else batch
                        )

        if line_count is None:
            yield from read_batches()
            return

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="benchbox-line-count") as counter:
            source_lines = counter.submit(_count_source_lines, file_path)
            yield from read_batches()
            line_count[0] = max(0, source_lines.result() - (1 if has_header else 0))

    @staticmethod
    def _iter_parquet_batches(
        file_path: Path, arrow_schema: pa.Schema, line_count: list[int] | None
    ) -> Iterator[pa.RecordBatch]:
        with pq.ParquetFile(file_path) as source:
            if missing := [name for name in arrow_schema.names if name not in source.schema_arrow.names]:
                raise ConversionError(f"{file_path.name} has no columns {missing}")
            for batch in source.iter_batches(batch_size=PARQUET_BATCH_ROWS, columns=arrow_schema.names):
                yield pa.RecordBatch.from_arrays(
                    [batch.column(field.name).cast(field.type) for field in arrow_schema], schema=arrow_schema
                )
            if line_count is not None:
                line_count[0] = source.metadata.num_rows

    def read_tbl_files(
        self,
        source_files: list[Path],
        schema: dict[str, Any],
        progress_callback: Callable[[str, float], None] | None = None,
        progress_start: float = 0.0,
        progress_end: float = 0.8,
        options: ConversionOptions | None = None,
        source_line_counter: list[int] | None = None,
    ) -> pa.Table:
        arrow_schema = self._source_arrow_schema(source_files, schema, options)
        batches = list(
            self.iter_record_batches(
                source_files,
                schema,
                options=options,
                progress_callback=progress_callback,
                progress_start=progress_start,
                progress_end=progress_end,
                source_line_counter=source_line_counter,
            )
        )
        try:
            if not batches:
                return pa.Table.from_pylist([], schema=arrow_schema)
            if len(source_files) > 1 and progress_callback:
                progress_callback("Merging sharded files", progress_end)
            return pa.Table.from_batches(batches, schema=arrow_schema)
        except Exception as e:
            raise ConversionError(f"Failed to concatenate tables: {e}") from e

    def calculate_file_size(self, file_paths: list[Path]) -> int:
        return sum(f.stat().st_size for f in file_paths if f.exists())

    def _verify_inline_row_count(
        self,
        *,
        expected_rows: int,
        written_rows: int,
        table_name: str,
    ) -> None:
        if expected_rows != written_rows:
            raise ConversionError(
                f"Row count mismatch for table '{table_name}': "
                f"input={expected_rows:,} rows, output={written_rows:,} rows. "
                f"Data loss detected during conversion! "
                f"This violates TPC compliance and indicates a serious conversion error."
            )

    def _detect_source_format(self, source_files: list[Path]) -> str:
        if not source_files:
            return "tbl"

        first_file = source_files[0]
        suffixes = first_file.suffixes
        name_lower = first_file.name.lower()

        if ".parquet" in suffixes:
            return "parquet"
        elif ".tbl" in suffixes or name_lower.endswith(".tbl") or ".dat" in suffixes or name_lower.endswith(".dat"):
            return "tbl"
        elif ".csv" in suffixes or name_lower.endswith(".csv"):
            return "csv"
        else:
            return "tbl"

    @staticmethod
    def get_current_timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()
