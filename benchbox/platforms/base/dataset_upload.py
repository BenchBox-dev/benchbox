from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import benchbox
from benchbox.core.exceptions import ConfigurationError
from benchbox.utils.cloud_storage import is_cloud_path
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256, load_manifest, recorded_sha256
from benchbox.utils.iceberg_layout import is_iceberg_directory, relocate_iceberg_table
from benchbox.utils.open_table_files import live_table_files

logger = logging.getLogger(__name__)

MARKER_FILENAME = "_benchbox.json"
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")


def is_upload_location(location: str, root: str, table: str) -> bool:
    prefix = f"{root.rstrip('/')}/"
    fingerprint, _, path = location.removeprefix(prefix).partition("/")
    return (
        location.startswith(prefix)
        and _FINGERPRINT.fullmatch(fingerprint) is not None
        and f"{path}/".lower().startswith(f"{table.lower()}/")
    )


class StoredFile(NamedTuple):
    size: int
    identity: str | int | None = None

    def is_unchanged(self, current: StoredFile | None) -> bool:
        return current is not None and current.size == self.size and self.identity in (None, current.identity)


class UploadTarget(Protocol):
    def upload_file(self, local_path: Path, remote_path: str) -> object: ...

    def list_stored_files(self, prefix: str = "") -> dict[str, StoredFile]: ...

    def read_file(self, remote_path: str) -> bytes: ...


def read_manifest(
    target: UploadTarget, stored: Mapping[str, StoredFile], fingerprint: str
) -> tuple[dict[str, Any], dict[str, StoredFile]]:
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("a fingerprint is 16 lowercase hexadecimal characters")
    marker = f"{fingerprint}/{MARKER_FILENAME}"
    if marker not in stored:
        raise ValueError(f"there is no {MARKER_FILENAME} manifest")
    try:
        manifest = json.loads(target.read_file(marker))
    except ValueError as error:
        raise ValueError("the manifest is not valid JSON") from error
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("the manifest version is not supported")
    if manifest.get("fingerprint") != fingerprint:
        raise ValueError("the manifest fingerprint differs from the folder name")
    tables = manifest.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("the manifest has no table list")
    listed: dict[str, StoredFile] = {}
    for table, entry in tables.items():
        files = entry.get("files") if isinstance(entry, dict) else None
        if not isinstance(files, dict):
            raise ValueError(f"the manifest has no file list for table {table!r}")
        identities = entry.get("identities", {})
        if not isinstance(identities, dict):
            raise ValueError(f"the manifest has an invalid identity list for table {table!r}")
        for name in (table, *files):
            if not _is_inside(name):
                raise ValueError(f"the manifest has an unsafe path {name!r}")
        listed.update(
            {f"{fingerprint}/{table}/{name}": StoredFile(size, identities.get(name)) for name, size in files.items()}
        )
    return manifest, listed


def _is_inside(path: object) -> bool:
    if not isinstance(path, str) or "\\" in path or ".." in path:
        return False
    return all(part not in ("", ".") for part in path.split("/"))


def _list_dataset(target: UploadTarget, fingerprint: str, expected: Mapping[str, int]) -> dict[str, StoredFile]:
    stored = target.list_stored_files(fingerprint)
    known = {f"{fingerprint}/{MARKER_FILENAME}", *expected}
    extra = sorted(path for path, file in stored.items() if file.size and path not in known)
    if extra:
        raise ConfigurationError(
            f"Dataset folder {fingerprint} holds {len(extra)} file(s) BenchBox did not upload, which queries could "
            f"read as data: {', '.join(extra[:5])}. Remove them, then run again."
        )
    return stored


def _is_uploaded(
    target: UploadTarget, stored: Mapping[str, StoredFile], fingerprint: str, expected: Mapping[str, int]
) -> bool:
    if f"{fingerprint}/{MARKER_FILENAME}" not in stored:
        return False
    try:
        _, listed = read_manifest(target, stored, fingerprint)
    except ValueError as error:
        logger.warning(f"Uploading dataset {fingerprint} again: {error}")
        return False
    if {path: file.size for path, file in listed.items()} != expected or not all(
        file.is_unchanged(stored.get(path)) for path, file in listed.items()
    ):
        logger.warning(f"Uploading dataset {fingerprint} again: files are missing or changed after the upload")
        return False
    unidentified = sum(file.identity is None for file in listed.values())
    if unidentified:
        logger.warning(
            f"Dataset {fingerprint} has {unidentified} file(s) without a recorded identity, compared by size only"
        )
    return True


class UploadHooks(NamedTuple):
    before_upload: Callable[[dict[str, str], dict[str, str]], bool | None] | None = None
    relocate: Callable[[str, str], tuple[Sequence[tuple[Path, str]], str]] | None = None


def upload_dataset(
    target: UploadTarget,
    *,
    root_uri: str,
    benchmark: str,
    scale: float | None,
    file_format: str,
    platform_name: str,
    tables: Mapping[str, Sequence[tuple[Path, str]]],
    manifest_dir: Path | None = None,
    force: bool = False,
    hooks: UploadHooks | None = None,
) -> tuple[dict[str, str], bool]:
    before_upload, relocate = hooks or UploadHooks()
    empty = sorted(table for table, files in tables.items() if not files)
    if empty:
        raise ConfigurationError(
            f"No source files found for table(s) {', '.join(empty)}. Generate the data before loading."
        )
    for table, files in tables.items():
        if len({relative_path for _, relative_path in files}) != len(files):
            raise ConfigurationError(f"Table {table} has several source files with the same upload name")

    scale = float(scale) if isinstance(scale, int) else scale
    generated = _generation_entries(manifest_dir)
    described: list[tuple[str, str, int, str]] = []
    row_counts: dict[str, int | None] = {}
    for table, files in sorted(tables.items()):
        counts = []
        for local_path, relative_path in sorted(files, key=lambda item: item[1]):
            size = local_path.stat().st_size
            entry = generated.get(local_path.resolve(), {})
            if entry.get("size_bytes") != size:
                entry = {}
            counts.append(entry.get("row_count"))
            described.append((table, relative_path, size, recorded_sha256(entry) or file_sha256(local_path)))
        row_counts[table] = sum(counts) if all(isinstance(count, int) for count in counts) else None

    identity = json.dumps([benchmark, scale, file_format, described], default=str)
    fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    table_uris = {table: f"{root_uri.rstrip('/')}/{fingerprint}/{table}/" for table in tables}
    metadata_locations: dict[str, str] = {}
    if relocate is not None:
        relocated = {table: relocate(table, uri) for table, uri in table_uris.items()}
        tables = {table: files for table, (files, _) in relocated.items()}
        metadata_locations = {table: location for table, (_, location) in relocated.items()}
    if before_upload is not None and before_upload(table_uris, metadata_locations) is False:
        return table_uris, False
    table_files = {
        table: {relative_path: path.stat().st_size for path, relative_path in sorted(files, key=lambda item: item[1])}
        for table, files in tables.items()
    }
    expected = {
        f"{fingerprint}/{table}/{relative_path}": size
        for table, files in table_files.items()
        for relative_path, size in files.items()
    }
    stored = _list_dataset(target, fingerprint, expected)
    if not force and _is_uploaded(target, stored, fingerprint, expected):
        logger.info(f"Dataset {fingerprint} is already uploaded, skipping upload")
        return table_uris, False

    logger.info(f"Uploading {len(tables)} tables as dataset {fingerprint}")
    for table, files in tables.items():
        for local_path, relative_path in files:
            target.upload_file(local_path, f"{fingerprint}/{table}/{relative_path}")
    stored = _list_dataset(target, fingerprint, expected)
    if any(path not in stored or stored[path].size != size for path, size in expected.items()):
        raise RuntimeError(f"Dataset folder {fingerprint} changed while BenchBox was uploading it. Run again.")

    marker = {
        "version": 1,
        "fingerprint": fingerprint,
        "benchmark": benchmark,
        "scale": scale,
        "format": file_format,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": platform_name,
        "benchbox_version": benchbox.__version__,
        "tables": {
            table: {
                "location": uri,
                "row_count": row_counts[table],
                "metadata_location": metadata_locations.get(table),
                "files": table_files[table],
                "identities": {
                    name: identity
                    for name in table_files[table]
                    if (identity := stored[f"{fingerprint}/{table}/{name}"].identity) is not None
                },
            }
            for table, uri in table_uris.items()
        },
    }
    with tempfile.TemporaryDirectory(prefix="benchbox-upload-") as directory:
        local_marker = Path(directory) / MARKER_FILENAME
        local_marker.write_text(json.dumps(marker, default=str), encoding="utf-8")
        target.upload_file(local_marker, f"{fingerprint}/{MARKER_FILENAME}")
    return table_uris, True


def dataset_identity(benchmark: Any) -> tuple[str, float | None]:
    scale = getattr(benchmark, "scale_factor", None)
    return getattr(benchmark, "name", None) or type(benchmark).__name__, float(scale) if isinstance(
        scale, int
    ) else scale


def refuse_ignored_sources(table: str, file_format: str, ignored: Sequence[object]) -> None:
    if ignored:
        raise ConfigurationError(
            f"Table '{table}' mixes data sources. Loading it as {file_format} would leave out "
            f"{', '.join(map(str, ignored))}. Keep one Delta table, one Iceberg table, or files of one format that "
            "are named the same way."
        )


def _is_readable_source(path: Path) -> bool:
    try:
        found = path.stat()
    except OSError:
        return False
    return stat.S_ISDIR(found.st_mode) or found.st_size > 0


def _verified_empty_shards(table: str, directory: Path) -> set[Path]:
    from benchbox.core.part_guard import verified_part_set_in
    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
    from benchbox.utils.datagen_manifest import get_table_files, read_source_manifest

    if (directory / MANIFEST_FILENAME).is_symlink():
        return set()
    manifest = read_source_manifest(directory)
    if "part_set" in manifest:
        if not verified_part_set_in(directory, manifest=manifest):
            return set()
    else:
        parts = manifest.get("native_parts")
        if manifest.get("generator_backend") != NATIVE_BACKEND_NAME or not isinstance(parts, int) or parts <= 1:
            return set()
    empty_digest = hashlib.sha256(b"").hexdigest()
    empty = set()
    for entry in get_table_files(manifest, table, "tbl"):
        if entry.get("row_count") == 0 and entry.get("size_bytes") == 0 and entry.get("sha256") == empty_digest:
            path = directory / entry["path"]
            if path.is_file() and not path.is_symlink():
                empty.add(path)
    return empty


def require_source_files(table: str, paths: Sequence[Path]) -> None:
    unusable = [path for path in paths if not _is_readable_source(path)]
    if not unusable:
        return
    for directory in {path.parent for path in unusable}:
        if empty := _verified_empty_shards(table, directory):
            unusable = [path for path in unusable if path not in empty]
    if unusable:
        raise ConfigurationError(
            f"Table '{table}' lists {len(unusable)} source file(s) that are missing or empty: "
            f"{', '.join(map(str, unusable[:5]))}. Generate the data again, or remove them from the list."
        )


def require_native_sources(
    table: str, listed: Any, *, platform: str, loads_cloud_files: bool, remedy: str = "List local files instead."
) -> None:
    paths = listed if isinstance(listed, list) else [listed]
    cloud = [str(path) for path in paths if is_cloud_path(path)]
    if cloud and not loads_cloud_files:
        raise ConfigurationError(
            f"Table '{table}' lists {len(cloud)} cloud file(s) that this {platform} run cannot load: "
            f"{', '.join(cloud[:5])}. {remedy}"
        )
    require_source_files(table, [Path(path) for path in paths if not is_cloud_path(path)])


def table_source_files(table: str, paths: Sequence[Path]) -> tuple[str, list[tuple[Path, str]], Path | None]:
    require_source_files(table, paths)
    directory = next((path for path in paths if (path / "_delta_log").is_dir() or is_iceberg_directory(path)), None)
    if directory is None:
        file_format = "parquet"
        files = [(path, path.name) for path in paths if path.suffix.lower() == ".parquet"]
        ignored = [path for path in paths if path.suffix.lower() != ".parquet"] if files else []
    else:
        file_format = "delta" if (directory / "_delta_log").is_dir() else "iceberg"
        ignored = [path for path in paths if not path.is_relative_to(directory)]
    refuse_ignored_sources(table, file_format, ignored)
    if directory is not None:
        files = live_table_files(directory, file_format)
    return file_format, files, directory


def upload_benchmark_tables(
    target: UploadTarget,
    benchmark: Any,
    *,
    root_uri: str,
    file_format: str,
    platform_name: str,
    tables: Mapping[str, Sequence[tuple[Path, str]]],
    manifest_dir: Path | None,
    force: bool,
    iceberg_directories: Mapping[str, Path] | None = None,
    before_upload: Callable[[dict[str, str], dict[str, str]], bool | None] | None = None,
) -> tuple[dict[str, str], dict[str, str], bool]:
    if file_format == "iceberg" and iceberg_directories is None:
        raise ValueError("Iceberg uploads need the source table directories")
    metadata_locations: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="benchbox-iceberg-reloc-") as scratch:

        def relocate(table: str, uri: str) -> tuple[list[tuple[Path, str]], str]:
            directory = iceberg_directories[table]
            graph = relocate_iceberg_table(directory, uri, Path(scratch) / table)
            metadata_locations[table] = graph.metadata_location
            data = [(directory / rel, rel) for rel in graph.data_files]
            return [*data, *((path, rel) for rel, path in graph.graph_files.items())], graph.metadata_location

        name, scale = dataset_identity(benchmark)
        locations, uploaded = upload_dataset(
            target,
            root_uri=root_uri,
            benchmark=name,
            scale=scale,
            file_format=file_format,
            platform_name=platform_name,
            tables=tables,
            manifest_dir=manifest_dir,
            force=force,
            hooks=UploadHooks(
                None if before_upload is None else lambda uris, _: before_upload(uris, metadata_locations),
                relocate if file_format == "iceberg" else None,
            ),
        )
    return locations, metadata_locations, uploaded


def _generation_entries(manifest_dir: Path | None) -> dict[Path, dict[str, Any]]:
    if manifest_dir is None:
        return {}
    manifest_path = manifest_dir / MANIFEST_FILENAME
    try:
        manifest = load_manifest(manifest_path)
        written = manifest_path.stat().st_mtime_ns
    except (OSError, ValueError):
        return {}
    entries: dict[Path, dict[str, Any]] = {}
    for table in manifest.get("tables", {}).values():
        groups = table.get("formats", {}).values() if isinstance(table, dict) else [table]
        for group in groups:
            for entry in group:
                path = (manifest_dir / str(entry.get("path", ""))).resolve()
                if path.is_file() and path.stat().st_mtime_ns <= written:
                    entries[path] = entry
    return entries
