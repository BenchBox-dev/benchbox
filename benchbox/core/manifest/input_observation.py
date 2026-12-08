from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from benchbox.core.results.comparison_identity import NATIVE_PARQUET_TABLES, native_parquet_benchmark
from benchbox.utils.file_format import get_data_extension


@dataclass(frozen=True)
class LoadedInput:
    manifest: dict[str, Any]
    format: str | None
    layout: dict[str, Any] | None = None


def read_input_manifest(data_dir: Any) -> dict[str, Any] | None:
    root = Path(data_dir) if isinstance(data_dir, str) else data_dir
    if not hasattr(root, "joinpath"):
        return None
    try:
        with root.joinpath("_datagen_manifest.json").open(encoding="utf-8") as stream:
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
    workload = native_parquet_benchmark(manifest.get("benchmark"))
    native_tpc = workload is not None and manifest.get("generator_backend") in ("native", "benchbox-datagen")
    if workload is not None and native_tpc and tables.keys() != NATIVE_PARQUET_TABLES[workload]:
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
        if native_tpc:
            extensions = {".tbl", ".dat"} if matches[0] == "tbl" else {f".{matches[0]}"}
            if not selected or not all(path.is_file() and get_data_extension(path) in extensions for path in selected):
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


FileIdentity = tuple[int, int, int, int, int]


@dataclass(frozen=True)
class CapturedFile:
    path: Path
    identity: FileIdentity
    sha256: str


def _file_identity(st: os.stat_result) -> FileIdentity:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _file_sha256(stream: BinaryIO) -> str:
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare_materialized_input(
    manifest: dict[str, Any], data_dir: str | Path, loaded_tables: Mapping[str, Any], *, verify_physical: bool = True
) -> tuple[LoadedInput, dict[str, list[CapturedFile]]]:
    fmt = observed_format(manifest, data_dir, loaded_tables)
    unverified = LoadedInput(manifest, fmt)
    if not verify_physical:
        return unverified, {}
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
    try:
        captured = {
            table: [
                CapturedFile(path, _file_identity(path.stat()), checksums[str(path.relative_to(root))])
                for path in _paths(paths)
            ]
            for table, paths in loaded_tables.items()
        }
    except (OSError, ValueError, KeyError, TypeError):
        return unverified, {}
    return unverified, captured


def finish_materialized_input(
    observation: LoadedInput, captured: Mapping[str, list[CapturedFile]], table_count: int
) -> LoadedInput:
    if not captured or table_count != len(captured):
        return observation
    layout = observation.manifest["native_parquet_layout_v2"]
    try:
        for table, files in captured.items():
            actual_files = []
            for file in files:
                with file.path.open("rb") as stream:
                    if _file_identity(os.fstat(stream.fileno())) != file.identity:
                        return observation
                    actual_files.append(parquet_column_codecs(stream))
                    if _file_sha256(stream) != file.sha256:
                        return observation
                    if _file_identity(os.fstat(stream.fileno())) != file.identity:
                        return observation
            if sorted(actual_files) != sorted(layout["tables"][table]["files"]):
                return observation
    except (OSError, ValueError, KeyError, TypeError):
        return observation
    return LoadedInput(observation.manifest, observation.format, layout)
