from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from benchbox.core.results.comparison_identity import NATIVE_PARQUET_TABLES, native_parquet_benchmark


@dataclass(frozen=True)
class LoadedInput:
    manifest: dict[str, Any]
    format: str | None
    layout: dict[str, Any] | None = None


def read_input_manifest(data_dir: str | Path) -> dict[str, Any] | None:
    try:
        with (Path(data_dir) / "_datagen_manifest.json").open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _paths(paths: Any) -> set[Path]:
    return {Path(path).absolute() for path in (paths if isinstance(paths, list) else [paths])}


def observed_format(manifest: Mapping[str, Any], data_dir: str | Path, tables: Mapping[str, Any]) -> str | None:
    expected = manifest.get("tables")
    if not isinstance(expected, Mapping) or not tables or expected.keys() != tables.keys():
        return None
    root = Path(data_dir)
    formats = set()
    for table, paths in tables.items():
        selected = _paths(paths)
        matches = [
            fmt
            for fmt, files in expected[table].get("formats", {}).items()
            if selected == {(root / file["path"]).absolute() for file in files}
        ]
        if len(matches) != 1:
            return None
        formats.add(matches[0])
    if len(formats) == 1:
        return next(iter(formats))
    return "mixed-parquet" if "parquet" in formats else "mixed"


def parquet_column_codecs(stream: BinaryIO) -> list[list[str]]:
    import pyarrow.parquet as pq

    footer = pq.read_metadata(stream)
    codecs = set()
    for index in range(footer.num_row_groups):
        group = footer.row_group(index)
        for column_index in range(group.num_columns):
            column = group.column(column_index)
            codecs.add((column.path_in_schema, column.compression))
    return [list(pair) for pair in sorted(codecs)]


def _file_identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def prepare_materialized_input(
    manifest: dict[str, Any], data_dir: str | Path, loaded_tables: Mapping[str, Any]
) -> tuple[LoadedInput, dict[Path, tuple[int, int, int, int, int]]]:
    fmt = observed_format(manifest, data_dir, loaded_tables)
    unverified = LoadedInput(manifest, fmt)
    layout, checksums = manifest.get("native_parquet_layout_v2"), manifest.get("native_parquet_file_checksums")
    if fmt != "parquet" or not isinstance(layout, dict) or not isinstance(checksums, dict):
        return unverified, {}
    workload = native_parquet_benchmark(manifest.get("benchmark"))
    tables = layout.get("tables")
    if workload is None or not isinstance(tables, dict) or tables.keys() != NATIVE_PARQUET_TABLES[workload]:
        return unverified, {}
    if tables.keys() != loaded_tables.keys():
        return unverified, {}
    root = Path(data_dir).absolute()
    identities = {}
    try:
        for table, paths in loaded_tables.items():
            actual_files = []
            expected_files = tables[table]["files"]
            for path in _paths(paths):
                with path.open("rb") as stream:
                    identity = _file_identity(os.fstat(stream.fileno()))
                    actual_files.append(parquet_column_codecs(stream))
                    stream.seek(0)
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    if digest != checksums.get(str(path.relative_to(root))):
                        return unverified, {}
                    if identity != _file_identity(os.fstat(stream.fileno())):
                        return unverified, {}
                identities[path] = identity
            if sorted(actual_files) != sorted(expected_files):
                return unverified, {}
    except (OSError, ValueError, KeyError, TypeError):
        return unverified, {}
    return LoadedInput(manifest, fmt, layout), identities


def finish_materialized_input(
    observation: LoadedInput, identities: Mapping[Path, tuple[int, int, int, int, int]], table_count: int
) -> LoadedInput:
    try:
        if table_count == len(observation.manifest.get("tables", {})) and all(
            _file_identity(path.stat()) == identity for path, identity in identities.items()
        ):
            return observation
    except OSError:
        pass
    return LoadedInput(observation.manifest, observation.format)
