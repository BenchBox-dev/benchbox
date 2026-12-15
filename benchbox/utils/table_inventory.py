from __future__ import annotations

import json
import stat
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from os import scandir, stat_result
from pathlib import Path
from typing import Any, cast

from benchbox.utils.checksums import sha256_file, verify_source_sha256
from benchbox.utils.datagen_manifest import (
    compute_entry_size,
    manifest_format_preference,
    table_formats as table_formats,
)
from benchbox.utils.file_format import detect_data_format


@dataclass(frozen=True)
class TableInventory:
    format: str
    entries: list[dict[str, Any]]
    paths: list[Path]

    @property
    def value(self) -> Path | list[Path]:
        return self.paths[0] if len(self.paths) == 1 else self.paths


class ManifestPaths(dict[str, Path | list[Path]]):
    def __init__(self, tables: Mapping[str, TableInventory], *, manifest: dict[str, Any] | None = None) -> None:
        super().__init__((name, table.value) for name, table in tables.items())
        self.formats = {name: table.format for name, table in tables.items()}
        self.inventories = dict(tables)
        self.manifest = manifest


def _partition_members(root: Path) -> Iterable[tuple[Path, stat_result]]:
    pending = [root]
    while pending:
        with scandir(pending.pop()) as children:
            for child in children:
                if child.is_dir():
                    directory = Path(child.path)
                    yield directory, child.stat()
                    pending.append(directory)
                elif child.name.lower().endswith(".parquet") and child.is_file():
                    yield Path(child.path), child.stat()


def source_paths(paths: Iterable[Path], *, check_files: bool = True) -> list[Path]:
    files = cast(list[Path], paths) if isinstance(paths, list) else list(paths)
    seen: set[tuple[int, int] | Path] = set()

    def record(path: Path, info: stat_result | None) -> None:
        identity = (info.st_dev, info.st_ino) if info and info.st_ino else path.resolve()
        if identity in seen:
            raise ValueError(f"Manifest lists duplicate source file {path}")
        seen.add(identity)

    for path in files:
        try:
            info = path.stat()
        except FileNotFoundError:
            if check_files:
                raise ValueError(f"Manifest source is not a file: {path}") from None
            record(path, None)
            continue
        if check_files and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Manifest source is not a file: {path}")
        record(path, info)
        if stat.S_ISDIR(info.st_mode):
            for member, member_info in _partition_members(path):
                record(member, member_info)
    return files


def grouped_source_paths(tables: Mapping[str, Any]) -> dict[str, list[Path]]:
    grouped: dict[str, list[Path]] = {}
    for name, value in tables.items():
        entries = value if isinstance(value, list) else [value]
        grouped.setdefault(str(name).lower(), []).extend(
            path if isinstance(path, Path) else Path(path) for path in entries
        )
    for paths in grouped.values():
        if len(paths) > 1:
            source_paths(paths, check_files=False)
    return grouped


_PARTITION_RECEIPT = "_benchbox_parquet_checksums.json"


def _partition_receipt(path: Path) -> dict[str, Any] | None:
    receipt = path / _PARTITION_RECEIPT
    if receipt.is_symlink() or (receipt.exists() and not receipt.is_file()):
        raise ValueError(f"Invalid Parquet checksum receipt at {receipt}")
    if not receipt.exists():
        return None
    try:
        recorded = json.loads(receipt.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid Parquet checksum receipt at {receipt}") from exc
    if not isinstance(recorded, dict):
        raise ValueError(f"Invalid Parquet checksum receipt at {receipt}")
    return recorded


def _partition_files(path: Path) -> dict[str, Path]:
    files = {}
    receipt = path / _PARTITION_RECEIPT
    for child in path.rglob("*"):
        if child.is_symlink():
            raise ValueError(f"Unexpected Parquet partition symlink at {child}")
        if child.is_dir() or child == receipt:
            continue
        if child.suffix.lower() != ".parquet" or not child.is_file():
            raise ValueError(f"Unexpected Parquet partition file at {child}")
        files[child.relative_to(path).as_posix()] = child
    return files


def verify_parquet_entry(path: Path, entry: Mapping[str, Any], *, format: str | None = None) -> None:
    if (format or entry.get("format") or detect_data_format(path)).lower() != "parquet":
        return
    metadata = entry.get("metadata")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError(f"Invalid Parquet checksum metadata at {path}")
    checksum = entry.get("checksum")
    has_legacy_digest = checksum not in (None, "") or metadata.get("sha256") is not None
    has_inventory = "parquet_sha256" in metadata
    recorded = metadata.get("parquet_sha256")
    directory = bool(entry.get("is_directory"))
    if directory:
        if has_legacy_digest:
            raise ValueError(f"Invalid single-file checksum for partitioned Parquet at {path}")
        from_receipt = _partition_receipt(path)
        if from_receipt is not None:
            if has_inventory and recorded != from_receipt:
                raise ValueError(f"Parquet checksum receipt differs at {path}")
            recorded = from_receipt
            has_inventory = True
    if not has_inventory and (entry.get("conversion_options") or {}).get("physical_options"):
        raise ValueError(f"Missing Parquet checksum inventory at {path}")
    if has_inventory and not isinstance(recorded, dict):
        raise ValueError(f"Invalid Parquet checksum inventory at {path}")
    if recorded is None and not has_legacy_digest:
        return

    if path.is_symlink() or not (path.is_dir() if directory else path.is_file()):
        raise ValueError(f"Invalid Parquet source at {path}")

    files = _partition_files(path) if directory else {".": path}
    if recorded is not None and files.keys() != recorded.keys():
        raise ValueError(f"Parquet checksum inventory differs at {path}")
    for name, file in files.items():
        digest = sha256_file(file)
        if recorded is not None:
            expected = recorded[name]
            if not isinstance(expected, str) or expected.lower() != digest:
                raise ValueError(f"Parquet checksum mismatch at {file}")
        if has_legacy_digest:
            verify_source_sha256(str(path), digest, metadata.get("sha256"), checksum)


def parquet_manifest_errors(root: Path, manifest: Mapping[str, Any]) -> list[str]:
    errors = []
    for table in (manifest.get("tables") or {}).values():
        try:
            entries = table_formats(table).get("parquet", ())
            paths = source_paths((root / entry["path"] for entry in entries), check_files=False)
            for path, entry in zip(paths, entries, strict=True):
                verify_parquet_entry(path, entry, format="parquet")
        except KeyError:
            errors.append("Missing path in Parquet manifest entry")
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
    return errors


def _select_entries(
    manifest: dict[str, Any],
    table: str,
    requested: str | None,
    supported: Collection[str] | None,
    allow_directories: bool,
) -> tuple[str, list[dict[str, Any]]]:
    formats = table_formats(manifest["tables"][table])
    candidates = (requested.lower(),) if requested else (*manifest_format_preference(manifest), *formats)
    allowed = None if supported is None else {fmt.lower() for fmt in supported}
    for fmt in candidates:
        if allowed is not None and fmt not in allowed:
            continue
        if entries := formats.get(fmt):
            if not allow_directories and any(entry.get("is_directory") for entry in entries):
                continue
            return fmt, entries
    raise ValueError(
        f"Manifest table {table!r} has no complete file-based source for {requested or 'supported formats'}"
    )


def table_inventory(
    root: Path,
    manifest: dict[str, Any],
    table: str,
    *,
    requested: str | None = None,
    supported: Collection[str] | None = None,
    allow_directories: bool = False,
    require_sizes: bool = True,
) -> TableInventory:
    fmt, entries = _select_entries(manifest, table, requested, supported, allow_directories)
    paths = source_paths((root / entry["path"] for entry in entries), check_files=not allow_directories)
    for path, entry in zip(paths, entries, strict=True):
        if allow_directories:
            if entry.get("is_directory"):
                if not path.is_dir():
                    raise ValueError(f"Manifest source is not a directory: {path}")
            elif not path.is_file():
                raise ValueError(f"Manifest source is not a file: {path}")
        if (require_sizes or "size_bytes" in entry) and compute_entry_size(path) != entry.get("size_bytes"):
            raise ValueError(f"Manifest source size differs at {path}")
        verify_parquet_entry(path, entry, format=fmt)
    return TableInventory(fmt, entries, paths)
