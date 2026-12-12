from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from benchbox.utils.datagen_manifest import compute_entry_size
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
    def __init__(self, tables: Mapping[str, TableInventory]) -> None:
        super().__init__((name, table.value) for name, table in tables.items())
        self.formats = {name: table.format for name, table in tables.items()}


def source_paths(paths: Iterable[Path], *, check_files: bool = True) -> list[Path]:
    files = cast(list[Path], paths) if isinstance(paths, list) else list(paths)
    seen = set()
    for path in files:
        resolved = path.resolve()
        if resolved in seen:
            raise ValueError(f"Manifest lists duplicate source file {path}")
        seen.add(resolved)
        if check_files and not path.is_file():
            raise ValueError(f"Manifest source is not a file: {path}")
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


def table_formats(data: Any) -> dict[str, list[dict[str, Any]]]:
    if isinstance(data, list):
        return {detect_data_format(data[0]["path"]): data} if data else {}
    return data["formats"]


def _select_entries(
    manifest: dict[str, Any],
    table: str,
    requested: str | None,
    supported: Collection[str] | None,
    allow_directories: bool,
) -> tuple[str, list[dict[str, Any]]]:
    formats = table_formats(manifest["tables"][table])
    preference = manifest.get("format_preference") or manifest.get("formats") or ()
    candidates = (requested,) if requested else (*preference, *formats)
    for fmt in candidates:
        if supported is not None and fmt not in supported:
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
    return TableInventory(fmt, entries, paths)
