from __future__ import annotations

import bz2
import contextlib
import csv
import functools
import gzip
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Protocol

from benchbox.core.loaded_tables import is_data_loading_skipped
from benchbox.core.manifest.file_headers import (
    FILE_HEADERS_KEY,
    conflicting_settings,
    merge_entry_metadata,
    partition_files_by_header,
)
from benchbox.core.schema_primitives import order_tables_by_schema_references
from benchbox.platforms.base.dataset_upload import require_native_sources
from benchbox.platforms.base.format_capabilities import normalize_platform_key
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.cloud_storage import is_cloud_path
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, compute_entry_size, get_table_files
from benchbox.utils.duckdb_extensions import fetch_duckdb_arrow_table, finish_unfinished_result
from benchbox.utils.duckdb_paths import duckdb_csv_source, duckdb_path_list, duckdb_path_literal
from benchbox.utils.file_format import (
    delimited_null_marker,
    delimited_quote,
    get_column_names_with_trailing,
    get_data_extension,
    get_delimiter_for_file,
    has_trailing_delimiter,
)
from benchbox.utils.hive_paths import hive_parquet_select, hive_partition_keys, require_hive_parquet_support
from benchbox.utils.iceberg_layout import (
    open_iceberg_directory,
    open_static_iceberg_table,
    resolve_iceberg_metadata_file,
)
from benchbox.utils.native_datagen import DELIMITED_FORMATS
from benchbox.utils.open_table_files import delta_row_count
from benchbox.utils.printing import quiet_console
from benchbox.utils.source_files import refuse_repeated_sources

logger = logging.getLogger(__name__)


def normalize_table_paths(table_paths: Any) -> list[Path]:
    normalized = table_paths if isinstance(table_paths, list) else [table_paths]
    return [Path(path_like) for path_like in normalized]


_VALID_IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

_MAX_IDENTIFIER_LENGTH = 128

_CLICKHOUSE_GLOB_CHARACTERS = frozenset("*?{")
_CLICKHOUSE_LIST_DELIMITERS = frozenset("*?{},")
_CLICKHOUSE_MAX_FILE_LIST_BYTES = 200_000


def _clickhouse_file_lists(parent: str, names: list[str]) -> list[str]:
    room = _CLICKHOUSE_MAX_FILE_LIST_BYTES - len(f"{parent}/{{}}".encode())
    batches: list[list[str]] = [[]]
    used = 0
    for name in names:
        size = len(f"{name},".encode())
        if batches[-1] and used + size > room:
            batches.append([])
            used = 0
        batches[-1].append(name)
        used += size
    return [f"{parent}/{batch[0]}" if len(batch) == 1 else f"{parent}/{{{','.join(batch)}}}" for batch in batches]


@contextlib.contextmanager
def _glob_free_path(path: Path) -> Iterator[Path]:
    if not _CLICKHOUSE_GLOB_CHARACTERS.intersection(str(path)):
        yield path
        return
    with tempfile.TemporaryDirectory() as directory:
        alias = Path(directory) / f"data{path.suffix}"
        alias.symlink_to(path.resolve())
        yield alias


class DataLoadingError(Exception):
    pass


class ClickHouseServerLoadError(DataLoadingError):
    def __init__(
        self,
        table_name: str,
        source_files: list[Path],
        rows_attempted: int,
        cause: BaseException,
    ) -> None:
        self.table_name = table_name
        self.source_files = tuple(source_files)
        self.rows_attempted = rows_attempted
        self.cause = cause
        sources = ", ".join(path.name for path in source_files)
        super().__init__(
            f"ClickHouse server load failed for {table_name!r} after {rows_attempted:,} streamed row(s) "
            f"from {sources}: {cause}"
        )


def validate_sql_identifier(name: str, context: str = "identifier") -> str:
    if not name:
        raise DataLoadingError(f"Empty {context} is not allowed")

    if len(name) > _MAX_IDENTIFIER_LENGTH:
        raise DataLoadingError(
            f"Invalid {context} '{name[:20]}...': exceeds maximum length of {_MAX_IDENTIFIER_LENGTH}"
        )

    if not _VALID_IDENTIFIER_PATTERN.match(name):
        raise DataLoadingError(
            f"Invalid {context} '{name}': must contain only letters, digits, and underscores, "
            f"and must start with a letter or underscore"
        )

    return name


def escape_sql_string_literal(value: str) -> str:
    return value.replace("'", "''")


def _record_conflicts(conflicts: dict[str, list[str]], table_name: str, entries: Sequence[Any]) -> None:
    if differing := conflicting_settings(entries):
        conflicts[table_name.lower()] = differing


@dataclass
class DataSource:
    source_type: str
    tables: dict[str, Any]
    table_formats: dict[str, str] = None
    table_metadata: dict[str, dict[str, Any]] = None
    conflicting_settings: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.table_formats is None:
            self.table_formats = {}
        if self.table_metadata is None:
            self.table_metadata = {}


@dataclass
class CsvDialect:
    delimiter: str
    has_header: bool
    null_marker: str | None
    normalize_booleans: bool
    quote: str | None
    encoding: str = "utf-8"


def path_header_flags(data_source: DataSource, table_name: str, paths: Sequence[Path], benchmark: Any) -> list[bool]:
    first = resolve_csv_dialect(data_source, table_name, paths[0], benchmark).has_header
    if not (data_source.table_metadata.get(table_name.lower()) or {}).get(FILE_HEADERS_KEY):
        return [first] * len(paths)
    return [resolve_csv_dialect(data_source, table_name, path, benchmark).has_header for path in paths]


NO_BENCHMARK: Any = object()


def resolve_csv_dialect(
    data_source: DataSource,
    table_name: str,
    file_path: Path,
    benchmark: Any,
) -> CsvDialect:
    name_lower = table_name.lower()

    benchmark_delimiter = _get_optional_str_attr(benchmark, "csv_delimiter")
    benchmark_header = _get_optional_bool_attr(benchmark, "csv_has_header")
    benchmark_booleans = _get_optional_bool_attr(benchmark, "csv_normalize_booleans")
    benchmark_null_marker = _get_optional_str_attr(benchmark, "csv_null_marker")
    ext = get_data_extension(file_path)
    is_tpc = ext in (".tbl", ".dat")
    format_delimiter = "|" if is_tpc else get_delimiter_for_file(file_path)
    format_null_marker = delimited_null_marker(file_path)

    meta = data_source.table_metadata.get(name_lower)
    if meta is not None:
        return CsvDialect(
            delimiter=meta.get("csv_delimiter", benchmark_delimiter or format_delimiter),
            has_header=bool(
                (meta.get(FILE_HEADERS_KEY) or {}).get(
                    file_path.name,
                    meta.get("csv_has_header", benchmark_header if benchmark_header is not None else False),
                )
            ),
            null_marker=(
                meta["csv_null_marker"]
                if "csv_null_marker" in meta
                else benchmark_null_marker
                if benchmark_null_marker is not None
                else format_null_marker
            ),
            normalize_booleans=bool(
                meta.get(
                    "csv_normalize_booleans",
                    benchmark_booleans if benchmark_booleans is not None else False,
                )
            ),
            quote=delimited_quote(file_path, meta.get("csv_quote")),
            encoding=meta.get("csv_encoding") or "utf-8",
        )

    if any(v is not None for v in (benchmark_delimiter, benchmark_header, benchmark_booleans, benchmark_null_marker)):
        logger.warning(
            "table '%s': CSV dialect from benchmark attributes (no manifest metadata). "
            "Annotate the generator with manifest metadata to suppress this warning.",
            table_name,
        )
        return CsvDialect(
            delimiter=benchmark_delimiter if benchmark_delimiter is not None else format_delimiter,
            has_header=bool(benchmark_header) if benchmark_header is not None else False,
            null_marker=benchmark_null_marker if benchmark_null_marker is not None else format_null_marker,
            normalize_booleans=bool(benchmark_booleans) if benchmark_booleans is not None else False,
            quote=delimited_quote(file_path, None),
        )

    logger.warning(
        "table '%s': CSV dialect from file extension heuristic (no manifest metadata or benchmark attributes). "
        "Annotate the generator with manifest metadata to suppress this warning.",
        table_name,
    )
    if ext in (".tbl", ".dat"):
        return CsvDialect(
            delimiter="|",
            has_header=False,
            null_marker="",
            normalize_booleans=False,
            quote=None,
        )
    return CsvDialect(
        delimiter=get_delimiter_for_file(file_path),
        has_header=False,
        null_marker=None,
        normalize_booleans=False,
        quote=delimited_quote(file_path, None),
    )


def _get_optional_str_attr(obj: Any, name: str) -> str | None:
    value = getattr(obj, name, None)
    return value if isinstance(value, str) else None


def _get_optional_bool_attr(obj: Any, name: str) -> bool | None:
    value = getattr(obj, name, None)
    return value if isinstance(value, bool) else None


class DataSourceProvider(Protocol):
    def can_provide(self, benchmark: Any, data_dir: Path) -> bool: ...

    def get_data_source(self, benchmark: Any, data_dir: Path) -> DataSource | None: ...


class BenchmarkTablesSource:
    def can_provide(self, benchmark: Any, data_dir: Path) -> bool:
        if not hasattr(benchmark, "tables"):
            return False

        tables = benchmark.tables
        if not tables or not hasattr(tables, "items") or not callable(tables.items):
            return False

        try:
            iter(tables.items())
        except Exception:
            return False

        return True

    def get_data_source(self, benchmark: Any, data_dir: Path) -> DataSource | None:
        if self.can_provide(benchmark, data_dir):
            normalized_tables = {}
            for table_name, table_path in benchmark.tables.items():
                if isinstance(table_path, list):
                    normalized_tables[table_name] = table_path
                else:
                    normalized_tables[table_name] = [table_path]
            return DataSource(source_type="benchmark_tables", tables=normalized_tables)
        return None


class BenchmarkImplTablesSource:
    def can_provide(self, benchmark: Any, data_dir: Path) -> bool:
        if not hasattr(benchmark, "_impl") or not hasattr(benchmark._impl, "tables"):
            return False

        tables = benchmark._impl.tables
        if not tables or not hasattr(tables, "items") or not callable(tables.items):
            return False

        try:
            iter(tables.items())
        except Exception:
            return False

        return True

    def get_data_source(self, benchmark: Any, data_dir: Path) -> DataSource | None:
        if self.can_provide(benchmark, data_dir):
            normalized_tables = {}
            for table_name, table_path in benchmark._impl.tables.items():
                if isinstance(table_path, list):
                    normalized_tables[table_name] = table_path
                else:
                    normalized_tables[table_name] = [table_path]
            return DataSource(source_type="benchmark_impl_tables", tables=normalized_tables)
        return None


class ManifestFileSource:
    def __init__(
        self,
        platform_name: str = "duckdb",
        table_mode: str = "native",
        platform_config: dict[str, Any] | None = None,
        requested_format: str | None = None,
    ):
        self._platform_name = platform_name
        self._table_mode = table_mode
        self._platform_config = platform_config
        self._requested_format = (
            requested_format.strip().lower() if requested_format and requested_format.strip() else None
        )

    def can_provide(self, benchmark: Any, data_dir: Path) -> bool:
        manifest_path = Path(data_dir) / "_datagen_manifest.json"
        return manifest_path.exists()

    def get_data_source(self, benchmark: Any, data_dir: Path) -> DataSource | None:
        try:
            manifest_path = Path(data_dir) / "_datagen_manifest.json"

            v2_source = self._try_manifest_v2(manifest_path, benchmark, data_dir)
            if v2_source is not None:
                return v2_source

            return self._try_manifest_v1(manifest_path, data_dir)

        except Exception as e:
            logger.debug(f"Failed to load manifest file: {e}")

        return None

    @staticmethod
    def _prefer_platform_defaults(platform_name: str, table_mode: str) -> bool:
        normalized_mode = (table_mode or "native").strip().lower()
        return normalized_mode == "native"

    def _resolve_format_for_table(self, manifest: Any, table_name: str, get_preferred_format: Any) -> str | None:
        if self._requested_format:
            table_formats_obj = manifest.tables.get(table_name)
            available = list((table_formats_obj.formats or {}).keys()) if table_formats_obj else []
            if self._requested_format in available:
                return self._requested_format
        elif not (self._table_mode == "external" and normalize_platform_key(self._platform_name or "") == "athena"):
            table_formats_obj = manifest.tables.get(table_name)
            available = list(table_formats_obj.formats or {}) if table_formats_obj else []
            delimited = [name for name in available if name in DELIMITED_FORMATS]
            if delimited and len(delimited) < len(available):
                return delimited[0]
        return get_preferred_format(
            manifest,
            table_name,
            self._platform_name,
            table_mode=self._table_mode,
            platform_config=self._platform_config,
            prefer_platform_defaults=self._prefer_platform_defaults(self._platform_name, self._table_mode),
        )

    def _try_manifest_v2(self, manifest_path: Path, benchmark: Any, data_dir: Path) -> DataSource | None:
        try:
            from benchbox.core.manifest import ManifestV2, get_files_for_format, get_preferred_format, load_manifest

            manifest = load_manifest(manifest_path)

            if not isinstance(manifest, ManifestV2):
                return None

            mapping = {}
            formats_mapping: dict[str, str] = {}
            table_metadata: dict[str, dict[str, Any]] = {}
            conflicts: dict[str, list[str]] = {}
            preferred_format = None

            for table_name in manifest.tables.keys():
                preferred_format = self._resolve_format_for_table(manifest, table_name, get_preferred_format)

                table_formats_obj = manifest.tables[table_name]
                if preferred_format:
                    files = get_files_for_format(manifest, table_name, preferred_format)
                    if files:
                        mapping[table_name] = [Path(data_dir) / f for f in files]
                        formats_mapping[table_name.lower()] = preferred_format.lower()
                    format_entries = table_formats_obj.formats.get(preferred_format, [])
                    _record_conflicts(conflicts, table_name, format_entries)
                    merged = merge_entry_metadata(format_entries)
                    if merged is not None:
                        table_metadata[table_name.lower()] = merged
                else:
                    for _format_name, format_files in table_formats_obj.formats.items():
                        if format_files:
                            mapping[table_name] = [Path(data_dir) / f.path for f in format_files]
                            formats_mapping[table_name.lower()] = _format_name.lower()
                            _record_conflicts(conflicts, table_name, format_files)
                            merged = merge_entry_metadata(format_files)
                            if merged is not None:
                                table_metadata[table_name.lower()] = merged
                            break

            if mapping:
                quiet_console.print(
                    f"Using data files from _datagen_manifest.json (v2, format: {preferred_format or 'auto'})"
                )
                return DataSource(
                    source_type="manifest_v2",
                    tables=mapping,
                    table_formats=formats_mapping,
                    table_metadata=table_metadata,
                    conflicting_settings=conflicts,
                )

        except ImportError:
            pass
        except Exception as e:
            logger.debug("_try_manifest_v2 failed with non-import error, falling back to v1: %s", e)

        return None

    @staticmethod
    def _try_manifest_v1(manifest_path: Path, data_dir: Path) -> DataSource | None:
        with open(manifest_path, encoding="utf-8") as f:
            manifest_dict = json.load(f)

        tables = manifest_dict.get("tables") or {}
        mapping = {}
        for table, entries in tables.items():
            if entries:
                table_files = []
                for entry in entries:
                    rel = entry.get("path")
                    if rel:
                        table_files.append(Path(data_dir) / rel)
                if table_files:
                    mapping[table] = table_files

        if mapping:
            quiet_console.print("Using data files from _datagen_manifest.json (v1)")
            return DataSource(source_type="manifest", tables=mapping)

        return None

    def read_format_hints(
        self,
        manifest_path: Path,
        benchmark: Any,
        tables: dict[str, Any],
        data: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        if not manifest_path.exists():
            return {}
        try:
            from benchbox.core.manifest import ManifestV2, get_preferred_format, load_manifest

            manifest = load_manifest(manifest_path, data)
            if not isinstance(manifest, ManifestV2):
                return {}
            result: dict[str, str] = {}
            for table_name, table_paths in tables.items():
                loaded = {os.path.abspath(path) for path in normalize_table_paths(table_paths)}
                table_formats = manifest.tables.get(table_name)
                fmt = next(
                    (
                        name
                        for name, entries in (table_formats.formats.items() if table_formats else ())
                        if loaded.intersection(os.path.abspath(manifest_path.parent / entry.path) for entry in entries)
                    ),
                    None,
                ) or self._resolve_format_for_table(manifest, table_name, get_preferred_format)
                if fmt:
                    result[table_name.lower()] = fmt.lower()
            return result
        except Exception:
            return {}

    def read_table_metadata_hints(
        self,
        manifest_path: Path,
        table_names: list[str],
        data: dict[str, Any] | None = None,
        conflicts: dict[str, list[str]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not manifest_path.exists():
            return {}
        try:
            from benchbox.core.manifest import ManifestV2, get_preferred_format, load_manifest

            manifest = load_manifest(manifest_path, data)
            if not isinstance(manifest, ManifestV2):
                return {}
            result: dict[str, dict[str, Any]] = {}
            for table_name in table_names:
                fmt = self._resolve_format_for_table(manifest, table_name, get_preferred_format)
                table_formats_obj = manifest.tables.get(table_name)
                if not table_formats_obj:
                    continue
                entries = table_formats_obj.formats.get(fmt or "", []) if fmt else []
                if not entries:
                    for format_files in table_formats_obj.formats.values():
                        if format_files:
                            entries = format_files
                            break
                if conflicts is not None:
                    _record_conflicts(conflicts, table_name, entries)
                merged = merge_entry_metadata(entries)
                if merged is not None:
                    result[table_name.lower()] = merged
            return result
        except Exception:
            return {}


CheckedSource = tuple[Any, Path, DataSource]
_CHECKED_SOURCE: ContextVar[CheckedSource | None] = ContextVar("benchbox_checked_source", default=None)


@contextmanager
def loading_from(checked: CheckedSource | None) -> Iterator[None]:
    token = _CHECKED_SOURCE.set(checked)
    try:
        yield
    finally:
        _CHECKED_SOURCE.reset(token)


class DataSourceResolver:
    def __init__(
        self,
        platform_name: str | None = None,
        table_mode: str | None = None,
        platform_config: dict[str, Any] | None = None,
        requested_format: str | None = None,
    ):
        self._manifest_source = ManifestFileSource(
            platform_name=platform_name or "duckdb",
            table_mode=table_mode or "native",
            platform_config=platform_config,
            requested_format=requested_format,
        )

        self.providers = [
            BenchmarkTablesSource(),
            BenchmarkImplTablesSource(),
            self._manifest_source,
        ]

    def get_manifest_data_source(self, benchmark: Any, data_dir: Path) -> DataSource | None:
        return self._manifest_source.get_data_source(benchmark, data_dir)

    @staticmethod
    def _normalize_paths(table_paths: Any) -> list[Path]:
        return normalize_table_paths(table_paths)

    @staticmethod
    def _get_case_insensitive(mapping: dict[str, Any], key: str) -> Any:
        return mapping.get(key, mapping.get(key.lower()))

    @staticmethod
    def _infer_format_from_paths(paths: set[Path]) -> str | None:
        inferred = [get_data_extension(path) for path in sorted(paths)]
        inferred = [ext[1:] for ext in inferred if ext]
        return inferred[0] if inferred else None

    def _select_manifest_override_tables(
        self,
        source: DataSource,
        benchmark: Any,
        data_dir: Path,
    ) -> None:
        if source.source_type not in {"benchmark_tables", "benchmark_impl_tables"}:
            return

        platform_name = str(getattr(self._manifest_source, "_platform_name", "") or "").strip().lower()
        table_mode = str(getattr(self._manifest_source, "_table_mode", "native") or "native").strip().lower()

        if platform_name == "athena" and table_mode == "external":
            selector = lambda paths: any(path.suffix.lower() != ".parquet" for path in paths)
        elif platform_name == "redshift" and table_mode != "external":
            selector = lambda paths: any(path.exists() and path.is_dir() for path in paths)
        elif platform_name == "bigquery" and table_mode == "native":
            selector = lambda paths: bool(paths)
        else:
            return

        manifest_source = None
        for table_name, table_paths in list(source.tables.items()):
            if not selector(self._normalize_paths(table_paths)):
                continue

            if manifest_source is None:
                manifest_source = self.get_manifest_data_source(benchmark, data_dir)
                if manifest_source is None or not manifest_source.tables:
                    return

            replacement = self._get_case_insensitive(manifest_source.tables, table_name)
            if replacement is None:
                continue

            if platform_name == "bigquery":
                current_paths = set(self._normalize_paths(table_paths))
                replacement_paths = set(self._normalize_paths(replacement))
                replacement_format = self._get_case_insensitive(manifest_source.table_formats, table_name)
                if replacement_format is None:
                    replacement_format = self._infer_format_from_paths(replacement_paths)
                if replacement_format != "tbl" or not current_paths < replacement_paths:
                    continue

            source.tables[table_name] = replacement
            replacement_format = self._get_case_insensitive(manifest_source.table_formats, table_name)
            if replacement_format is None and platform_name == "bigquery":
                replacement_format = self._infer_format_from_paths(set(self._normalize_paths(replacement)))
            if replacement_format:
                source.table_formats[table_name.lower()] = str(replacement_format).lower()

    def _parquet_loader_source(self, benchmark: Any, data_dir: Path) -> DataSource | None:
        platform_name = self._manifest_source._platform_name
        if self._manifest_source._table_mode == "external" or _parquet_loader_key(platform_name) is None:
            return None
        recorded = manifest_parquet_files(platform_name, Path(data_dir)) or {}
        names = list(recorded) or list(getattr(benchmark, "tables", None) or {})
        files = parquet_loader_files(platform_name, Path(data_dir), names) or {}
        tables = {table: paths for table, paths in files.items() if paths}
        return DataSource(source_type="parquet_loader", tables=tables) if tables else None

    def resolve(self, benchmark: Any, data_dir: Path, manifest_data: dict[str, Any] | None = None) -> DataSource | None:
        checked = _CHECKED_SOURCE.get()
        if checked is not None and checked[0] is benchmark and checked[1] == Path(data_dir):
            source = checked[2]
        else:
            source = self.locate(benchmark, data_dir, manifest_data)
        platform = str(self._manifest_source._platform_name or "")
        key = normalize_platform_key(platform)
        if source is not None and self._manifest_source._table_mode != "external" and key != "databricks":
            for table, listed in source.tables.items():
                require_native_sources(table, listed, platform=platform, loads_cloud_files=key == "bigquery")
        return source

    def locate(self, benchmark: Any, data_dir: Path, manifest_data: dict[str, Any] | None = None) -> DataSource | None:
        source = self._parquet_loader_source(benchmark, data_dir)
        for provider in self.providers:
            if source:
                break
            source = provider.get_data_source(benchmark, data_dir)

        if source is None:
            return None

        manifest_path = Path(data_dir) / "_datagen_manifest.json"
        table_names = list(source.tables.keys())
        if not source.table_formats:
            source.table_formats = self._manifest_source.read_format_hints(
                manifest_path, benchmark, source.tables, manifest_data
            )
        if not source.table_metadata:
            source.table_metadata = self._manifest_source.read_table_metadata_hints(
                manifest_path, table_names, manifest_data, source.conflicting_settings
            )

        self._select_manifest_override_tables(source, benchmark, data_dir)
        listed = {table: self._normalize_paths(paths) for table, paths in source.tables.items()}
        refuse_repeated_sources(listed)
        require_hive_parquet_support(getattr(self._manifest_source, "_platform_name", None), listed)

        return source


def manifest_parquet_files(platform: str, data_dir: Path) -> dict[str, list[Path]] | None:
    manifest_path = data_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    manifest = json.loads(manifest_path.read_bytes())
    files = {
        table: [
            data_dir / entry["path"]
            for entry in get_table_files(manifest, table, "parquet")
            if str(entry["path"]).endswith(".parquet")
        ]
        for table in manifest.get("tables", {})
    }
    refuse_repeated_sources(files)
    require_hive_parquet_support(platform, files)
    return files


def _manifest_delimited_files(data_dir: Path, table: str) -> list[Path]:
    listed = json.loads((data_dir / MANIFEST_FILENAME).read_bytes())["tables"][table]
    if isinstance(listed, list):
        entries = listed
    else:
        formats = listed.get("formats") or {}
        entries = next((files for name, files in formats.items() if files and name in DELIMITED_FORMATS), [])
    return [data_dir / entry["path"] for entry in entries]


def _parquet_loader_key(platform: Any) -> str | None:
    if not isinstance(platform, str):
        return None
    key = re.sub(r"[^a-z]", "", normalize_platform_key(platform))
    return key if key in {"motherduck", "snowparkconnect"} else None


def parquet_loader_files(platform: str, data_dir: Path, tables: Iterable[str]) -> dict[str, list[Path]] | None:
    key = _parquet_loader_key(platform)
    if key is None:
        return None
    recorded = manifest_parquet_files(platform, data_dir)
    if key == "motherduck":
        return recorded if recorded is not None else {path.stem: [path] for path in sorted(data_dir.glob("*.parquet"))}
    listed = recorded or {}
    return {
        table: listed[table] or _manifest_delimited_files(data_dir, table)
        if table in listed
        else [*data_dir.glob(f"{table}.*"), *data_dir.glob(f"{table}/*.parquet")]
        for table in tables
    }


def resolve_adapter_data_source(adapter: Any, benchmark: Any, data_dir: Path) -> DataSource:
    resolver = DataSourceResolver(
        platform_name=adapter.platform_name,
        table_mode=adapter.table_mode,
        platform_config=adapter.platform_config,
        requested_format=adapter.requested_table_format,
    )
    data_source = resolver.resolve(benchmark, data_dir)
    if not data_source or not data_source.tables:
        raise ValueError("No data files found. Ensure benchmark.generate_data() was called first.")
    return data_source


class CompressionHandler(ABC):
    @abstractmethod
    @contextmanager
    def open(self, file_path: Path, newline: str | None = None, encoding: str = "utf-8") -> Iterator[Any]:
        pass


class GzipHandler(CompressionHandler):
    @contextmanager
    def open(self, file_path: Path, newline: str | None = None, encoding: str = "utf-8") -> Iterator[Any]:
        with gzip.open(file_path, "rt", encoding=encoding, newline=newline) as f:
            yield f


class Bzip2Handler(CompressionHandler):
    @contextmanager
    def open(self, file_path: Path, newline: str | None = None, encoding: str = "utf-8") -> Iterator[Any]:
        with bz2.open(file_path, "rt", newline=newline, encoding=encoding) as f:
            yield f


def _require_zstd_cli(file_path: Path) -> None:
    if shutil.which("zstd") is None:
        raise DataLoadingError(
            f"Cannot load zstd-compressed file '{file_path.name}': the 'zstd' command was not found "
            "on PATH. Install it (e.g. 'brew install zstd' or 'apt-get install zstd') or regenerate "
            "uncompressed data."
        )


class ZstdHandler(CompressionHandler):
    def __init__(self, adapter: Any = None):
        self.adapter = adapter

    @contextmanager
    def open(self, file_path: Path, newline: str | None = None, encoding: str = "utf-8") -> Iterator[Any]:
        _require_zstd_cli(file_path)

        if self.adapter and hasattr(self.adapter, "log_verbose"):
            self.adapter.log_verbose(f"Decompressing {file_path.name} using system zstd command...")

        temp_fd, temp_file_path = tempfile.mkstemp(suffix=".csv")
        os.close(temp_fd)

        try:
            with open(temp_file_path, "wb") as temp_file:
                subprocess.run(
                    ["zstd", "-d", str(file_path), "-c"],
                    stdout=temp_file,
                    check=True,
                )

            if self.adapter and hasattr(self.adapter, "log_very_verbose"):
                self.adapter.log_very_verbose(f"Decompressed to temporary file: {temp_file_path}")

            with open(temp_file_path, encoding=encoding, newline=newline) as f:
                yield f

        finally:
            with contextlib.suppress(Exception):
                os.unlink(temp_file_path)


class NoCompressionHandler(CompressionHandler):
    @contextmanager
    def open(self, file_path: Path, newline: str | None = None, encoding: str = "utf-8") -> Iterator[Any]:
        with open(file_path, encoding=encoding, newline=newline) as f:
            yield f


def _resolve_table_schema(schema: Any, table_name: str) -> Any:
    if not isinstance(schema, dict):
        return {}
    return schema.get(table_name, schema.get(table_name.lower(), {}))


def _schema_table_columns(table_schema: Any) -> list[Any] | None:
    if isinstance(table_schema, dict):
        columns = table_schema.get("columns")
    else:
        columns = getattr(table_schema, "columns", None)
    return columns if isinstance(columns, list) else None


class SchemaInspector:
    @staticmethod
    def get_column_count(benchmark: Any, table_name: str, file_handle: Any, delimiter: str) -> int | None:
        schema = benchmark.get_schema() if hasattr(benchmark, "get_schema") else {}
        table_schema = _resolve_table_schema(schema, table_name)

        columns = _schema_table_columns(table_schema)
        if columns is not None:
            return len(columns)

        first_line = file_handle.readline().rstrip("\r\n")
        file_handle.seek(0)
        return len(first_line.split(delimiter)) if first_line else None


_TEXT_TYPE_PREFIXES = ("CHAR", "VARCHAR", "NCHAR", "NVARCHAR", "TEXT", "STRING", "CLOB", "BPCHAR", "CHARACTER")


def _column_field(column: Any, key: str) -> Any:
    if isinstance(column, dict):
        return column.get(key)
    return getattr(column, key, None)


def _is_text_type(type_name: Any) -> bool:
    return isinstance(type_name, str) and type_name.strip().upper().startswith(_TEXT_TYPE_PREFIXES)


def resolve_null_columns(
    benchmark: Any, table_name: str, column_count: int, *, include_text: bool
) -> list[bool] | None:
    schema = benchmark.get_schema() if hasattr(benchmark, "get_schema") else {}
    columns = _schema_table_columns(_resolve_table_schema(schema, table_name))
    if columns is None or len(columns) != column_count:
        return None

    mask: list[bool] = []
    for column in columns:
        nullable = _column_field(column, "nullable")
        if nullable is None:
            nullable = not _column_field(column, "primary_key")
        text = _is_text_type(_column_field(column, "type"))
        mask.append(bool(nullable) and (include_text or not text))
    return mask if any(mask) else None


class RowBatchProcessor:
    def __init__(self, batch_size: int = 1000):
        self.batch_size = batch_size

    def process_file(
        self,
        file_handle: Any,
        delimiter: str,
        column_count: int,
        null_columns: Sequence[bool] | None = None,
        null_token: str = "",
        quote: str | None = None,
        has_header: bool = False,
    ) -> Iterator[tuple[list[tuple], int]]:
        batch_data = []
        row_count = 0
        null_indexes = [i for i, flag in enumerate(null_columns) if flag] if null_columns else []

        records = self._iter_records(file_handle, delimiter, quote)
        if has_header:
            next(records, None)

        for fields in records:
            while len(fields) < column_count:
                fields.append("")

            fields = fields[:column_count]

            for index in null_indexes:
                if fields[index] == null_token:
                    fields[index] = None

            batch_data.append(tuple(fields))
            row_count += 1

            if len(batch_data) >= self.batch_size:
                yield (batch_data, row_count)
                batch_data = []

        if batch_data:
            yield (batch_data, row_count)

    @staticmethod
    def _iter_records(file_handle: Any, delimiter: str, quote: str | None) -> Iterator[list[Any]]:
        if quote:
            for record in csv.reader(file_handle, delimiter=delimiter, quotechar=quote, doublequote=True):
                if record:
                    yield record
            return
        for line in file_handle:
            line = line.rstrip("\r\n")
            if line:
                yield line.split(delimiter)


class FileFormatHandler(ABC):
    @abstractmethod
    def get_delimiter(self) -> str:
        pass

    @abstractmethod
    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        pass

    def load_table_bulk(
        self,
        table_name: str,
        file_paths: list[Path],
        connection: Any,
        benchmark: Any,
        logger: Any,
    ) -> int:
        total = 0
        for file_path in file_paths:
            total += self.load_table(table_name, file_path, connection, benchmark, logger)
        return total


class DelimitedFileHandler(FileFormatHandler):
    def __init__(
        self,
        delimiter: str,
        null_marker: str | None = None,
        quote: str | None = None,
        has_header: bool = False,
    ):
        self.delimiter_char = delimiter
        self.null_marker = null_marker
        self.quote = quote
        self.has_header = has_header

    def get_delimiter(self) -> str:
        return self.delimiter_char

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        compression_handler = FileFormatRegistry.get_compression_handler(file_path)

        with compression_handler.open(file_path, newline="" if self.quote else None) as f:
            column_count = SchemaInspector.get_column_count(benchmark, validated_table, f, self.delimiter_char)

            if column_count is None:
                logger.debug(f"Could not determine column count for {validated_table}")
                return 0

            placeholders = ",".join(["?" for _ in range(column_count)])
            insert_sql = f"INSERT INTO {validated_table} VALUES ({placeholders})"

            processor = RowBatchProcessor()
            total_rows = 0
            null_columns = resolve_null_columns(
                benchmark,
                validated_table,
                column_count,
                include_text=self.null_marker is not None,
            )

            for batch_data, current_count in processor.process_file(
                f,
                self.delimiter_char,
                column_count,
                null_columns,
                self.null_marker if self.null_marker is not None else "",
                self.quote,
                self.has_header,
            ):
                connection.executemany(insert_sql, batch_data)
                total_rows = current_count

            return total_rows


DUCKDB_NO_NULL_CONVERSION_SENTINEL = "__NULL__"


class DuckDBNativeHandler(FileFormatHandler):
    def __init__(
        self,
        delimiter: str,
        adapter: Any,
        benchmark: Any,
        null_marker: str | None = "",
        has_header: bool | None = None,
    ):
        self.delimiter_char = delimiter
        self.adapter = adapter
        self.benchmark = benchmark
        self.null_marker = null_marker
        self.has_header = has_header

    def _header_option(self) -> str:
        return f"header={str(bool(self.has_header)).lower()}"

    def get_delimiter(self) -> str:
        return self.delimiter_char

    def _get_csv_config(self, table_name: str) -> str:
        config_parts = [self._header_option(), "auto_detect=true", "ignore_errors=true"]

        if hasattr(self.benchmark, "get_csv_loading_config"):
            try:
                benchmark_config = self.benchmark.get_csv_loading_config(table_name)
                if benchmark_config:
                    config_parts = list(benchmark_config)
                    if self.has_header is not None:
                        config_parts = [p for p in config_parts if not p.strip().lower().startswith("header=")]
                        config_parts.insert(0, self._header_option())
            except Exception:
                pass

        return ",\n                                ".join(config_parts)

    def _pipe_nullstr_config(self) -> str:
        null_marker = self.null_marker
        if null_marker is None:
            null_marker = DUCKDB_NO_NULL_CONVERSION_SENTINEL
        return f"nullstr='{escape_sql_string_literal(null_marker)}'"

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")
        source = duckdb_csv_source([file_path])

        if self.delimiter_char == "|":
            result = connection.execute(
                f"SELECT name FROM pragma_table_info('{validated_table}') ORDER BY cid"
            ).fetchall()
            col_names = [row[0] for row in result] if result else []

            if col_names:
                trailing = has_trailing_delimiter(file_path, "|", col_names)
                all_names = get_column_names_with_trailing(col_names, trailing)
                names_param = ", ".join([f"'{col}'" for col in all_names])
                select_cols = ", ".join([f'"{col}"' for col in col_names])
                insert_sql = f"""
                    INSERT INTO {validated_table}
                    SELECT {select_cols} FROM read_csv({source},
                        delim='|',
                        {self._header_option()},
                        {self._pipe_nullstr_config()},
                        hive_partitioning=false,
                        ignore_errors=true,
                        null_padding=true,
                        names=[{names_param}]
                    )
                """
            else:
                insert_sql = f"""
                    INSERT INTO {validated_table}
                    SELECT * FROM read_csv({source},
                        delim='|',
                        {self._header_option()},
                        {self._pipe_nullstr_config()},
                        hive_partitioning=false,
                        ignore_errors=true,
                        auto_detect=true
                    )
                """
        else:
            csv_config = self._get_csv_config(validated_table)
            insert_sql = f"""
                INSERT INTO {validated_table}
                SELECT * FROM read_csv({source},
                    {csv_config}, hive_partitioning=false
                )
            """

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            self.adapter.capture_sql(insert_sql, "load_data", validated_table)
            return 1000
        else:
            before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            connection.execute(insert_sql)
            after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            return after - before

    def load_table_bulk(
        self,
        table_name: str,
        file_paths: list[Path],
        connection: Any,
        benchmark: Any,
        logger: Any,
    ) -> int:
        if len(file_paths) == 1:
            return self.load_table(table_name, file_paths[0], connection, benchmark, logger)

        validated_table = validate_sql_identifier(table_name, "table name")
        source = duckdb_csv_source(file_paths)

        if self.delimiter_char == "|":
            result = connection.execute(
                f"SELECT name FROM pragma_table_info('{validated_table}') ORDER BY cid"
            ).fetchall()
            col_names = [row[0] for row in result] if result else []

            if col_names:
                trailing = has_trailing_delimiter(file_paths[0], "|", col_names)
                all_names = get_column_names_with_trailing(col_names, trailing)
                names_param = ", ".join([f"'{col}'" for col in all_names])
                select_cols = ", ".join([f'"{col}"' for col in col_names])
                insert_sql = f"""
                    INSERT INTO {validated_table}
                    SELECT {select_cols} FROM read_csv({source},
                        delim='|',
                        {self._header_option()},
                        {self._pipe_nullstr_config()},
                        hive_partitioning=false,
                        ignore_errors=true,
                        null_padding=true,
                        names=[{names_param}]
                    )
                """
            else:
                insert_sql = f"""
                    INSERT INTO {validated_table}
                    SELECT * FROM read_csv({source},
                        delim='|',
                        {self._header_option()},
                        {self._pipe_nullstr_config()},
                        hive_partitioning=false,
                        ignore_errors=true,
                        auto_detect=true
                    )
                """
        else:
            csv_config = self._get_csv_config(validated_table)
            insert_sql = f"""
                INSERT INTO {validated_table}
                SELECT * FROM read_csv({source},
                    {csv_config}, hive_partitioning=false
                )
            """

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            self.adapter.capture_sql(insert_sql, "load_data_bulk", validated_table)
            return 1000 * len(file_paths)
        else:
            before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            connection.execute(insert_sql)
            after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            return after - before


class ParquetFileHandler(FileFormatHandler):
    _LOAD_SAVEPOINT = "benchbox_parquet_load"

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        try:
            import pyarrow.parquet as pq
        except ImportError as e:
            raise RuntimeError("pyarrow is required for Parquet loading") from e

        connection.execute(f"SAVEPOINT {self._LOAD_SAVEPOINT}")
        savepoint_active = True
        try:
            parquet_file = pq.ParquetFile(file_path)
            column_names = parquet_file.schema_arrow.names
            validated_columns = [validate_sql_identifier(col, "column name") for col in column_names]
            placeholders = ",".join(["?" for _ in validated_columns])
            columns_str = ",".join(validated_columns)

            insert_sql = f"INSERT INTO {validated_table} ({columns_str}) VALUES ({placeholders})"

            batch_size = 1000
            row_count = 0
            for batch in parquet_file.iter_batches(batch_size=batch_size):
                data_tuples = [tuple(row[col] for col in column_names) for row in batch.to_pylist()]
                if data_tuples:
                    connection.executemany(insert_sql, data_tuples)
                    row_count += len(data_tuples)

            connection.execute(f"RELEASE SAVEPOINT {self._LOAD_SAVEPOINT}")
            savepoint_active = False
            return row_count
        except Exception:
            if savepoint_active:
                connection.execute(f"ROLLBACK TO SAVEPOINT {self._LOAD_SAVEPOINT}")
                connection.execute(f"RELEASE SAVEPOINT {self._LOAD_SAVEPOINT}")
            raise


class DuckDBParquetHandler(FileFormatHandler):
    def __init__(self, adapter: Any):
        self.adapter = adapter

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        insert_sql = (
            self._hive_insert(validated_table, [file_path], connection)
            or f"""
            INSERT INTO {validated_table}
            SELECT * FROM read_parquet({duckdb_path_literal(file_path)}, hive_partitioning=false)
        """
        )

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            self.adapter.capture_sql(insert_sql, "load_data", validated_table)
            return 1000
        else:
            before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            connection.execute(insert_sql)
            after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            return after - before

    def load_table_bulk(
        self,
        table_name: str,
        file_paths: list[Path],
        connection: Any,
        benchmark: Any,
        logger: Any,
    ) -> int:
        if len(file_paths) == 1:
            return self.load_table(table_name, file_paths[0], connection, benchmark, logger)

        validated_table = validate_sql_identifier(table_name, "table name")
        paths_array = duckdb_path_list(file_paths)
        insert_sql = (
            self._hive_insert(validated_table, file_paths, connection)
            or f"INSERT INTO {validated_table} SELECT * FROM read_parquet({paths_array}, hive_partitioning=false)"
        )

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            self.adapter.capture_sql(insert_sql, "load_data_bulk", validated_table)
            return 1000 * len(file_paths)
        else:
            before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            connection.execute(insert_sql)
            after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            return after - before

    @staticmethod
    def _hive_insert(validated_table: str, file_paths: list[Path], connection: Any) -> str | None:
        if not hive_partition_keys(file_paths[0]):
            return None
        columns = {row[0]: row[1] for row in connection.execute(f"DESCRIBE {validated_table}").fetchall()}
        select = hive_parquet_select(file_paths, columns)
        return None if select is None else f"INSERT INTO {validated_table} {select}"


def _connection_accepts_arrow(connection: Any) -> bool:
    try:
        import duckdb
    except ImportError:
        return False
    return isinstance(connection, duckdb.DuckDBPyConnection)


def insert_arrow_table(connection: Any, validated_table: str, arrow_table: Any) -> int:
    row_count = arrow_table.num_rows
    if row_count == 0:
        return 0

    column_names = arrow_table.schema.names
    validated_columns = [validate_sql_identifier(col, "column name") for col in column_names]
    columns_str = ",".join(validated_columns)

    if _connection_accepts_arrow(connection):
        view_name = f"_benchbox_arrow_{uuid.uuid4().hex[:12]}"
        finish_unfinished_result(connection)
        connection.register(view_name, arrow_table)
        try:
            connection.execute(f"INSERT INTO {validated_table} ({columns_str}) SELECT {columns_str} FROM {view_name}")
        finally:
            connection.unregister(view_name)
        return row_count

    placeholders = ",".join(["?" for _ in validated_columns])
    insert_sql = f"INSERT INTO {validated_table} ({columns_str}) VALUES ({placeholders})"
    data_tuples = [tuple(row[col] for col in column_names) for row in arrow_table.to_pylist()]
    batch_size = 1000
    for i in range(0, len(data_tuples), batch_size):
        connection.executemany(insert_sql, data_tuples[i : i + batch_size])
    return row_count


def open_delta_table(file_path: Path) -> Any:
    try:
        from deltalake import DeltaTable
    except ImportError as e:
        raise RuntimeError(
            "Delta Lake support requires the 'deltalake' package. "
            "Install it with: uv add deltalake --optional table-formats"
        ) from e

    return DeltaTable(str(file_path))


class DeltaFileHandler(FileFormatHandler):
    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        arrow_table = open_delta_table(file_path).to_pyarrow_table()
        row_count = arrow_table.num_rows

        if row_count == 0:
            return 0

        return insert_arrow_table(connection, validated_table, arrow_table)


class DuckDBDeltaHandler(FileFormatHandler):
    def __init__(self, adapter: Any):
        self.adapter = adapter

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")
        escaped_path = escape_sql_string_literal(str(file_path))

        try:
            connection.execute("INSTALL delta")
            connection.execute("LOAD delta")
        except Exception:
            pass

        insert_sql = f"""
            INSERT INTO {validated_table}
            SELECT * FROM delta_scan('{escaped_path}')
        """

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            self.adapter.capture_sql(insert_sql, "load_data", validated_table)
            return 1000
        else:
            before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            connection.execute(insert_sql)
            after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            return after - before


class DuckLakeFileHandler(FileFormatHandler):
    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        try:
            import duckdb
        except ImportError as e:
            raise RuntimeError("DuckLake support requires DuckDB. Install it with: uv add duckdb") from e

        metadata_path = file_path / "metadata.ducklake"
        data_path = file_path / "data"

        if not metadata_path.exists():
            raise RuntimeError(f"DuckLake catalog not found at {metadata_path}")

        temp_conn = duckdb.connect(":memory:")
        try:
            temp_conn.execute("INSTALL ducklake")
            temp_conn.execute("LOAD ducklake")

            temp_conn.execute(f"ATTACH 'ducklake:{metadata_path}' AS ducklake_db (DATA_PATH '{data_path}')")

            arrow_table = fetch_duckdb_arrow_table(
                temp_conn, f"SELECT * FROM ducklake_db.main.{validated_table}", duckdb.__version__
            )

            row_count = arrow_table.num_rows

            if row_count == 0:
                return 0

            return insert_arrow_table(connection, validated_table, arrow_table)

        finally:
            temp_conn.close()


class DuckDBDuckLakeHandler(FileFormatHandler):
    def __init__(self, adapter: Any):
        self.adapter = adapter

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        metadata_path = file_path / "metadata.ducklake"
        data_path = file_path / "data"

        if not metadata_path.exists():
            raise RuntimeError(f"DuckLake catalog not found at {metadata_path}")

        try:
            connection.execute("INSTALL ducklake")
            connection.execute("LOAD ducklake")
        except Exception:
            pass

        catalog_alias = f"ducklake_{uuid.uuid4().hex[:8]}"

        escaped_metadata = escape_sql_string_literal(str(metadata_path))
        escaped_data_path = escape_sql_string_literal(str(data_path))

        try:
            connection.execute(
                f"ATTACH 'ducklake:{escaped_metadata}' AS {catalog_alias} (DATA_PATH '{escaped_data_path}')"
            )

            insert_sql = f"""
                INSERT INTO {validated_table}
                SELECT * FROM {catalog_alias}.main.{validated_table}
            """

            if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
                self.adapter.capture_sql(insert_sql, "load_data", validated_table)
                return 1000
            else:
                before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
                connection.execute(insert_sql)
                after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
                return after - before

        finally:
            try:
                connection.execute(f"DETACH {catalog_alias}")
            except Exception:
                pass


class IcebergFileHandler(FileFormatHandler):
    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        arrow_table = open_iceberg_directory(file_path).scan().to_arrow()

        if arrow_table.num_rows == 0:
            return 0

        return insert_arrow_table(connection, validated_table, arrow_table)


class VortexFileHandler(FileFormatHandler):
    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        try:
            import vortex
        except ImportError as e:
            raise RuntimeError(
                "Vortex format support requires the 'vortex' package. "
                "Install it with: uv add vortex-data --optional table-formats"
            ) from e

        io_module = getattr(vortex, "io", None)
        read_vortex = getattr(io_module, "read", None)
        if not callable(read_vortex):
            open_vortex = getattr(vortex, "open", None)
            if callable(open_vortex):
                read_vortex = open_vortex

        if not callable(read_vortex):
            providers = importlib_metadata.packages_distributions().get("vortex", [])
            provider_text = f" Found provider(s): {', '.join(providers)}." if providers else ""
            raise RuntimeError(
                "Installed 'vortex' module is incompatible with BenchBox Vortex loading."
                " Install compatible bindings with: uv add vortex-data --optional table-formats."
                f"{provider_text}"
            )

        vortex_array = read_vortex(str(file_path))
        arrow_table = vortex_array.to_arrow()
        row_count = arrow_table.num_rows

        if row_count == 0:
            return 0

        return insert_arrow_table(connection, validated_table, arrow_table)


class DuckDBVortexHandler(FileFormatHandler):
    def __init__(self, adapter: Any):
        self.adapter = adapter

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        try:
            connection.execute("INSTALL vortex")
            connection.execute("LOAD vortex")
        except Exception:
            logger.debug("DuckDB vortex extension not available, falling back to generic handler")
            return VortexFileHandler().load_table(table_name, file_path, connection, benchmark, logger)

        insert_sql = f"""
            INSERT INTO {validated_table}
            SELECT * FROM read_vortex({duckdb_path_literal(file_path)})
        """

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            self.adapter.capture_sql(insert_sql, "load_data", validated_table)
            return 1000
        else:
            before = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            try:
                connection.execute(insert_sql)
            except Exception:
                logger.debug("DuckDB read_vortex could not read the file, falling back to generic handler")
                return VortexFileHandler().load_table(table_name, file_path, connection, benchmark, logger)
            after = connection.execute(f"SELECT COUNT(*) FROM {validated_table}").fetchone()[0]
            return after - before


_CLICKHOUSE_INSERT_CHUNK_BYTES = 8 * 1024 * 1024
_CLICKHOUSE_CSV_INSERT_SETTINGS = {
    "input_format_csv_allow_variable_number_of_columns": 1,
    "input_format_csv_trim_whitespaces": 0,
    "date_time_input_format": "best_effort",
}


def _file_byte_chunks(file_path: Path) -> Iterator[bytes]:
    with _open_binary_stream(file_path, FileFormatRegistry.get_compression_handler(file_path)) as source:
        while chunk := source.read(_CLICKHOUSE_INSERT_CHUNK_BYTES):
            yield chunk


def file_contains_byte(file_path: Path, needle: bytes) -> bool:
    return any(needle in chunk for chunk in _file_byte_chunks(file_path))


class ClickHouseNativeHandler(FileFormatHandler):
    def __init__(self, delimiter: str, adapter: Any, benchmark: Any, *, has_header: bool = False):
        self.delimiter_char = delimiter
        self.adapter = adapter
        self.benchmark = benchmark
        self.has_header = has_header

    def get_delimiter(self) -> str:
        return self.delimiter_char

    def _uses_client_insert(self) -> bool:
        return getattr(self.adapter, "deployment_mode", None) in ("server", "cloud")

    def _server_insert_block_size(self) -> int:
        value = getattr(self.adapter, "insert_block_size", 65536)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value == 1000:
            raise DataLoadingError("ClickHouse server insert_block_size must be a positive integer other than 1000")
        return value

    def _get_csv_loading_config(self, table_name: str) -> dict[str, str]:
        config = {"delimiter": self.delimiter_char, "format": "CSVWithNames" if self.has_header else "CSV"}

        if hasattr(self.benchmark, "get_csv_loading_config"):
            try:
                benchmark_config_list = self.benchmark.get_csv_loading_config(table_name)
                if benchmark_config_list:
                    for config_item in benchmark_config_list:
                        normalized_item = config_item.lower()
                        if "delim=" in normalized_item:
                            delim_part = config_item.split("delim=")[1].strip("'\"")
                            config["delimiter"] = delim_part
                        elif "header=true" in normalized_item:
                            config["format"] = "CSVWithNames"
                        elif "header=false" in normalized_item:
                            config["format"] = "CSV"
            except Exception:
                pass

        return config

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        try:
            if self._uses_client_insert():
                return self._load_via_client_insert(validated_table, [file_path], connection)

            with _glob_free_path(file_path) as literal_path:
                escaped_path = escape_sql_string_literal(str(literal_path))

                base_ext = FileFormatRegistry.get_base_data_extension(file_path)
                if base_ext == ".parquet":
                    load_query = f"""
                        INSERT INTO {validated_table}
                        SELECT * FROM file('{escaped_path}', 'Parquet')
                    """
                else:
                    csv_config = self._get_csv_loading_config(validated_table)
                    delimiter = csv_config["delimiter"]
                    csv_format = csv_config["format"]

                    if delimiter == ",":
                        load_query = f"""
                            INSERT INTO {validated_table}
                            SELECT * FROM file('{escaped_path}', '{csv_format}')
                        """
                    else:
                        escaped_delimiter = escape_sql_string_literal(delimiter)
                        load_query = f"""
                            INSERT INTO {validated_table}
                            SELECT * FROM file('{escaped_path}', '{csv_format}')
                            SETTINGS format_csv_delimiter='{escaped_delimiter}'
                        """

                before_result = connection.execute(f"SELECT COUNT(*) FROM {validated_table}")
                before = before_result[0][0] if before_result and before_result[0] else 0
                connection.execute(load_query)
                after_result = connection.execute(f"SELECT COUNT(*) FROM {validated_table}")
                after = after_result[0][0] if after_result and after_result[0] else 0

                return after - before

        except Exception as e:
            logger.error(f"ClickHouse file loading failed: {e}")
            raise

    def _load_via_client_insert(self, validated_table: str, file_paths: list[Path], connection: Any) -> int:
        row_count = 0
        try:
            if FileFormatRegistry.get_base_data_extension(file_paths[0]) == ".parquet":
                expected_rows = self._expected_parquet_rows(validated_table, file_paths)
                if expected_rows == 0:
                    return 0
                insert_format = "Parquet"
                settings: dict[str, Any] = {"input_format_parquet_allow_missing_columns": 0}
            else:
                expected_rows = None
                csv_config = self._get_csv_loading_config(validated_table)
                insert_format = csv_config["format"]
                settings = {**_CLICKHOUSE_CSV_INSERT_SETTINGS, "format_csv_delimiter": csv_config["delimiter"]}
            settings["max_insert_block_size"] = self._server_insert_block_size()
            record_load_settings = getattr(self.adapter, "record_load_settings", None)
            if record_load_settings is not None:
                record_load_settings(insert_format, settings)
            for file_path in file_paths:
                if file_path.stat().st_size == 0:
                    continue
                columns = self._insert_columns(file_path, insert_format, settings.get("format_csv_delimiter"))
                chunks = _file_byte_chunks(file_path)
                row_count += connection.insert_stream(validated_table, insert_format, chunks, settings, columns=columns)
            if expected_rows is not None and row_count != expected_rows:
                raise DataLoadingError(f"inserted {row_count:,} row(s), expected {expected_rows:,}")
            return row_count
        except ClickHouseServerLoadError:
            raise
        except Exception as exc:
            raise ClickHouseServerLoadError(validated_table, file_paths, row_count, exc) from exc

    @staticmethod
    def _insert_columns(file_path: Path, insert_format: str, delimiter: str | None) -> list[str] | None:
        if insert_format == "Parquet":
            import pyarrow.parquet as pq

            names = pq.ParquetFile(file_path).schema_arrow.names
        elif insert_format == "CSVWithNames":
            import csv

            with _open_binary_stream(file_path, FileFormatRegistry.get_compression_handler(file_path)) as source:
                header = source.readline().decode("utf-8").rstrip("\r\n")
            names = next(csv.reader([header], delimiter=delimiter or ","), [])
        else:
            return None
        return [validate_sql_identifier(name.strip(), "column name") for name in names if name.strip()]

    @staticmethod
    def _expected_parquet_rows(validated_table: str, file_paths: list[Path]) -> int:
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError("pyarrow is required for Parquet loading") from exc

        column_names = pq.ParquetFile(file_paths[0]).schema_arrow.names
        expected_rows = 0
        for file_path in file_paths:
            parquet_file = pq.ParquetFile(file_path)
            if parquet_file.schema_arrow.names != column_names:
                raise DataLoadingError(
                    f"ClickHouse Parquet shards for {validated_table!r} have different columns: {file_path}"
                )
            expected_rows += parquet_file.metadata.num_rows if parquet_file.metadata is not None else 0
        return expected_rows

    def load_table_bulk(
        self,
        table_name: str,
        file_paths: list[Path],
        connection: Any,
        benchmark: Any,
        logger: Any,
    ) -> int:
        if self._uses_client_insert():
            if not file_paths:
                return 0
            validated_table = validate_sql_identifier(table_name, "table name")
            base_extensions = {FileFormatRegistry.get_base_data_extension(path) for path in file_paths}
            if len(base_extensions) != 1:
                raise ClickHouseServerLoadError(
                    validated_table,
                    file_paths,
                    0,
                    DataLoadingError(f"mixed file formats are not supported: {sorted(base_extensions)}"),
                )
            if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
                if hasattr(self.adapter, "capture_sql"):
                    fmt = "Parquet" if next(iter(base_extensions)) == ".parquet" else "CSV"
                    self.adapter.capture_sql(
                        f"INSERT INTO {validated_table} FORMAT {fmt}", "load_data_bulk", validated_table
                    )
                return 0
            return self._load_via_client_insert(validated_table, file_paths, connection)

        if len(file_paths) == 1:
            return self.load_table(table_name, file_paths[0], connection, benchmark, logger)

        parent = file_paths[0].parent
        names = [p.name for p in file_paths]
        if any(p.parent != parent for p in file_paths) or _CLICKHOUSE_LIST_DELIMITERS.intersection(
            f"{parent}{''.join(names)}"
        ):
            return super().load_table_bulk(table_name, file_paths, connection, benchmark, logger)

        validated_table = validate_sql_identifier(table_name, "table name")

        settings = ""
        file_format = "Parquet"
        if FileFormatRegistry.get_base_data_extension(file_paths[0]) != ".parquet":
            csv_config = self._get_csv_loading_config(validated_table)
            file_format = csv_config["format"]
            if csv_config["delimiter"] != ",":
                escaped_delimiter = escape_sql_string_literal(csv_config["delimiter"])
                settings = f" SETTINGS format_csv_delimiter='{escaped_delimiter}'"
        insert_statements = [
            f"INSERT INTO {validated_table} SELECT * FROM file("
            f"'{escape_sql_string_literal(file_list)}', '{file_format}'){settings}"
            for file_list in _clickhouse_file_lists(str(parent), names)
        ]

        if hasattr(self.adapter, "dry_run_mode") and self.adapter.dry_run_mode:
            if hasattr(self.adapter, "capture_sql"):
                for insert_sql in insert_statements:
                    self.adapter.capture_sql(insert_sql, "load_data_bulk", validated_table)
            return 1000 * len(file_paths)

        before_result = connection.execute(f"SELECT COUNT(*) FROM {validated_table}")
        before = before_result[0][0] if before_result and before_result[0] else 0
        for insert_sql in insert_statements:
            connection.execute(insert_sql)
        after_result = connection.execute(f"SELECT COUNT(*) FROM {validated_table}")
        after = after_result[0][0] if after_result and after_result[0] else 0
        return after - before


class InMemoryDataHandler:
    @staticmethod
    def load_table(table_name: str, table_data: Any, connection: Any) -> int:
        validated_table = validate_sql_identifier(table_name, "table name")

        if not (hasattr(table_data, "__iter__") and not isinstance(table_data, str)):
            return 0

        rows = list(table_data)
        if not rows:
            return 0

        columns = rows[0].keys() if hasattr(rows[0], "keys") else range(len(rows[0]))
        placeholders = ",".join(["?" for _ in columns])

        if hasattr(rows[0], "keys"):
            validated_columns = [validate_sql_identifier(col, "column name") for col in columns]
            insert_sql = f"INSERT INTO {validated_table} ({','.join(validated_columns)}) VALUES ({placeholders})"
            data_rows = [tuple(row.values()) for row in rows]
        else:
            insert_sql = f"INSERT INTO {validated_table} VALUES ({placeholders})"
            data_rows = rows

        connection.executemany(insert_sql, data_rows)
        return len(rows)


def is_delta_table_dir(path: Path | str) -> bool:
    candidate = Path(path)
    try:
        return candidate.is_dir() and (candidate / "_delta_log").is_dir()
    except OSError:
        return False


def is_table_format_dir(path: Path | str) -> bool:
    candidate = Path(path)
    try:
        return candidate.is_dir() and (
            (candidate / "metadata.ducklake").exists()
            or (candidate / "_delta_log").is_dir()
            or (candidate / "metadata").is_dir()
        )
    except OSError:
        return False


class FileFormatRegistry:
    _format_handlers = {
        ".csv": lambda: DelimitedFileHandler(","),
        ".tbl": lambda: DelimitedFileHandler("|", null_marker=""),
        ".dat": lambda: DelimitedFileHandler("|", null_marker=""),
        ".parquet": lambda: ParquetFileHandler(),
        ".vortex": lambda: VortexFileHandler(),
    }

    _compression_handlers = {
        ".gz": GzipHandler,
        ".bz2": Bzip2Handler,
        ".zst": ZstdHandler,
    }

    @staticmethod
    def get_base_data_extension(file_path: Path) -> str | None:
        return get_data_extension(file_path)

    @classmethod
    def get_handler(cls, file_path: Path) -> FileFormatHandler | None:
        if file_path.is_dir():
            ducklake_metadata = file_path / "metadata.ducklake"
            if ducklake_metadata.exists():
                return DuckLakeFileHandler()

            if is_delta_table_dir(file_path):
                return DeltaFileHandler()

            metadata_dir = file_path / "metadata"
            if metadata_dir.exists() and metadata_dir.is_dir():
                return IcebergFileHandler()

        base_ext = cls.get_base_data_extension(file_path)
        handler_factory = cls._format_handlers.get(base_ext) if base_ext else None
        return handler_factory() if handler_factory else None

    @classmethod
    def get_compression_handler(cls, file_path: Path) -> CompressionHandler:
        suffix = file_path.suffix
        handler_class = cls._compression_handlers.get(suffix, NoCompressionHandler)
        return handler_class()


_REWRITE_CHUNK_BYTES = 1 << 20
_CR_RE = re.compile(rb"\r\n?")
_BLANK_LINES_RE = re.compile(rb"\n{2,}")


@contextmanager
def _open_binary_stream(file_path: Path, compression_handler: CompressionHandler) -> Iterator[Any]:
    if isinstance(compression_handler, GzipHandler):
        with gzip.open(file_path, "rb") as f:
            yield f
    elif isinstance(compression_handler, Bzip2Handler):
        with bz2.open(file_path, "rb") as f:
            yield f
    elif isinstance(compression_handler, ZstdHandler):
        _require_zstd_cli(file_path)
        with subprocess.Popen(["zstd", "-d", str(file_path), "-c"], stdout=subprocess.PIPE) as proc:
            consumed_to_eof = False
            try:
                yield proc.stdout
                consumed_to_eof = not proc.stdout.read(1)
            finally:
                proc.stdout.close()
            returncode = proc.wait()
            if consumed_to_eof and returncode != 0:
                raise subprocess.CalledProcessError(returncode, proc.args)
    else:
        with open(file_path, "rb") as f:
            yield f


def _replace_boolean_fields(segment: bytes, delim: bytes) -> bytes:
    if b"True" not in segment and b"False" not in segment:
        return segment
    padded = delim + segment.replace(b"\n", delim + b"\n" + delim)
    for token, replacement in ((b"True", b"1"), (b"False", b"0")):
        needle = delim + token + delim
        swap = delim + replacement + delim
        padded = padded.replace(needle, swap).replace(needle, swap)
    return padded[len(delim) :].replace(delim + b"\n" + delim, b"\n")


@functools.lru_cache(maxsize=8)
def _null_text_field_re(delim: bytes) -> re.Pattern[bytes]:
    escaped = re.escape(delim)
    return re.compile(escaped + rb"null(?=" + escaped + rb")", re.IGNORECASE)


def _blank_null_text_fields(segment: bytes, delim: bytes) -> bytes:
    pattern = _null_text_field_re(delim)
    padded = delim + segment.replace(b"\n", delim + b"\n" + delim)
    if pattern.search(padded) is None:
        return segment
    padded = pattern.sub(delim, padded)
    return padded[len(delim) :].replace(delim + b"\n" + delim, b"\n")


def normalize_line_breaks(segment: bytes) -> bytes:
    if b"\r" in segment:
        segment = _CR_RE.sub(b"\n", segment)
    if b"\n\n" in segment or segment.startswith(b"\n"):
        segment = _BLANK_LINES_RE.sub(b"\n", segment).lstrip(b"\n")
    return segment


def _normalize_segment(
    segment: bytes,
    delim: bytes,
    strip_trailing_delim: bool,
    normalize_booleans: bool,
    blank_null_text: bool = False,
) -> bytes:
    segment = normalize_line_breaks(segment)
    if strip_trailing_delim:
        segment = segment.replace(delim + b"\n", b"\n")
    if normalize_booleans:
        segment = _replace_boolean_fields(segment, delim)
    if blank_null_text:
        segment = _blank_null_text_fields(segment, delim)
    return segment


def _rewrite_stream(
    src: Any,
    dst: Any,
    *,
    delim: bytes,
    strip_trailing_delim: bool,
    normalize_booleans: bool,
    blank_null_text: bool = False,
) -> None:
    carry = b""
    while chunk := src.read(_REWRITE_CHUNK_BYTES):
        buffer = carry + chunk
        cut = buffer.rfind(b"\n")
        if cut < 0:
            carry = buffer
            continue
        carry = buffer[cut + 1 :]
        dst.write(
            _normalize_segment(buffer[: cut + 1], delim, strip_trailing_delim, normalize_booleans, blank_null_text)
        )
    if carry:
        dst.write(_normalize_segment(carry + b"\n", delim, strip_trailing_delim, normalize_booleans, blank_null_text))


@contextmanager
def prepare_local_load_file(
    file_path: Path,
    *,
    dialect: CsvDialect,
    strip_trailing_delim: bool,
    normalize_line_endings: bool = False,
    blank_null_text: bool = False,
) -> Iterator[Path]:
    compression_handler = FileFormatRegistry.get_compression_handler(file_path)
    is_compressed = not isinstance(compression_handler, NoCompressionHandler)
    needs_transform = (
        is_compressed or strip_trailing_delim or dialect.normalize_booleans or normalize_line_endings or blank_null_text
    )

    if not needs_transform:
        yield file_path
        return

    tmp_path: Path | None = None
    try:
        tmp_fd, tmp_name = tempfile.mkstemp(suffix=".csv", dir=file_path.parent)
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        delim = dialect.delimiter.encode("utf-8")
        with tmp_path.open("wb") as dst, _open_binary_stream(file_path, compression_handler) as src:
            _rewrite_stream(
                src,
                dst,
                delim=delim,
                strip_trailing_delim=strip_trailing_delim,
                normalize_booleans=dialect.normalize_booleans,
                blank_null_text=blank_null_text,
            )
        yield tmp_path
    finally:
        if tmp_path is not None:
            with contextlib.suppress(Exception):
                tmp_path.unlink(missing_ok=True)


@contextmanager
def header_stripped_copy(file_path: Path) -> Iterator[Path]:
    compression_handler = FileFormatRegistry.get_compression_handler(file_path)
    plain_name = (
        file_path.name[: -len(file_path.suffix)] if file_path.suffix in (".gz", ".bz2", ".zst") else file_path.name
    )
    tmp_dir = Path(tempfile.mkdtemp(dir=file_path.parent))
    tmp_path = tmp_dir / plain_name
    try:
        with tmp_path.open("wb") as dst, _open_binary_stream(file_path, compression_handler) as src:
            src.readline()
            shutil.copyfileobj(src, dst)
        yield tmp_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _tables_map_to_no_files(tables: Any) -> bool:
    if not isinstance(tables, Mapping):
        return False
    values = list(tables.values())
    return bool(values) and all(isinstance(value, (list, tuple)) and len(value) == 0 for value in values)


_PLAIN_TEXT_SUFFIXES = {".tbl", ".csv", ".tsv", ".dat"}


def _live_data_size(path: Path) -> int:
    if (path / "_delta_log").is_dir():
        import pyarrow as pa

        return sum(pa.table(open_delta_table(path).get_add_actions())["size_bytes"].to_pylist())
    metadata_file = resolve_iceberg_metadata_file(path)
    if metadata_file is not None:
        return sum(
            task.file.file_size_in_bytes for task in open_static_iceberg_table(metadata_file).scan().plan_files()
        )
    return compute_entry_size(path)


def _source_row_count(path: Path, has_header: bool) -> tuple[int, bool] | None:
    try:
        if path.is_dir():
            if (path / "_delta_log").is_dir():
                return delta_row_count(path), True
            metadata_file = resolve_iceberg_metadata_file(path)
            if metadata_file is None:
                return None
            return open_static_iceberg_table(metadata_file).scan().count(), True
        if path.suffix.lower() == ".parquet":
            import pyarrow.parquet as pq

            return pq.ParquetFile(path).metadata.num_rows, True
        if get_data_extension(path) in _PLAIN_TEXT_SUFFIXES:
            if path.stat().st_size == 0:
                return 0, False
            with _open_binary_stream(path, FileFormatRegistry.get_compression_handler(path)) as handle:
                if has_header:
                    handle.readline()
                return (1 if any(line.strip() for line in handle) else 0), False
    except Exception:
        return None
    return None


def _verify_loaded_row_count(
    table_name: str, source_paths: list[Path], loaded_rows: int, has_header: Sequence[bool]
) -> None:
    total = 0
    exact = True
    for source_path, path_has_header in zip(source_paths, has_header, strict=True):
        counted = _source_row_count(source_path, path_has_header)
        if counted is None:
            return
        total += counted[0]
        exact = exact and counted[1]
    if total > 0 and (loaded_rows == 0 or (exact and loaded_rows != total)):
        raise DataLoadingError(
            f"Table '{table_name}': loaded {loaded_rows} rows but the source has {total} rows "
            f"({len(source_paths)} source path(s))"
        )


def foreign_key_load_order(adapter: Any, benchmark: Any, table_names: Iterable[str]) -> list[str]:
    names = list(table_names)
    benchmark_order = getattr(benchmark, "get_table_loading_order", None)
    preferred = [name for name in benchmark_order(names) if name in names] if benchmark_order else []
    preferred += [name for name in names if name not in preferred]
    create_tables_sql = getattr(benchmark, "get_create_tables_sql", None)
    if create_tables_sql is None:
        return preferred
    dialect = adapter.get_target_dialect()
    try:
        schema_sql = create_tables_sql(dialect=dialect, tuning_config=adapter.get_effective_tuning_configuration())
    except TypeError:
        schema_sql = create_tables_sql(dialect=dialect)
    return order_tables_by_schema_references(preferred, schema_sql)


class DataLoader:
    def __init__(
        self,
        adapter: Any,
        benchmark: Any,
        connection: Any,
        data_dir: Path,
        handler_factory: Any | None = None,
        tuning_config: Any | None = None,
    ):
        self.adapter = adapter
        self.benchmark = benchmark
        self.connection = connection
        self.data_dir = data_dir
        self.resolver = DataSourceResolver(
            platform_name=adapter.platform_name,
            table_mode=adapter.table_mode,
            platform_config=adapter.platform_config,
            requested_format=getattr(adapter, "requested_table_format", None),
        )
        self.handler_factory = handler_factory
        self.tuning_config = tuning_config
        self._input_observer = getattr(adapter, "_load_input_observer", None)

    def load(self) -> tuple[dict[str, int], float]:
        start_time = mono_time()
        self.adapter.log_operation_start("Data loading", f"benchmark: {self.benchmark.__class__.__name__}")
        self.adapter.log_very_verbose(f"Data directory: {self.data_dir}")

        table_stats = {}

        data_source = self.resolver.resolve(self.benchmark, self.data_dir)
        tables = data_source.tables if data_source else None
        if not data_source or not tables or _tables_map_to_no_files(tables):
            if is_data_loading_skipped(self.benchmark):
                self.adapter.log_very_verbose("No data source found (data loading skipped)")
                return table_stats, elapsed_seconds(start_time)
            raise ValueError("No data files found. Ensure benchmark.generate_data() was called first.")

        self.adapter.require_ownership_to_load(self.benchmark, self.connection, data_source.tables)
        table_stats = self._load_file_based_data(data_source)

        if hasattr(self.connection, "commit"):
            self.connection.commit()

        duration = elapsed_seconds(start_time)
        total_rows = sum(table_stats.values())
        self.adapter.log_operation_complete(
            "Data loading", duration, f"{total_rows:,} total rows, {len(table_stats)} tables"
        )

        return table_stats, duration

    def _load_in_memory_data(self, tables: dict[str, Any]) -> dict[str, int]:
        table_stats = {}

        for table_name, table_data in tables.items():
            try:
                row_count = InMemoryDataHandler.load_table(table_name, table_data, self.connection)
                table_stats[table_name] = row_count
            except Exception as e:
                quiet_console.print(f"  ❌ Failed to load {table_name}: {e}")
                table_stats[table_name] = 0

        return table_stats

    def _load_file_based_data(self, data_source: DataSource | dict[str, Any]) -> dict[str, int]:
        table_stats = {}
        if not isinstance(data_source, DataSource):
            data_source = DataSource(source_type="legacy_mapping", tables=data_source)
        data_files = data_source.tables

        table_load_order = foreign_key_load_order(self.adapter, self.benchmark, sorted(data_files))
        self.adapter.log_very_verbose(f"Using loading order: {table_load_order}")

        for table_name in table_load_order:
            file_path_or_paths = data_files[table_name]
            table_start = mono_time()

            if isinstance(file_path_or_paths, list):
                row_count = self._load_sharded_table(table_name, file_path_or_paths, data_source)
                source_desc = f"{len(file_path_or_paths)} shard(s)"
            else:
                file_path = Path(file_path_or_paths)
                row_count = self._load_single_file(table_name, file_path, data_source)
                source_desc = file_path.name

            table_stats[table_name] = row_count
            if row_count > 0:
                self._log_table_loaded(table_name, row_count, table_start, source_desc)

            if self.tuning_config:
                self.adapter.apply_ctas_sort(table_name, self.tuning_config, self.connection)
                self.adapter.run_post_load_tunings(table_name, self.tuning_config, self.connection)

        return table_stats

    def _log_table_loaded(self, table_name: str, row_count: int, start_time: float, source: str) -> None:
        if self.adapter.verbose_enabled:
            table_time = elapsed_seconds(start_time)
            quiet_console.print(f"  ✅ Loaded {row_count:,} rows into {table_name} in {table_time:.2f}s from {source}")
        else:
            quiet_console.print(f"  ✅ Loaded {row_count:,} rows into {table_name} from {source}")

    def _load_sharded_table(
        self, table_name: str, file_path_or_paths: list, data_source: DataSource | None = None
    ) -> int:
        if data_source is None:
            data_source = DataSource(source_type="legacy_mapping", tables={table_name: file_path_or_paths})

        shard_paths = []
        missing_shards = []
        for p in file_path_or_paths:
            pp = Path(p)
            if pp.is_file():
                shard_paths.append(pp)
            elif pp.is_dir():
                if is_table_format_dir(pp):
                    shard_paths.append(pp)
                    continue
                data_globs = ["*.tbl*", "*.csv*", "*.parquet*", "*.tsv*", "*.dat*"]
                dir_files: set[Path] = set()
                for pattern in data_globs:
                    dir_files.update(pp.glob(pattern))
                if not dir_files:
                    raise DataLoadingError(
                        f"Table '{table_name}': shard path is a directory with no data files: {pp}. "
                        f"Use --force datagen to regenerate."
                    )
                shard_paths.extend(sorted(dir_files))
            else:
                missing_shards.append(pp)

        if missing_shards:
            raise DataLoadingError(
                f"Table '{table_name}': {len(file_path_or_paths)} shard(s) listed "
                f"but {len(missing_shards)} missing "
                f"({len(shard_paths)} valid files). Use --force datagen to regenerate."
            )
        refuse_repeated_sources({table_name: shard_paths})

        total = 0
        for group in partition_files_by_header(shard_paths, data_source.table_metadata.get(table_name.lower())):
            total += self._load_shard_group(table_name, group, data_source)
        return total

    def _load_shard_group(self, table_name: str, shard_paths: list[Path], data_source: DataSource) -> int:
        handler = None
        if self.handler_factory:
            handler = self._create_custom_handler(shard_paths[0], table_name, data_source)
        if not handler:
            handler = FileFormatRegistry.get_handler(shard_paths[0])

        if not handler:
            quiet_console.print(f"⚠️  Skipping {table_name} - unsupported file format: {shard_paths[0].suffix}")
            return 0

        try:
            row_count = handler.load_table_bulk(
                table_name, shard_paths, self.connection, self.benchmark, self.adapter.logger
            )
            self._verify_row_count(table_name, shard_paths, row_count, data_source)
            if self._input_observer is not None:
                self._input_observer(table_name, shard_paths)
            return row_count
        except DataLoadingError:
            raise
        except Exception as e:
            quiet_console.print(f"  ❌ Failed to bulk-load {table_name}: {e}")
            raise DataLoadingError(f"Table '{table_name}': bulk load failed: {e}") from e

    def _load_single_file(self, table_name: str, file_path: Path, data_source: DataSource | None = None) -> int:
        if data_source is None:
            data_source = DataSource(source_type="legacy_mapping", tables={table_name: file_path})

        if file_path.is_dir() and not is_table_format_dir(file_path):
            raise DataLoadingError(
                f"Table '{table_name}': expected file but found directory at {file_path}. "
                f"This may indicate stale data from a previous conversion. "
                f"Use --force datagen to regenerate."
            )
        if not file_path.exists():
            raise DataLoadingError(
                f"Table '{table_name}': data file not found at {file_path}. Use --force datagen to regenerate."
            )

        try:
            handler = None
            if self.handler_factory:
                handler = self._create_custom_handler(file_path, table_name, data_source)

            if not handler:
                handler = FileFormatRegistry.get_handler(file_path)

            if not handler:
                quiet_console.print(f"⚠️  Skipping {table_name} - unsupported file format: {file_path.suffix}")
                return 0

            row_count = handler.load_table(table_name, file_path, self.connection, self.benchmark, self.adapter.logger)
            self._verify_row_count(table_name, [file_path], row_count, data_source)
            if self._input_observer is not None:
                self._input_observer(table_name, [file_path])
            return row_count

        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            quiet_console.print(f"  ❌ Failed to load {file_path.name}: {e}")
            raise DataLoadingError(f"Table '{table_name}': decompression/file error for {file_path.name}: {e}") from e
        except DataLoadingError:
            raise
        except Exception as e:
            quiet_console.print(f"  ❌ Failed to load {file_path.name}: {e}")
            raise DataLoadingError(f"Table '{table_name}': load failed for {file_path.name}: {e}") from e

    def _verify_row_count(
        self, table_name: str, source_paths: list[Path], loaded_rows: int, data_source: DataSource
    ) -> None:
        if getattr(self.adapter, "dry_run_mode", False):
            return
        _verify_loaded_row_count(
            table_name,
            source_paths,
            loaded_rows,
            path_header_flags(data_source, table_name, source_paths, self.benchmark),
        )

    def _create_custom_handler(self, file_path: Path, table_name: str, data_source: DataSource) -> Any | None:
        if not self.handler_factory:
            return None

        signature = inspect.signature(self.handler_factory)
        supports_extended_context = (
            any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in signature.parameters.values())
            or sum(
                1
                for param in signature.parameters.values()
                if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            >= 5
        )

        if supports_extended_context:
            return self.handler_factory(file_path, self.adapter, self.benchmark, table_name, data_source)
        return self.handler_factory(file_path, self.adapter, self.benchmark)


def run_staged_table_loads(
    adapter: Any,
    *,
    tables: Mapping[str, Any],
    stat_key: Callable[[str], str],
    filter_files: Callable[[Any], list[Path]],
    load_one: Callable[[str, list[Path]], int],
    on_table_loaded: Callable[[str, str, int], None] | None = None,
    record_timings: bool,
    fail_fast: bool,
    success_log: Callable[[str], None] | None = None,
    summary_log: Callable[[str], None] | None = None,
    describe_start: Callable[[str, str], str] | None = None,
    phase_start: float | None = None,
) -> tuple[dict[str, int], float, dict[str, Any] | None]:
    table_stats: dict[str, int] = {}
    per_table_timings: dict[str, Any] = {}
    start_time = mono_time() if phase_start is None else phase_start
    log_success = success_log if success_log is not None else adapter.logger.info
    log_summary = summary_log if summary_log is not None else adapter.logger.info
    if describe_start is None:

        def describe_start(table_name: str, chunk_info: str) -> str:
            return f"Loading data for table: {table_name}{chunk_info}"

    for table_name, file_paths in tables.items():
        key = stat_key(table_name)
        valid_files = filter_files(file_paths)

        if not valid_files:
            adapter.logger.warning(f"Skipping {table_name} - no valid data files")
            table_stats[key] = 0
            if record_timings:
                per_table_timings[key] = {"total_ms": 0}
            continue

        chunk_info = f" from {len(valid_files)} file(s)" if len(valid_files) > 1 else ""
        adapter.log_verbose(describe_start(table_name, chunk_info))

        try:
            load_start = mono_time()
            row_count = load_one(table_name, valid_files)
            table_stats[key] = row_count
            if on_table_loaded is not None:
                on_table_loaded(table_name, key, row_count)
            load_time = elapsed_seconds(load_start)
            if record_timings:
                per_table_timings[key] = {"total_ms": load_time * 1000}
            log_success(f"✅ Loaded {row_count:,} rows into {key}{chunk_info} in {load_time:.2f}s")
        except Exception as exc:
            error_message = str(exc) or repr(exc) or type(exc).__name__
            adapter.logger.error(f"Failed to load {table_name}: {error_message}")
            table_stats[key] = 0
            if record_timings:
                per_table_timings[key] = {"total_ms": 0}
            if fail_fast:
                raise

    total_time = elapsed_seconds(start_time)
    total_rows = sum(table_stats.values())
    log_summary(f"✅ Loaded {total_rows:,} total rows in {total_time:.2f}s")
    return table_stats, total_time, per_table_timings if record_timings else None


class SchemaHelpersMixin:
    def require_source_rows_loaded(self, benchmark: Any, data_dir: Any, table_stats: Mapping[str, Any]) -> None:
        empty = {str(name).lower() for name, rows in table_stats.items() if rows == 0}
        if not empty or getattr(self, "dry_run_mode", False):
            return
        data_source = resolve_adapter_data_source(self, benchmark, Path(data_dir))
        for name, table_paths in data_source.tables.items():
            if name.lower() not in empty:
                continue
            paths = [path for path in normalize_table_paths(table_paths) if path.exists()]
            if not paths:
                continue
            flags = path_header_flags(data_source, name, paths, benchmark)
            if any((_source_row_count(path, header) or (0, False))[0] for path, header in zip(paths, flags)):
                raise DataLoadingError(f"Table '{name}': loaded 0 rows but its source files hold rows")

    def _calculate_data_size(self, benchmark: Any) -> float:

        data_dir = getattr(benchmark, "output_dir", None)
        if data_dir is None or is_cloud_path(str(data_dir)):
            return 0.0
        try:
            tables = resolve_adapter_data_source(self, benchmark, Path(data_dir)).tables
            loaded = {path for paths in tables.values() for path in normalize_table_paths(paths)}
            total_size = sum(_live_data_size(path) for path in loaded if path.exists())
        except Exception as e:
            logger.debug("data size unavailable: %s", e)
            return 0.0

        return total_size / (1024 * 1024)

    def _get_platform_metadata(self, connection: Any) -> dict[str, Any]:
        metadata = {
            "platform": self.platform_name,
            "connection_type": type(connection).__name__,
            "tuning_enabled": self.tuning_enabled,
        }

        effective_config = self.get_effective_tuning_configuration()
        if self.tuning_enabled and effective_config:
            metadata["tuning_configuration_hash"] = effective_config.get_configuration_hash()
            metadata["tuned_tables"] = list(effective_config.table_tunings.keys())
            metadata["tuning_types_enabled"] = [t.value for t in effective_config.get_enabled_tuning_types()]

        return metadata

    def _hash_connection_config(self, connection_config: dict[str, Any]) -> str:
        sanitized_config = {}
        for key, value in connection_config.items():
            if key not in ["password", "token", "service_account_path"]:
                sanitized_config[key] = value

        config_str = str(sorted(sanitized_config.items()))
        return hashlib.md5(config_str.encode()).hexdigest()[:16]

    def _create_schema_with_tuning(self, benchmark, source_dialect: str = "standard") -> str:
        self.log_operation_start(
            "Schema SQL generation", f"benchmark: {benchmark.__class__.__name__}, target: {self.get_target_dialect()}"
        )

        effective_config = self.get_effective_tuning_configuration()

        tuning_status = "with tuning" if effective_config else "no tuning"
        self.log_verbose(f"Schema generation {tuning_status} - target dialect: {self.get_target_dialect()}")
        self.log_very_verbose(f"Effective tuning config type: {type(effective_config)}")

        try:
            schema_sql = benchmark.get_create_tables_sql(
                dialect=self.get_target_dialect(), tuning_config=effective_config
            )
            self.log_very_verbose("Using standardized schema generation with tuning configuration")
            self.log_verbose(f"Schema SQL from benchmark: {len(schema_sql)} characters")
        except TypeError as e:
            self.logger.warning(
                f"TypeError calling get_create_tables_sql with new signature: {e}. Falling back to legacy."
            )
            schema_sql = benchmark.get_create_tables_sql()
            self.log_very_verbose("Using legacy schema generation (no tuning configuration)")
            self.log_verbose(f"Schema SQL from benchmark (legacy): {len(schema_sql)} characters")
        except Exception as e:
            self.logger.error(f"Unexpected exception in schema generation: {type(e).__name__}: {e}")
            raise

        translation_needed = source_dialect != self.get_target_dialect()
        if translation_needed:
            original_len = len(schema_sql)
            self.log_verbose(f"Translating schema SQL from {source_dialect} to {self.get_target_dialect()}")
            self.log_very_verbose(f"SQL before translation: {original_len} characters")
            schema_sql = self.translate_sql(schema_sql, source_dialect)
            self.log_verbose(f"SQL after translation: {len(schema_sql)} characters (was {original_len})")
            if len(schema_sql) < original_len * 0.5:
                self.logger.warning(
                    f"Translation reduced SQL size significantly: {original_len} -> {len(schema_sql)} characters. "
                    "This may indicate a translation problem."
                )

        self.log_operation_complete(
            "Schema SQL generation",
            details=f"{len(schema_sql)} characters, translation: {'yes' if translation_needed else 'no'}",
        )

        return schema_sql

    def _execute_schema_statements(
        self, statements: list[str], cursor: Any, *, on_created: Callable[[str], None] | None = None
    ) -> tuple[int, list[tuple[str, str]]]:
        tables_created = 0
        failed_tables: list[tuple[str, str]] = []

        for i, statement in enumerate(statements, 1):
            if not statement.strip():
                continue

            table_name = "unknown"
            match = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(]+)", statement, re.IGNORECASE)
            if match:
                table_name = match.group(1).strip("`").strip('"')

            try:
                self.log_very_verbose(f"Creating table {table_name} ({i}/{len(statements)})")
                self.log_very_verbose(f"SQL: {statement[:150]}...")

                cursor.execute(statement)
                if on_created is not None:
                    on_created(statement)
                tables_created += 1
                self.log_very_verbose(f"✅ Created table {table_name}")

            except Exception as e:
                error_msg = str(e)
                self.logger.error(f"❌ Failed to create table {table_name}: {error_msg}")
                self.log_very_verbose(f"Failed SQL: {statement[:200]}...")
                failed_tables.append((table_name, error_msg))

        self.log_verbose(f"Schema creation: {tables_created} tables created, {len(failed_tables)} failed")

        if failed_tables:
            failure_details = "\n".join([f"  - {table}: {error[:100]}" for table, error in failed_tables])
            raise RuntimeError(
                f"Failed to create {len(failed_tables)} table(s) out of {len(statements)}:\n{failure_details}"
            )

        return tables_created, failed_tables

    def _get_constraint_configuration(self) -> tuple[bool, bool]:
        effective_config = self.get_effective_tuning_configuration()
        enable_primary_keys = effective_config.primary_keys.enabled if effective_config else False
        enable_foreign_keys = effective_config.foreign_keys.enabled if effective_config else False

        return enable_primary_keys, enable_foreign_keys

    def _log_constraint_configuration(self, enable_primary_keys: bool, enable_foreign_keys: bool) -> None:
        if enable_primary_keys:
            self.logger.info(f"Primary key constraints enabled for {self.platform_name}")

        if enable_foreign_keys:
            self.logger.info(f"Foreign key constraints enabled for {self.platform_name}")

        if not enable_primary_keys and not enable_foreign_keys:
            self.logger.debug(f"No constraints enabled for {self.platform_name}")

        self.logger.debug(
            f"Schema constraints from tuning config: primary_keys={enable_primary_keys}, foreign_keys={enable_foreign_keys}"
        )


__all__ = [
    "DataLoadingError",
    "ClickHouseServerLoadError",
    "DataSource",
    "CsvDialect",
    "DUCKDB_NO_NULL_CONVERSION_SENTINEL",
    "resolve_csv_dialect",
    "path_header_flags",
    "header_stripped_copy",
    "prepare_local_load_file",
    "DataSourceResolver",
    "SchemaHelpersMixin",
    "CompressionHandler",
    "GzipHandler",
    "ZstdHandler",
    "FileFormatHandler",
    "DelimitedFileHandler",
    "ParquetFileHandler",
    "DuckDBNativeHandler",
    "DuckDBParquetHandler",
    "DeltaFileHandler",
    "DuckDBDeltaHandler",
    "DuckLakeFileHandler",
    "DuckDBDuckLakeHandler",
    "IcebergFileHandler",
    "VortexFileHandler",
    "DuckDBVortexHandler",
    "ClickHouseNativeHandler",
    "InMemoryDataHandler",
    "FileFormatRegistry",
    "DataLoader",
    "run_staged_table_loads",
    "validate_sql_identifier",
    "escape_sql_string_literal",
]
