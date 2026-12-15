from __future__ import annotations

import csv as text_csv
import queue
import re
import threading
from abc import ABC, abstractmethod
from collections import Counter, deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Literal, TextIO, cast

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as csv

from benchbox.utils.compression import CompressionManager
from benchbox.utils.file_format import (
    TRAILING_DUMMY_COLUMN,
    detect_compression,
    get_column_names_with_trailing,
    get_delimiter_for_file,
)

DEFAULT_ROW_GROUP_SIZE = 122_880
DEFAULT_STREAM_BLOCK_SIZE = 1 * 1024 * 1024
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


@dataclass(frozen=True)
class DelimitedFileDialect:
    delimiter: str | None = None
    has_header: bool | None = None
    null_marker: str | None = ""
    quote: str | None = '"'

    def __post_init__(self) -> None:
        for name, value in (("delimiter", self.delimiter), ("quote", self.quote)):
            if value is not None and (
                not isinstance(value, str) or len(value) != 1 or not value.isascii() or value in "\r\n\0"
            ):
                raise ValueError(f"{name} must be a single ASCII CSV character, got {value!r}")
        if self.delimiter is not None and self.delimiter == self.quote:
            raise ValueError(f"CSV delimiter and quote cannot both be {self.delimiter!r}")
        if self.has_header is not None and not isinstance(self.has_header, bool):
            raise ValueError(f"CSV has_header must be a boolean, got {self.has_header!r}")
        if self.null_marker is not None and not isinstance(self.null_marker, str):
            raise ValueError(f"CSV null marker must be a string, got {self.null_marker!r}")

    def initial_delimiter(self, path: Path) -> str:
        delimiter = self.delimiter or get_delimiter_for_file(path)
        if delimiter == self.quote:
            raise ValueError(f"CSV delimiter and quote cannot both be {delimiter!r}")
        return delimiter


@dataclass
class ConversionOptions:
    compression: str = "snappy"
    row_group_size: int = DEFAULT_ROW_GROUP_SIZE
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
    null_marker: str = ""
    expected_row_count: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    file_dialects: dict[Path, DelimitedFileDialect] = field(default_factory=dict)
    expected_shard_rows: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        valid_compressions = {"snappy", "gzip", "zstd", "none", None}
        if self.compression not in valid_compressions:
            raise ValueError(f"Invalid compression: {self.compression}. Must be one of {valid_compressions}")

        if self.row_group_size <= 0:
            raise ValueError(f"row_group_size must be positive, got {self.row_group_size}")

        if self.data_page_version is not None and self.data_page_version not in ("1.0", "2.0"):
            raise ValueError(f"Invalid data_page_version: {self.data_page_version!r}. Must be '1.0' or '2.0'.")

        DelimitedFileDialect(delimiter=self.delimiter, has_header=self.has_header, null_marker=self.null_marker)
        self.validate_row_count = bool(self.validate_row_count)

    def headers_for(self, paths: list[Path], *, root: Path | None = None) -> dict[Path, bool]:
        if not self.file_headers:
            return {}
        basename_counts = Counter(path.name for path in paths)
        headers = {}
        for path in paths:
            key = str(path)
            if key not in self.file_headers and root is not None and path.is_relative_to(root):
                key = str(path.relative_to(root))
            if key not in self.file_headers:
                key = path.name
            if key in self.file_headers:
                if key == path.name and basename_counts[key] > 1:
                    raise ValueError(f"Ambiguous CSV header override {key!r}; use full source paths")
                headers[path] = self.file_headers[key]
        return headers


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

    @staticmethod
    def _peek_nonempty_lines(file_path: Path) -> list[tuple[int, str]]:
        compression = detect_compression(file_path)
        stream = (
            cast(TextIO, CompressionManager().get_compressor(compression).open_for_read(file_path, mode="rt"))
            if compression
            else file_path.open("rt", encoding="utf-8")
        )
        lines = []
        with stream:
            for index, raw_line in enumerate(stream, start=1):
                if line := raw_line.rstrip("\r\n"):
                    lines.append((index, line))
                    if len(lines) == 2:
                        break
        return lines

    @staticmethod
    def _resolve_file_csv_settings(
        file_path: Path,
        column_names: list[str],
        dialect: DelimitedFileDialect,
    ) -> tuple[str, int, bool] | None:
        preview = BaseFormatConverter._peek_nonempty_lines(file_path)
        if not preview:
            return None

        def fields(line: str, delimiter: str) -> list[str]:
            return next(text_csv.reader([line], delimiter=delimiter, quotechar=dialect.quote))

        def matches_header(values: list[str]) -> bool:
            if len(values) == len(column_names) + 1 and values[-1] == "":
                values = values[:-1]
            return [value.strip().lower() for value in values] == [name.lower() for name in column_names]

        index, first_line = preview[0]
        delimiter = dialect.initial_delimiter(file_path)
        first_fields = fields(first_line, delimiter)
        if dialect.delimiter is None and delimiter == "," and dialect.quote != "|" and len(column_names) > 1:
            pipe_fields = fields(first_line, "|")
            if matches_header(pipe_fields) or (
                len(first_fields) < len(column_names)
                and (
                    len(pipe_fields) == len(column_names)
                    or (len(pipe_fields) == len(column_names) + 1 and first_line.endswith("|"))
                )
            ):
                delimiter, first_fields = "|", pipe_fields

        has_header = dialect.has_header if dialect.has_header is not None else matches_header(first_fields)
        if has_header and len(preview) < 2:
            return None
        data_line = preview[1][1] if has_header else first_line
        data_fields = fields(data_line, delimiter) if has_header else first_fields
        has_trailing = len(data_fields) == len(column_names) + 1 and data_line.endswith(delimiter)
        return delimiter, index if has_header else 0, has_trailing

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
        opts = options or ConversionOptions()
        headers = opts.headers_for(source_files)
        arrow_schema = self._build_arrow_schema(schema, strict=opts.strict_schema)
        total_files = len(source_files)
        expected_shard_rows = opts.expected_shard_rows
        if expected_shard_rows and len(expected_shard_rows) != total_files:
            raise ConversionError("Expected one measured row count per source shard")
        progress_range = progress_end - progress_start
        stop = threading.Event()
        pending: deque[tuple[Path, queue.Queue[tuple[bool, Any]], threading.Thread, list[int] | None]] = deque()
        next_index = 0

        def start_next() -> None:
            nonlocal next_index
            file_path = source_files[next_index]
            dialect = opts.file_dialects.get(file_path)
            if dialect is None:
                dialect = DelimitedFileDialect(
                    opts.delimiter, headers.get(file_path, opts.has_header), opts.null_marker
                )
            line_count = [0] if source_line_counter is not None else None
            out: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=_READER_QUEUE_DEPTH)
            thread = threading.Thread(
                target=self._produce_file_batches,
                args=(file_path, arrow_schema, dialect, block_size, line_count, out, stop),
                name=f"benchbox-csv-reader-{file_path.name}",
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
                expected_rows = expected_shard_rows[consumed] if expected_shard_rows else None
                decoded_rows = 0
                while True:
                    has_batch, value = out.get()
                    if not has_batch:
                        break
                    if expected_rows is not None:
                        decoded_rows += value.num_rows
                    yield value
                pending.popleft()
                thread.join()
                if value is not None:
                    raise value
                if expected_rows is not None and decoded_rows != expected_rows:
                    raise ConversionError(
                        f"Row count mismatch for source shard {file_path}: "
                        f"manifest={expected_rows} rows, decoded={decoded_rows} rows"
                    )
                consumed += 1
                if source_line_counter is not None and line_count is not None:
                    source_line_counter[0] += line_count[0]
                if next_index < total_files:
                    start_next()
        except Exception as e:
            raise ConversionError(f"Failed to read TBL files: {e}") from e
        finally:
            stop.set()
            for _, _, thread, _ in pending:
                thread.join()

    def _produce_file_batches(
        self,
        file_path: Path,
        arrow_schema: pa.Schema,
        dialect: DelimitedFileDialect,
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
            for batch in self._iter_file_batches(file_path, arrow_schema, dialect, block_size, line_count):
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
        dialect: DelimitedFileDialect,
        block_size: int,
        line_count: list[int] | None,
    ) -> Iterator[pa.RecordBatch]:
        column_names = arrow_schema.names
        settings = self._resolve_file_csv_settings(file_path, column_names, dialect)
        if settings is None:
            return
        delimiter, skip_rows, has_trailing = settings
        csv_columns = get_column_names_with_trailing(column_names, has_trailing)
        csv_schema = arrow_schema
        if has_trailing:
            if TRAILING_DUMMY_COLUMN in column_names:
                raise ConversionError(f"Reserved CSV column {TRAILING_DUMMY_COLUMN!r} in {file_path}")
            csv_schema = arrow_schema.append(pa.field(TRAILING_DUMMY_COLUMN, pa.string()))

        read_options = csv.ReadOptions(
            use_threads=False,
            column_names=csv_columns,
            autogenerate_column_names=False,
            skip_rows=skip_rows,
            block_size=block_size,
        )
        parse_options = csv.ParseOptions(
            delimiter=delimiter,
            quote_char=dialect.quote if dialect.quote is not None else False,
            double_quote=True,
            escape_char=False,
        )
        convert_options = csv.ConvertOptions(
            column_types=csv_schema,
            null_values=[] if dialect.null_marker is None else [dialect.null_marker],
            strings_can_be_null=True,
            include_columns=csv_columns,
        )

        def read_batches() -> Iterator[pa.RecordBatch]:
            with _open_source(file_path) as raw_stream:
                reader = csv.open_csv(
                    raw_stream,
                    read_options=read_options,
                    parse_options=parse_options,
                    convert_options=convert_options,
                )
                for batch in reader:
                    if batch.num_rows > 0:
                        if has_trailing:
                            trailing = batch.column(len(column_names))
                            if (dialect.null_marker != "" and trailing.null_count) or pc.any(
                                pc.not_equal(trailing, "")
                            ).as_py():
                                raise ConversionError(f"Unexpected nonempty trailing CSV field in {file_path}")
                            batch = batch.select(column_names)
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
            line_count[0] = max(0, source_lines.result() - bool(skip_rows))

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
        strict = bool(options.strict_schema) if options is not None else False
        arrow_schema = self._build_arrow_schema(schema, strict=strict)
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
