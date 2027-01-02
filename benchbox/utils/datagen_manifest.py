from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Union

from benchbox.utils.cloud_storage import DatabricksPath, create_path_handler
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from benchbox.utils.file_format import detect_compression, detect_data_format
from benchbox.utils.source_files import refuse_repeated_sources
from benchbox.utils.version import get_package_version

if TYPE_CHECKING:
    from cloudpathlib import CloudPath

_CLOUD_PATH_TYPE: type[Any] | None = None


PathLike = Union[str, Path, "CloudPath"]

MANIFEST_FILENAME = "_datagen_manifest.json"
REPLACED_FILES_FILENAME = "_datagen_replaced_files.json"
SUPERSEDED_TABLES_FILENAME = "_datagen_superseded_tables.json"

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_DIGEST_WORKERS = 8


def recorded_size(path: Path, entry: Mapping[str, Any], digests: Mapping[str, str] | None = None) -> int:
    metadata = entry.get("metadata") or {}
    member_size = metadata.get("size_from_members")
    names = metadata.get("directory_files")
    if not isinstance(names, list) or not names:
        return -1 if member_size else compute_entry_size(path)
    for fmt, control in (("delta", "_delta_log"), ("iceberg", "metadata")):
        receipt = f".benchbox-{fmt}.json"
        if receipt not in names:
            continue
        record = path / receipt
        if record.is_symlink() or not record.is_file() or (path / control).is_symlink():
            return -1
        try:
            document = json.loads(record.read_bytes())
        except (OSError, ValueError):
            return -1
        files = document.get("files") if isinstance(document, dict) else None
        if not isinstance(files, dict) or set(names) != files.keys() | {receipt}:
            return -1
        if fmt == "iceberg":
            from benchbox.utils.native_datagen import is_table_location

            try:
                if not is_table_location("iceberg", path):
                    return -1
            except (OSError, ValueError):
                return -1
        for item in (path / control).rglob("*"):
            if item.is_symlink():
                return -1
            if item.is_file():
                name = item.relative_to(path).as_posix()
                if files.get(name) != ((digests or {}).get(name) or file_sha256(item)):
                    return -1
    if not member_size:
        return compute_entry_size(path)
    root = path.resolve()
    total = 0
    for name in names:
        if not isinstance(name, str) or Path(name).anchor or ".." in Path(name).parts:
            return -1
        member = path / name
        if member.is_symlink() or not member.is_file() or member.resolve() != root / name:
            return -1
        total += member.stat().st_size
    return total


def compute_entry_size(path: Path) -> int:
    if path.is_dir():
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return path.stat().st_size


def require_manifest_files(file_count: int, *, label: str, output_dir: PathLike) -> None:
    if file_count <= 0:
        raise RuntimeError(
            f"{label} data generation produced no table files in {output_dir}; "
            "refusing to write a manifest that lists no tables"
        )


def _is_subpath(candidate: Path, parent: Path) -> bool:
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def _utc_now_iso() -> str:

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _get_cloud_path_type() -> type[Any] | None:
    global _CLOUD_PATH_TYPE
    if _CLOUD_PATH_TYPE is None:
        try:
            cloud_path_type = importlib.import_module("cloudpathlib").CloudPath
        except ImportError:
            return None
        _CLOUD_PATH_TYPE = cloud_path_type
    return _CLOUD_PATH_TYPE


@dataclass
class ManifestTableEntry:
    path: str
    size_bytes: int
    row_count: int
    checksum: str | None = None
    format: str | None = None
    metadata: dict[str, Any] | None = None
    is_directory: bool | None = None
    sha256: str | None = None

    def to_json(self) -> dict[str, Any]:

        data = asdict(self)
        return {k: v for k, v in data.items() if v is not None}


def _ensure_path(path: PathLike) -> Path | CloudPath | DatabricksPath:

    if isinstance(path, (Path,)):
        return path
    cloud_path_type = _get_cloud_path_type()
    if cloud_path_type is not None and isinstance(path, cloud_path_type):
        return path
    return create_path_handler(path)


def _normalise_to_root(root: Path | CloudPath, path: PathLike) -> tuple[Path | CloudPath | DatabricksPath, str]:

    resolved = _ensure_path(path)
    local_root = root.resolve() if isinstance(root, Path) else root

    if isinstance(resolved, Path) and not resolved.is_absolute():
        cwd_resolved = resolved.resolve()
        if isinstance(local_root, Path) and _is_subpath(cwd_resolved, local_root):
            resolved = cwd_resolved
        elif isinstance(local_root, Path):
            resolved = (local_root / resolved).resolve()
    elif isinstance(resolved, Path):
        resolved = resolved.resolve()

    cloud_path_type = _get_cloud_path_type()
    if cloud_path_type is not None and isinstance(resolved, cloud_path_type):
        try:
            rel = resolved.relative_to(local_root)
            return resolved, rel.as_posix()
        except (ValueError, TypeError, AttributeError):
            return resolved, resolved.path

    try:
        rel_path = resolved.relative_to(local_root)
        return resolved, rel_path.as_posix()
    except (ValueError, TypeError, AttributeError):
        if hasattr(resolved, "as_posix"):
            return resolved, resolved.as_posix()
        return resolved, str(resolved)


def resolve_compression_metadata(source: Any) -> dict[str, Any]:

    enabled = False
    compression_type = None
    compression_level = None

    if hasattr(source, "should_use_compression"):
        try:
            enabled = bool(source.should_use_compression())
        except Exception:
            enabled = False

    if enabled:
        compression_type = getattr(source, "compression_type", None)
        compression_level = getattr(source, "compression_level", None)
    else:
        compression_type = None
        compression_level = None

    return {
        "enabled": enabled,
        "type": compression_type,
        "level": compression_level,
    }


def manifest_matches_compression(manifest: dict[str, Any], expected: dict[str, Any]) -> bool:
    if "compression" in manifest:
        return manifest["compression"] == expected
    return not expected["enabled"] and all(
        detect_compression(entry["path"]) is None
        for table in manifest.get("tables", {})
        for entry in get_table_files(manifest, table)
    )


class DataGenerationManifest:
    def __init__(
        self,
        *,
        output_dir: PathLike,
        benchmark: str,
        scale_factor: float,
        compression: dict[str, Any] | None = None,
        parallel: int | None = None,
        seed: int | None = None,
        extra_metadata: dict[str, Any] | None = None,
        formats: list[str] | None = None,
        stamp: bool = True,
        generator_backend: str | None = None,
        generator_backend_version: str | None = None,
        parquet_writer: str | None = None,
        parquet_row_group_size: int | None = None,
    ) -> None:
        self._root = _ensure_path(output_dir)
        self._benchmark = benchmark
        self._stamp = stamp
        self._scale_factor = scale_factor
        self._compression = compression or {"enabled": False, "type": None, "level": None}
        self._parallel = int(parallel) if parallel not in (None, 0) else 1
        self._seed = int(seed) if seed is not None else None
        self._extra_metadata = extra_metadata or {}
        self._formats = formats or ["tbl"]
        self._generator_backend = str(generator_backend).lower() if generator_backend is not None else None
        self._generator_backend_version = (
            str(generator_backend_version) if generator_backend_version is not None else None
        )
        self._parquet_writer = str(parquet_writer) if parquet_writer is not None else None
        self._parquet_row_group_size = int(parquet_row_group_size) if parquet_row_group_size is not None else None
        self._tables: dict[str, dict[str, list[ManifestTableEntry]]] = {}

    @property
    def manifest_path(self) -> Path | CloudPath:

        return self._root / MANIFEST_FILENAME

    def add_entry(
        self,
        table_name: str,
        file_path: PathLike,
        *,
        row_count: int,
        size_bytes: int | None = None,
        checksum: str | None = None,
        format: str = "tbl",
        metadata: dict[str, Any] | None = None,
        sha256: str | None = None,
    ) -> None:

        resolved, manifest_path = _normalise_to_root(self._root, file_path)

        size = size_bytes
        if size is None and hasattr(resolved, "stat"):
            try:
                size = int(resolved.stat().st_size)
            except Exception:
                size = 0

        entry = ManifestTableEntry(
            path=manifest_path,
            size_bytes=int(size or 0),
            row_count=int(row_count),
            checksum=checksum,
            format=format,
            metadata=metadata,
            is_directory=True if isinstance(resolved, Path) and resolved.is_dir() else None,
            sha256=sha256,
        )

        if table_name not in self._tables:
            self._tables[table_name] = {}
        if format not in self._tables[table_name]:
            self._tables[table_name][format] = []

        self._tables[table_name][format].append(entry)

        if format not in self._formats:
            self._formats.append(format)

    def extend(self, table_name: str, entries: Iterable[ManifestTableEntry], format: str = "tbl") -> None:

        if table_name not in self._tables:
            self._tables[table_name] = {}
        if format not in self._tables[table_name]:
            self._tables[table_name][format] = []

        self._tables[table_name][format].extend(entries)

        if format not in self._formats:
            self._formats.append(format)

    def file_counts(self) -> tuple[int, int]:

        table_count = len(self._tables)
        file_count = sum(
            len(entries) for format_entries in self._tables.values() for entries in format_entries.values()
        )
        return table_count, file_count

    def _direct_native_parquet(self) -> bool:
        return "parquet_compression" in self._extra_metadata and self._generator_backend == NATIVE_BACKEND_NAME

    def _datagen_stamp(self) -> dict[str, Any]:
        datagen_stamp: dict[str, Any] = {}
        direct_parquet = self._direct_native_parquet()
        if self._stamp:
            try:
                from benchbox.utils.datagen_contract import recorded_output_stamp
                from benchbox.utils.datagen_version import (
                    compute_datagen_identity_hash,
                    current_datagen_stamp,
                    get_benchmark_datagen_version,
                    is_byte_identical_backend_output,
                    is_byte_identical_source_data,
                )

                output_stamp = recorded_output_stamp(self._extra_metadata)
                datagen_stamp = current_datagen_stamp(
                    self._benchmark,
                    backend=self._generator_backend,
                    backend_version=self._generator_backend_version,
                )
                formats_lower = {str(fmt).strip().lower() for fmt in self._formats if str(fmt).strip()}
                parquet_only = "parquet" in formats_lower and not bool(formats_lower & {"tbl", "csv", "dat"})
                has_parquet_metadata = self._parquet_writer is not None or self._parquet_row_group_size is not None
                if (
                    has_parquet_metadata
                    and not direct_parquet
                    and "parquet_data_generation_identity_hash" not in self._extra_metadata
                ):
                    datagen_stamp["parquet_data_generation_identity_hash"] = compute_datagen_identity_hash(
                        self._benchmark,
                        backend=self._generator_backend,
                        backend_version=self._generator_backend_version,
                        parquet_writer=self._parquet_writer,
                        parquet_row_group_size=self._parquet_row_group_size,
                        scale_factor=self._scale_factor,
                        output_stamp=output_stamp,
                    )
                if parquet_only and not direct_parquet:
                    byte_identical = is_byte_identical_backend_output(
                        self._benchmark,
                        backend_version=self._generator_backend_version,
                        parquet_writer=self._parquet_writer,
                        scale_factor=self._scale_factor,
                        output_stamp=output_stamp,
                    )
                    has_distinct_identity = (
                        (
                            self._generator_backend is not None
                            and self._generator_backend != "legacy"
                            and not byte_identical
                        )
                        or has_parquet_metadata
                        or get_benchmark_datagen_version(self._benchmark, self._generator_backend) > 1
                    )
                    if has_distinct_identity and "data_generation_identity_hash" not in self._extra_metadata:
                        datagen_stamp["data_generation_identity_hash"] = compute_datagen_identity_hash(
                            self._benchmark,
                            backend=self._generator_backend,
                            backend_version=self._generator_backend_version,
                            parquet_writer=self._parquet_writer,
                            parquet_row_group_size=self._parquet_row_group_size,
                            scale_factor=self._scale_factor,
                            output_stamp=output_stamp,
                        )
                else:
                    source_byte_identical = is_byte_identical_source_data(
                        self._benchmark,
                        backend_version=self._generator_backend_version,
                        scale_factor=self._scale_factor,
                        output_stamp=output_stamp,
                    )
                    has_distinct_source_identity = (
                        self._generator_backend is not None
                        and self._generator_backend != "legacy"
                        and not source_byte_identical
                    ) or get_benchmark_datagen_version(self._benchmark, self._generator_backend) > 1
                    if has_distinct_source_identity and "data_generation_identity_hash" not in self._extra_metadata:
                        datagen_stamp["data_generation_identity_hash"] = compute_datagen_identity_hash(
                            self._benchmark,
                            backend=self._generator_backend,
                            backend_version=self._generator_backend_version,
                            scale_factor=self._scale_factor,
                            output_stamp=output_stamp,
                        )
            except Exception as exc:
                logging.getLogger(__name__).debug("datagen stamp unavailable for %s: %s", self._benchmark, exc)
        return datagen_stamp

    def to_dict(self) -> dict[str, Any]:

        tables_data = {}
        for table_name, format_entries in self._tables.items():
            tables_data[table_name] = {
                "formats": {
                    format_name: [entry.to_json() for entry in entries]
                    for format_name, entries in format_entries.items()
                }
            }

        datagen_stamp = self._datagen_stamp()

        manifest: dict[str, Any] = {
            "version": 2,
            "benchmark": self._benchmark.lower(),
            "scale_factor": float(self._scale_factor),
            "formats": list(self._formats),
            "format_preference": list(self._formats),
            "compression": self._compression,
            "parallel": self._parallel,
            "created_at": _utc_now_iso(),
            "generator_version": get_package_version(),
            "tables": tables_data,
        }

        if self._seed is not None:
            manifest["seed"] = self._seed

        if self._generator_backend is not None:
            manifest["generator_backend"] = self._generator_backend

        if self._generator_backend_version is not None:
            manifest["generator_backend_version"] = self._generator_backend_version

        if self._parquet_writer is not None:
            manifest["parquet_writer"] = self._parquet_writer

        if self._parquet_row_group_size is not None:
            manifest["parquet_row_group_size"] = self._parquet_row_group_size

        if self._extra_metadata:
            manifest.update(self._extra_metadata)

        if "generator_binary_sha256" in self._extra_metadata:
            datagen_stamp.pop("generator_binary_sha256", None)

        manifest.update(datagen_stamp)

        if self._direct_native_parquet() and "parquet_data_generation_identity_hash" not in manifest:
            from benchbox.utils.datagen_version import native_parquet_identity

            manifest["parquet_data_generation_identity_hash"] = native_parquet_identity(
                manifest,
                parquet_writer=manifest["parquet_writer"],
                parquet_row_group_size=manifest.get("parquet_row_group_size"),
                table_layouts=manifest.get("parquet_table_layouts"),
            )

        if (
            "generator_binary_sha256" in self._extra_metadata
            and self._extra_metadata["generator_binary_sha256"] is None
        ):
            manifest.pop("generator_binary_sha256", None)

        return manifest

    def write(self) -> Path | CloudPath:

        manifest = self.to_dict()
        target = self.manifest_path

        if isinstance(target, Path):
            target.parent.mkdir(parents=True, exist_ok=True)
            stamp_file_digests(manifest, target.parent)

        from benchbox.utils.part_publication import publish_json

        publish_json(target, manifest, sort_keys=False, allow_nan=True)
        if isinstance(target, Path):
            from benchbox.utils.organized_publication import remove_superseded_tables

            forget_replaced_files(target.parent, manifest)
            remove_superseded_tables(target.parent)
        return target


def forget_replaced_files(output_dir: Path, manifest: dict[str, Any]) -> None:
    record = output_dir / REPLACED_FILES_FILENAME
    if record.is_symlink():
        return
    try:
        replaced = json.loads(record.read_bytes())
    except FileNotFoundError:
        return
    listed = {str(entry.get("path")) for entry in file_entries(manifest, None)}
    remaining = {
        table: kept
        for table, names in replaced.items()
        if (
            kept := [
                name
                for name in names
                if listed.isdisjoint({name, *(parent.as_posix() for parent in PurePosixPath(name).parents)})
                and (output_dir / name.removesuffix("/**")).exists()
            ]
        )
    }
    if remaining:
        from benchbox.utils.part_publication import publish_json

        publish_json(record, remaining)
    else:
        record.unlink(missing_ok=True)


def summarise_manifest(manifest: dict[str, Any]) -> tuple[int, int]:

    tables = manifest.get("tables", {}) or {}
    table_count = len(tables)
    file_count = 0
    for table_data in tables.values():
        formats = table_data.get("formats", {}) if isinstance(table_data, dict) else {}
        for entries in formats.values():
            file_count += len(entries or [])

    return table_count, file_count


def load_manifest(manifest_path: Path | CloudPath) -> dict[str, Any]:
    with open(manifest_path, encoding="utf-8") as f:
        return json.load(f)


def select_source_provenance(source: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: source[key] for key in keys if key in source}


def read_source_manifest(source_dir: PathLike) -> dict[str, Any]:
    try:
        manifest = load_manifest(Path(str(source_dir)) / MANIFEST_FILENAME)
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def read_source_generator(source_dir: PathLike) -> tuple[str | None, str | None]:
    manifest = read_source_manifest(source_dir)
    backend = manifest.get("generator_backend")
    version = manifest.get("generator_backend_version")
    return (
        str(backend).strip().lower() if isinstance(backend, str) and backend.strip() else None,
        str(version).strip() if isinstance(version, str) and version.strip() else None,
    )


PARQUET_SOURCE_FIELDS = ("parquet_writer", "parquet_row_group_size", "parquet_compression")


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def recorded_sha256(entry: dict[str, Any]) -> str | None:
    value = entry.get("sha256")
    if value is not None and (not isinstance(value, str) or not _SHA256_RE.fullmatch(value)):
        raise ValueError(f"Invalid SHA-256 digest recorded for {entry.get('path')}")
    return value


def file_entries(manifest: dict[str, Any], tables: Iterable[str] | None) -> Iterator[dict[str, Any]]:
    selected = manifest.get("tables", {})
    names = list(selected) if tables is None else list(tables)
    for name in names:
        table = selected.get(name)
        if isinstance(table, list):
            groups: Iterable[Any] = [table]
        elif isinstance(table, dict) and isinstance(table.get("formats"), dict):
            groups = table["formats"].values()
        else:
            raise ValueError(f"Manifest has no entries for table {name}")
        for entries in groups:
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f"Malformed manifest entry for table {name}")
                yield entry


def manifest_entry_path(root: Path, entry: dict[str, Any]) -> Path:
    path = root / str(entry.get("path", ""))
    kind_ok = path.is_dir() if entry.get("is_directory") else path.is_file()
    if not _is_subpath(path.resolve(), root.resolve()) or path.is_symlink() or not kind_ok:
        kind = "directory" if entry.get("is_directory") else "regular file"
        raise ValueError(f"Manifest entry is not a {kind} under {root}: {entry.get('path')}")
    return path


def layout_requested(layout: Mapping[str, Any] | None) -> bool:
    return any(
        table.get("sort") or table.get("partition") or table.get("cluster")
        for table in ((layout or {}).get("tables") or {}).values()
    )


def recorded_entry_files(entry: Mapping[str, Any]) -> list[str]:
    path = str(entry.get("path", ""))
    inside = (entry.get("metadata") or {}).get("directory_files")
    return [path] if inside is None else [f"{path}/{name}" for name in inside]


def _tree_files(directory: Path) -> list[Path]:
    members = sorted(directory.rglob("*"))
    if not members or any(member.is_symlink() for member in members):
        raise ValueError(f"Directory entry is empty or contains symlinks: {directory}")
    return [member for member in members if member.is_file()]


def _tree_digest(directory: Path, digests: Mapping[Path, str]) -> str:
    listing = "".join(f"{file.relative_to(directory).as_posix()}\0{digest}\n" for file, digest in digests.items())
    return hashlib.sha256(listing.encode("utf-8")).hexdigest()


def directory_sha256(directory: Path, known: Mapping[str, str]) -> str:
    return _tree_digest(
        directory,
        {
            file: known.get(file.relative_to(directory).as_posix()) or file_sha256(file)
            for file in _tree_files(directory)
        },
    )


def _digests(root: Path, entries: list[dict[str, Any]]) -> list[str]:
    paths = [manifest_entry_path(root, entry) for entry in entries]
    trees = {path: _tree_files(path) for path in paths if path.is_dir()}
    files = [path for path in paths if path not in trees] + [file for tree in trees.values() for file in tree]
    with ThreadPoolExecutor(max_workers=min(_DIGEST_WORKERS, len(files) or 1)) as pool:
        digests = dict(zip(files, pool.map(file_sha256, files), strict=True))
    for directory, members in trees.items():
        digests[directory] = _tree_digest(directory, {member: digests[member] for member in members})
    return [digests[path] for path in paths]


def stamp_file_digests(manifest: dict[str, Any], root: Path) -> None:
    base = root.resolve()
    pending = []
    for entry in file_entries(manifest, None):
        path = root / str(entry.get("path", ""))
        if recorded_sha256(entry) is not None or "checksum" in entry or not _is_subpath(path.resolve(), base):
            continue
        if path.is_dir() and not path.is_symlink():
            entry["is_directory"] = True
        pending.append(entry)
    for entry, digest in zip(pending, _digests(root, pending), strict=True):
        entry["sha256"] = digest


def write_generated_manifest(manifest: dict[str, Any], output_dir: Path) -> Path:
    stamp_file_digests(manifest, output_dir)
    from benchbox.utils.part_publication import publish_json

    return publish_json(output_dir / MANIFEST_FILENAME, manifest, sort_keys=False, allow_nan=True, end="")


def verify_file_digests(manifest: dict[str, Any], root: Path, tables: Iterable[str] | None = None) -> None:
    entries = list(file_entries(manifest, tables))
    if not entries:
        raise ValueError("No manifest entries to verify")
    expected = [recorded_sha256(entry) for entry in entries]
    missing = [entry.get("path") for entry, digest in zip(entries, expected, strict=True) if digest is None]
    if missing:
        raise ValueError(f"Manifest entries have no SHA-256 digest: {missing}")
    changed = [
        entry.get("path")
        for entry, recorded, actual in zip(entries, expected, _digests(root, entries), strict=True)
        if recorded != actual
    ]
    if changed:
        raise ValueError(f"Files changed since generation: {changed}")


def generation_entries(manifest_dir: Path | None) -> dict[Path, dict[str, Any]]:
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
                if not path.is_file():
                    continue
                stat = path.stat()
                if stat.st_mtime_ns <= written and entry.get("size_bytes") == stat.st_size:
                    entries[path] = entry
    return entries


def get_table_files(
    manifest: dict[str, Any],
    table_name: str,
    format: str | None = None,
    *,
    skip_directory_only_formats: bool = False,
) -> list[dict[str, Any]]:
    tables = manifest.get("tables", {})
    if table_name not in tables:
        return []

    table_data = tables[table_name]

    if isinstance(table_data, list):
        return table_data
    if not isinstance(table_data, dict):
        return []

    formats_dict = table_data.get("formats", {})

    if format:
        return formats_dict.get(format, [])

    preferred_order = manifest.get("format_preference") or manifest.get("formats") or []
    if not skip_directory_only_formats:
        return _select_any_entries(formats_dict, preferred_order)
    return _select_file_based_entries(formats_dict, preferred_order)


def _all_directory_entries(entries: list) -> bool:
    return bool(entries) and all(isinstance(e, dict) and e.get("is_directory", False) for e in entries)


def _select_any_entries(formats_dict: dict, preferred_order: list) -> list[dict[str, Any]]:
    if preferred_order:
        for fmt in preferred_order:
            entries = formats_dict.get(fmt)
            if entries:
                return entries
    for entries in formats_dict.values():
        if entries:
            return entries
    return []


def _select_file_based_entries(formats_dict: dict, preferred_order: list) -> list[dict[str, Any]]:
    if preferred_order:
        for fmt in preferred_order:
            entries = formats_dict.get(fmt)
            if entries and not _all_directory_entries(entries):
                return entries
    for entries in formats_dict.values():
        if entries and not _all_directory_entries(entries):
            return entries
    for entries in formats_dict.values():
        if entries:
            return entries
    return []


def get_available_formats(manifest: dict[str, Any], table_name: str | None = None) -> list[str]:
    if table_name:
        tables = manifest.get("tables", {})
        table_entry = tables.get(table_name)
        if isinstance(table_entry, dict):
            formats_section = table_entry.get("formats")
            if isinstance(formats_section, dict):
                return list(formats_section.keys())
        return []

    formats = manifest.get("formats") or []
    return list(formats) if formats else ["tbl"]


def _recorded_table_formats(manifest: dict, table_name: str) -> dict:
    tables = manifest.get("tables", {})
    if not isinstance(tables, dict):
        raise ValueError("Invalid source manifest: expected a table mapping")
    table = tables.get(table_name, {})
    if isinstance(table, list):
        formats: dict[str, list] = {}
        for entry in table:
            path = entry.get("path") if isinstance(entry, dict) else None
            if not isinstance(path, str) or not path:
                raise ValueError(f"Invalid legacy file path for table {table_name}")
            formats.setdefault(detect_data_format(path), []).append(entry)
        if len(formats) > 1:
            raise ValueError(f"Mixed legacy file formats for table {table_name}")
        return formats or {"tbl": []}
    if not isinstance(table, dict) or not isinstance(table.get("formats", {}), dict):
        raise ValueError(f"Invalid formats for table {table_name}")
    return table.get("formats", {})


def resolve_table_source(source_dir: Path, table_name: str) -> tuple[str, list[Path]] | None:
    resolved = resolve_table_source_with_entries(source_dir, table_name)
    return (resolved[0], resolved[1]) if resolved is not None else None


def resolve_table_source_with_entries(
    source_dir: Path, table_name: str, *, expected_scale: float | None = None
) -> tuple[str, list[Path], list[dict[str, Any]]] | None:
    source_root = source_dir.resolve()
    manifest_path = source_root / MANIFEST_FILENAME
    try:
        manifest = load_manifest(manifest_path)
    except FileNotFoundError:
        if manifest_path.is_symlink():
            raise
        return _discover_table_source(source_root, table_name)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("tables"), dict):
        raise ValueError(f"Invalid table inventory in {manifest_path}")
    if expected_scale is not None:
        scale = manifest.get("scale_factor")
        if isinstance(scale, bool) or scale != expected_scale:
            raise ValueError(f"Expected {table_name} scale factor {expected_scale}, found {scale!r} in {manifest_path}")
    formats = _recorded_table_formats(manifest, table_name)
    if formats:
        for fmt in ("tbl", "parquet", "delta", "iceberg"):
            entries = formats.get(fmt, [])
            if not isinstance(entries, list):
                raise ValueError(f"Invalid {fmt} file list for table {table_name}")
            paths: list[Path] = []
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not entry["path"]:
                    raise ValueError(f"Invalid {fmt} file path for table {table_name}")
                candidate = (source_dir / entry["path"]).resolve()
                if not candidate.is_relative_to(source_root):
                    raise ValueError(f"Manifest path escapes source directory: {entry['path']!r}")
                paths.append(candidate)
            if paths:
                refuse_repeated_sources({table_name: paths})
                directory_table = fmt in {"delta", "iceberg"}
                if directory_table and len(paths) != 1:
                    raise ValueError(f"Expected one {fmt} directory for table {table_name}, found {len(paths)}")
                is_source = Path.is_dir if directory_table else Path.is_file
                if not all(is_source(path) for path in paths):
                    return None
                return fmt, paths, entries
    return None


def _discover_table_source(source_dir: Path, table_name: str) -> tuple[str, list[Path], list[dict[str, Any]]] | None:
    delimited = re.compile(rf"{re.escape(table_name)}\.tbl(?P<shard>\.\d+)?(?P<codec>\.(?:zst|gz|bz2|xz))?")
    groups: dict[tuple[bool, bool, str], list[Path]] = {}
    for candidate in sorted(source_dir.glob(f"{table_name}.tbl*")):
        match = delimited.fullmatch(candidate.name)
        if match is not None and candidate.is_file():
            codec = match["codec"] or ""
            groups.setdefault((not codec, match["shard"] is None, codec), []).append(candidate)
    if groups:
        return "tbl", groups[min(groups)], []
    parquet_path = source_dir / f"{table_name}.parquet"
    if parquet_path.is_file():
        return "parquet", [parquet_path], []
    for delta_candidate in (source_dir / "organized" / "delta" / table_name, source_dir / table_name):
        if (delta_candidate / "_delta_log").is_dir():
            return "delta", [delta_candidate], []
    for iceberg_candidate in (source_dir / "organized" / "iceberg" / table_name, source_dir / table_name):
        if (iceberg_candidate / "metadata").is_dir():
            return "iceberg", [iceberg_candidate], []
    return None


def iter_table_source_batches(fmt: str, paths: list[Path]) -> Iterator[Any]:
    if fmt == "parquet":
        import pyarrow.parquet as pq

        for path in paths:
            with pq.ParquetFile(path) as parquet:
                yield from parquet.iter_batches(batch_size=65_536)
    elif fmt == "delta":
        from deltalake import DeltaTable

        yield from DeltaTable(str(paths[0])).to_pyarrow_dataset().to_batches()
    elif fmt == "iceberg":
        yield from _iceberg_scan(paths[0]).to_arrow_batch_reader()
    else:
        raise ValueError(f"Unsupported Arrow table source format: {fmt!r}")


def _iceberg_scan(table_dir: Path) -> Any:
    from benchbox.utils.iceberg_layout import open_iceberg_directory

    return open_iceberg_directory(table_dir).scan()


def read_table_source_arrow(fmt: str, paths: list[Path]) -> Any:
    import pyarrow as pa

    if fmt == "parquet":
        import pyarrow.parquet as pq

        tables = [pq.read_table(path, partitioning=None) for path in paths]
        return pa.concat_tables(tables) if len(tables) > 1 else tables[0]
    if fmt == "delta":
        from deltalake import DeltaTable

        return DeltaTable(str(paths[0])).to_pyarrow_table()
    if fmt == "iceberg":
        return _iceberg_scan(paths[0]).to_arrow()
    raise ValueError(f"Unsupported Arrow table source format: {fmt!r}")
