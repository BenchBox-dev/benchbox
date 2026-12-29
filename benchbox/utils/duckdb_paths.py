from __future__ import annotations

import glob
from collections.abc import Sequence
from pathlib import Path

from benchbox.utils.file_format import shard_compression


def duckdb_path(path: str | Path) -> str:
    return glob.escape(str(path))


def duckdb_path_literal(path: str | Path) -> str:
    return "'" + duckdb_path(path).replace("'", "''") + "'"


def duckdb_path_list(paths: Sequence[str | Path]) -> str:
    return "[" + ", ".join(duckdb_path_literal(path) for path in paths) + "]"


def duckdb_hidden_compression(paths: Sequence[str | Path]) -> str | None:
    for path in paths:
        file = Path(path)
        if "?" not in str(path) and not file.suffix[1:].isdecimal():
            continue
        codec = shard_compression(file)
        if not codec:
            continue
        if codec not in {"gzip", "zstd"}:
            raise ValueError(f"DuckDB cannot read {path} with {codec} compression. Use gzip or zstd.")
        if any(shard_compression(Path(other)) != codec for other in paths):
            raise ValueError(f"DuckDB cannot read {path} with files of another compression: rename the folder or file")
        return codec
    return None


def duckdb_csv_source(paths: Sequence[str | Path]) -> str:
    source = duckdb_path_literal(paths[0]) if len(paths) == 1 else duckdb_path_list(paths)
    codec = duckdb_hidden_compression(paths)
    return f"{source}, compression='{codec}'" if codec else source


__all__ = ["duckdb_csv_source", "duckdb_hidden_compression", "duckdb_path", "duckdb_path_list", "duckdb_path_literal"]
