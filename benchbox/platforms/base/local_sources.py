from __future__ import annotations

from collections.abc import Collection, Mapping
from itertools import takewhile
from pathlib import Path
from typing import Any

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.data_loading import is_table_format_dir, normalize_table_paths
from benchbox.platforms.base.dataset_upload import refuse_ignored_sources, require_source_files, table_source_files
from benchbox.utils.file_format import (
    detect_compression,
    detect_data_format,
    get_data_extension,
    is_compression_extension,
    is_data_format_extension,
)
from benchbox.utils.hive_paths import require_hive_parquet_support
from benchbox.utils.source_files import refuse_repeated_sources

FILE_FORMATS = frozenset({"parquet", "tbl", "csv"})
TABLE_FOLDER_FORMATS = frozenset({"delta", "iceberg"})


def exact_local_sources(tables: Mapping[str, Any], *, platform: str, formats: Collection[str]) -> dict[str, list[Path]]:
    exact: dict[str, list[Path]] = {}
    for table, listed in tables.items():
        paths = [file for path in normalize_table_paths(listed) for file in _folder_files(table, path)]
        if not paths:
            raise ConfigurationError(f"Table '{table}' lists no source files. Generate the data before loading.")
        exact[table] = paths
    refuse_repeated_sources(exact)
    for table, paths in exact.items():
        file_format = _source_format(paths[0])
        ignored = paths[1:] if paths[0].is_dir() else [path for path in paths if _source_format(path) != file_format]
        refuse_ignored_sources(table, file_format, ignored)
        if file_format not in formats:
            raise _unreadable_format(table, paths[0], file_format, platform=platform, formats=formats)
        require_source_files(table, paths)
        _refuse_unreadable_compression(table, paths)
    require_hive_parquet_support(platform, exact)
    return exact


def _unreadable_format(
    table: str, source: Any, file_format: str, *, platform: str, formats: Collection[str]
) -> ConfigurationError:
    hint = " Pass --table-format parquet to convert the data." if file_format in {"tbl", "csv"} else ""
    return ConfigurationError(
        f"{platform} external mode cannot read the {file_format} source {source} of table '{table}'. "
        f"It reads: {', '.join(sorted(formats))}.{hint}"
    )


def refuse_unreadable_data_files(tables: Mapping[str, Any], *, platform: str, formats: Collection[str]) -> None:
    for table, listed in tables.items():
        for source in listed if isinstance(listed, list) else [listed]:
            path = Path(source)
            if not path.is_dir():
                files = [source]
            elif is_table_format_dir(path):
                continue
            else:
                files = sorted(entry for entry in path.rglob("*") if entry.is_file() and not _is_sidecar(entry))
            for file in files:
                file_format = detect_data_format(file)
                if file_format not in formats and _is_data_shard(Path(file)):
                    raise _unreadable_format(table, file, file_format, platform=platform, formats=formats)


def parquet_source_files(tables: Mapping[str, Any], *, platform: str) -> dict[str, list[tuple[Path, str]]]:
    sources: dict[str, list[tuple[Path, str]]] = {}
    for name, listed in tables.items():
        table = name.lower()
        file_format, files, _ = table_source_files(table, normalize_table_paths(listed))
        if file_format != "parquet" or not files:
            raise ValueError(
                f"{platform} external mode requires Parquet source files for table '{table}'. "
                "Generate or convert data to Parquet before using --table-mode external."
            )
        sources[table] = files
    return sources


def _folder_files(table: str, path: Path) -> list[Path]:
    if not path.is_dir() or is_table_format_dir(path):
        return [path]
    files = [entry for entry in sorted(path.iterdir()) if not _is_sidecar(entry)]
    if not files:
        raise ConfigurationError(f"Table '{table}' lists the folder {path}, which holds no data files.")
    unknown = [entry for entry in files if not _is_data_shard(entry) and not entry.is_dir()]
    refuse_ignored_sources(table, "data files", unknown)
    return files


def _is_data_shard(path: Path) -> bool:
    for suffix in reversed(path.suffixes):
        if suffix[1:].isdecimal() or is_compression_extension(suffix):
            continue
        return is_data_format_extension(suffix)
    return False


def _refuse_unreadable_compression(table: str, paths: list[Path]) -> None:
    unreadable = [str(path) for path in paths if path.is_file() and not _has_readable_compression(path)]
    if unreadable:
        raise ConfigurationError(
            f"Table '{table}' lists compressed files that cannot be read: {', '.join(unreadable[:5])}. "
            "Use uncompressed files, or text files whose names end in .gz or .zst."
        )


def _has_readable_compression(path: Path) -> bool:
    outer = list(takewhile(lambda suffix: not is_data_format_extension(suffix), reversed(path.suffixes)))
    codecs = [suffix for suffix in outer if is_compression_extension(suffix)]
    file_format = detect_data_format(path)
    if not codecs:
        return True
    if file_format == "parquet":
        with path.open("rb") as handle:
            return handle.read(4) == b"PAR1"
    return file_format != "vortex" and len(codecs) == 1 and detect_compression(path) in {"gzip", "zstd"}


def _is_sidecar(path: Path) -> bool:
    return path.name.startswith(("_", ".")) and (path.suffix == ".crc" or get_data_extension(path) is None)


def _source_format(path: Path) -> str:
    if not path.is_dir():
        return detect_data_format(path)
    if not is_table_format_dir(path):
        return "folder"
    if (path / "metadata.ducklake").exists():
        return "ducklake"
    return "delta" if (path / "_delta_log").is_dir() else "iceberg"


__all__ = [
    "FILE_FORMATS",
    "TABLE_FOLDER_FORMATS",
    "exact_local_sources",
    "parquet_source_files",
    "refuse_unreadable_data_files",
]
