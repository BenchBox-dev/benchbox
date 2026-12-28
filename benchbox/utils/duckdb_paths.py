from __future__ import annotations

import glob
from collections.abc import Sequence
from pathlib import Path

_CSV_CODECS = {".gz": "gzip", ".zst": "zstd"}


def duckdb_path(path: str | Path) -> str:
    return glob.escape(str(path))


def duckdb_path_literal(path: str | Path) -> str:
    return "'" + duckdb_path(path).replace("'", "''") + "'"


def duckdb_path_list(paths: Sequence[str | Path]) -> str:
    return "[" + ", ".join(duckdb_path_literal(path) for path in paths) + "]"


def duckdb_hidden_compression(paths: Sequence[str | Path]) -> str | None:
    hidden = [path for path in paths if "?" in str(path) and Path(path).suffix.lower() in _CSV_CODECS]
    if not hidden:
        return None
    codecs = {_CSV_CODECS.get(Path(path).suffix.lower(), "none") for path in paths}
    if len(codecs) > 1:
        raise ValueError(f"DuckDB cannot read {hidden[0]} with files of another compression: rename the folder or file")
    return codecs.pop()


def duckdb_csv_source(paths: Sequence[str | Path]) -> str:
    source = duckdb_path_literal(paths[0]) if len(paths) == 1 else duckdb_path_list(paths)
    codec = duckdb_hidden_compression(paths)
    return f"{source}, compression='{codec}'" if codec else source


__all__ = ["duckdb_csv_source", "duckdb_hidden_compression", "duckdb_path", "duckdb_path_list", "duckdb_path_literal"]
