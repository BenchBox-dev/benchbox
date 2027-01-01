from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from benchbox.utils.file_format import is_tpc_format

DEFAULT_BATCH_ROWS = 65536
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_NONE_TYPE = type(None)
BOOLEAN_TRUE_VALUES = ["1", "True", "true", "TRUE", "t", "T"]
BOOLEAN_FALSE_VALUES = ["0", "False", "false", "FALSE", "f", "F"]


def delimited_value_options(
    path: Path,
    *,
    delimiter: str,
    quote: str | None,
    null_marker: str | None,
    column_types: Any,
    include_columns: list[str],
) -> tuple[Any, Any]:
    import pyarrow.csv as pacsv

    quote_char = quote if quote else (False if is_tpc_format(path) else '"')
    parse_options = pacsv.ParseOptions(
        delimiter=delimiter,
        quote_char=quote_char,
        double_quote=bool(quote_char),
        escape_char=False,
        newlines_in_values=False,
    )
    convert_options = pacsv.ConvertOptions(
        column_types=column_types,
        include_columns=include_columns,
        null_values=[] if null_marker is None else [null_marker],
        strings_can_be_null=null_marker is not None,
        true_values=BOOLEAN_TRUE_VALUES,
        false_values=BOOLEAN_FALSE_VALUES,
    )
    return parse_options, convert_options


def _column_to_arrow(values: Sequence[Any]):
    import pyarrow as pa
    import pyarrow.compute as pc

    kinds = set(map(type, values))
    if kinds <= {str, _NONE_TYPE}:
        array = pa.array(values, type=pa.string())
    elif kinds <= {int, _NONE_TYPE} and all(_INT64_MIN <= v <= _INT64_MAX for v in values if v is not None):
        return pa.array(values, type=pa.int64())
    else:
        array = pa.array([None if v is None else str(v) for v in values], type=pa.string())
    empty = pc.equal(array, "")
    if pc.any(empty).as_py():
        array = pc.if_else(empty, pa.scalar(None, pa.string()), array)
    return array


class ArrowRowWriter:
    def __init__(
        self,
        handle: BinaryIO,
        delimiter: str = "|",
        batch_rows: int = DEFAULT_BATCH_ROWS,
    ) -> None:
        import pyarrow.csv as pacsv

        self._handle = handle
        self._delimiter = delimiter
        self._batch_rows = batch_rows
        self._rows: list[Sequence[Any]] = []
        self._options = pacsv.WriteOptions(include_header=False, delimiter=delimiter, quoting_style="none")

    def writerow(self, row: Sequence[Any]) -> None:
        self._rows.append(row)
        if len(self._rows) >= self._batch_rows:
            self.flush()

    def writerows(self, rows: Iterable[Sequence[Any]]) -> None:
        for row in rows:
            self.writerow(row)

    def flush(self) -> None:
        rows = self._rows
        if not rows:
            return
        self._rows = []
        self._handle.write(self._encode(rows))

    def _encode(self, rows: list[Sequence[Any]]) -> bytes:
        import pyarrow as pa
        import pyarrow.csv as pacsv

        width = len(rows[0])
        if width > 1:
            try:
                table = pa.Table.from_arrays(
                    [_column_to_arrow(column) for column in zip(*rows, strict=True)],
                    names=[str(index) for index in range(width)],
                )
                sink = pa.BufferOutputStream()
                pacsv.write_csv(table, sink, self._options)
                return sink.getvalue().to_pybytes().replace(b"\n", b"\r\n")
            except (ValueError, TypeError, pa.ArrowException):
                pass
        buffer = io.StringIO(newline="")
        csv.writer(buffer, delimiter=self._delimiter).writerows(rows)
        return buffer.getvalue().encode("utf-8")

    def __enter__(self) -> ArrowRowWriter:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc_type is None:
            self.flush()


class _StoppableStream:
    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def read(self, size: int = -1) -> bytes:
        if self._stopped:
            return b""
        return self._stream.read(size)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def writable(self) -> bool:
        return False

    @property
    def closed(self) -> bool:
        return False

    def close(self) -> None:
        return None


@contextmanager
def open_csv_over_stream(stream: BinaryIO, **options: Any) -> Iterator[Any]:
    import pyarrow.csv as pacsv

    gate = _StoppableStream(stream)
    reader = pacsv.open_csv(gate, **options)
    try:
        yield reader
    finally:
        gate.stop()
        try:
            for _ in reader:
                pass
        except Exception:
            pass
        reader.close()
