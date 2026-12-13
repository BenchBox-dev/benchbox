from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO, Protocol, cast


class _HeaderDialect(Protocol):
    delimiter: str
    has_header: bool
    quote: str | None
    encoding: str


def csv_column_names(names: list[str] | None, file_dialects: Mapping[Path, _HeaderDialect]) -> list[str] | None:
    if not file_dialects or (names is None and len(file_dialects) == 1):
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
            raise ValueError(f"{path}: Inconsistent CSV header: expected {names}, got {header}")
    return names


def dialect_preserves_empty_strings(null_marker: str | None) -> bool:

    return null_marker != ""
