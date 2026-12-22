from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, REPLACED_FILES_FILENAME, file_sha256
from benchbox.utils.part_publication import publication_lock, publish_json

STAGING_PREFIX = ".organized-"


@contextmanager
def staged_output(output_dir: Path) -> Iterator[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir, prefix=STAGING_PREFIX) as work:
        yield Path(work)


def matches_digest(path: Path, size_bytes: int, sha256: str | None) -> bool:
    return (
        sha256 is not None
        and not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == size_bytes
        and file_sha256(path) == sha256
    )


def _table_paths(table: str, names: Iterable[Any]) -> set[str]:
    single_files = {f"{table}.parquet", f"{table}.vortex"}
    owned = set()
    for name in names:
        relative = PurePosixPath(str(name))
        if ".." not in relative.parts and (relative.parts[:1] == (table,) or str(relative) in single_files):
            owned.add(relative.as_posix())
    return owned


def _unreplaced_table_paths(output_dir: Path) -> dict[str, set[str]]:
    path = output_dir / REPLACED_FILES_FILENAME
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        return {table: _table_paths(table, names) for table, names in json.loads(path.read_bytes()).items()}
    except (ValueError, AttributeError, TypeError) as exc:
        raise DatagenBackendError(f"Unreadable record of replaced files {path}: {exc}") from exc


def owned_table_paths(output_dir: Path, manifest: Mapping[str, Any] | None) -> dict[str, set[str]]:
    owned = _unreplaced_table_paths(output_dir)
    for table, data in ((manifest or {}).get("tables") or {}).items():
        formats = data.get("formats", {}) if isinstance(data, dict) else {}
        names = (entry.get("path", "") for entries in formats.values() for entry in entries)
        owned.setdefault(table, set()).update(_table_paths(table, names))
    return owned


def retire_manifest(
    output_dir: Path, owned: Mapping[str, set[str]], planned: Mapping[str, Iterable[str]] | None = None
) -> None:
    names = {table: set(paths) for table, paths in owned.items()}
    for table, paths in (planned or {}).items():
        names.setdefault(table, set()).update(paths)
    output_dir.mkdir(parents=True, exist_ok=True)
    publish_json(output_dir / REPLACED_FILES_FILENAME, {table: sorted(paths) for table, paths in names.items()})
    (output_dir / MANIFEST_FILENAME).unlink(missing_ok=True)


def _published_name(table: str, staged: Path, index: int, count: int) -> str:
    if len(staged.parts) > 1:
        return staged.as_posix()
    return f"{table}.parquet" if count == 1 else f"{table}/part-{index:05d}.parquet"


def _check_table_directory(output_dir: Path, table: str, targets: Mapping[str, Any], owned: set[str]) -> None:
    directory = output_dir / table
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise DatagenBackendError(f"Refusing to write partition files through {directory}: not a regular directory")
    if table in owned:
        return
    for path in directory.rglob("*") if directory.is_dir() else ():
        if path.is_dir() and not path.is_symlink():
            continue
        name = path.relative_to(output_dir).as_posix()
        staged = targets.get(name)
        if path.is_symlink() or not (
            name in owned or (staged is not None and matches_digest(path, staged.size_bytes, staged.sha256))
        ):
            raise DatagenBackendError(
                f"Refusing to replace {path}: this dataset's manifest does not list it. "
                f"Move it away or generate into a fresh directory."
            )


def _remove_stale(output_dir: Path, table: str, stale: set[str]) -> None:
    for name in stale:
        path = output_dir / name
        if path.is_file() or path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
    directory = output_dir / table
    if not directory.is_dir():
        return
    for folder in sorted((path for path in directory.rglob("*") if path.is_dir()), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()
    if stale and not any(directory.iterdir()):
        directory.rmdir()


def remove_replaced_files(output_dir: Path, table: str, owned: Iterable[str], current: Iterable[Path]) -> None:
    files = [path.resolve() for path in current]
    kept = {*files, *(parent for file in files for parent in file.parents)}
    _remove_stale(output_dir, table, {name for name in owned if (output_dir / name).resolve() not in kept})


def publish_staged_tables(
    staging: Path, output_dir: Path, tables: Mapping[str, tuple[Any, ...]], owned: Mapping[str, set[str]]
) -> dict[str, tuple[Path, ...]]:
    plan = {
        table: {
            _published_name(table, part.path.relative_to(staging), index, len(parts)): part
            for index, part in enumerate(parts)
        }
        for table, parts in tables.items()
    }
    with publication_lock(output_dir, wait=True):
        for table, targets in plan.items():
            if any("/" in name for name in targets):
                _check_table_directory(output_dir, table, targets, owned.get(table, set()))
        retire_manifest(output_dir, owned, plan)
        for table, targets in plan.items():
            if table in owned.get(table, ()):
                _remove_stale(output_dir, table, {table})
            for name, part in targets.items():
                target = output_dir / name
                if matches_digest(target, part.size_bytes, part.sha256):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(part.path, target)
            remove_replaced_files(output_dir, table, owned.get(table, ()), [output_dir / name for name in targets])
    return {table: tuple(output_dir / name for name in targets) for table, targets in plan.items()}


__all__ = [
    "matches_digest",
    "owned_table_paths",
    "publish_staged_tables",
    "remove_replaced_files",
    "retire_manifest",
    "staged_output",
]
