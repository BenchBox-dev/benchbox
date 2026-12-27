from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    REPLACED_FILES_FILENAME,
    SUPERSEDED_TABLES_FILENAME,
    directory_file_states,
    file_entries,
    file_sha256,
    forget_replaced_files,
    layout_requested,
    recorded_entry_files,
)
from benchbox.utils.part_publication import publication_lock, publish_json

logger = logging.getLogger(__name__)

STAGING_PREFIX = ".organized-"
_STAGING_OWNER = ".owner"
_WHOLE_TABLE = "/**"


@contextmanager
def staged_output(output_dir: Path) -> Iterator[Path]:
    from benchbox.utils.host_lock import try_lock, unlock

    output_dir.mkdir(parents=True, exist_ok=True)
    with publication_lock(output_dir, wait=True):
        _remove_abandoned_staging(output_dir)
        work = TemporaryDirectory(dir=output_dir, prefix=STAGING_PREFIX)
        owner = (Path(work.name) / _STAGING_OWNER).open("a+b")
        try_lock(owner.fileno())
    try:
        yield Path(work.name)
    finally:
        with publication_lock(output_dir, wait=True):
            unlock(owner.fileno())
            owner.close()
            work.cleanup()


def _remove_abandoned_staging(output_dir: Path) -> None:
    from benchbox.utils.host_lock import try_lock, unlock

    for staging in output_dir.glob(f"{STAGING_PREFIX}*"):
        marker = staging / _STAGING_OWNER
        if staging.is_symlink() or marker.is_symlink() or not marker.is_file():
            continue
        with marker.open("a+b") as owner:
            if not try_lock(owner.fileno()):
                continue
            unlock(owner.fileno())
        shutil.rmtree(staging)


@contextmanager
def removing_new_files_on_failure(directory: Path) -> Iterator[None]:
    before = set(directory_file_states(directory))
    existed = directory.exists()
    try:
        yield
    except Exception:
        for name in directory_file_states(directory).keys() - before:
            (directory / name).unlink()
        if directory.is_dir():
            for folder in sorted((path for path in directory.rglob("*") if path.is_dir()), reverse=True):
                if not any(folder.iterdir()):
                    folder.rmdir()
            if not existed and not any(directory.iterdir()):
                directory.rmdir()
        raise


def claim_table_directory(directory: Path, known: Collection[str]) -> None:
    output_dir, table = directory.parent, directory.name
    if not (output_dir / MANIFEST_FILENAME).is_file():
        return
    record = output_dir / REPLACED_FILES_FILENAME
    names = json.loads(record.read_bytes()) if record.is_file() else {}
    claim = f"{table}{_WHOLE_TABLE}"
    unfinished = claim in names.get(table, ())
    unlisted = directory_file_states(directory).keys() - set(known)
    if unlisted and not unfinished:
        return
    for name in unlisted:
        (directory / name).unlink()
    if not unfinished:
        publish_json(record, {**names, table: [*names.get(table, ()), claim]})


def matches_digest(path: Path, size_bytes: int, sha256: str | None) -> bool:
    return (
        sha256 is not None
        and not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == size_bytes
        and file_sha256(path) == sha256
    )


def _table_paths(table: str, names: Iterable[Any]) -> set[str]:
    owned = set()
    for name in names:
        relative = PurePosixPath(str(name))
        single_file = len(relative.parts) == 1 and relative.name.startswith(f"{table}.")
        if ".." not in relative.parts and (relative.parts[:1] == (table,) or single_file):
            owned.add(relative.as_posix())
    return owned


def _unreplaced_table_paths(output_dir: Path) -> dict[str, set[str]]:
    path = output_dir / REPLACED_FILES_FILENAME
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        recorded = {table: _table_paths(table, names) for table, names in json.loads(path.read_bytes()).items()}
    except (ValueError, AttributeError, TypeError) as exc:
        raise DatagenBackendError(f"Unreadable record of replaced files {path}: {exc}") from exc
    for table, names in recorded.items():
        if f"{table}{_WHOLE_TABLE}" in names:
            names.remove(f"{table}{_WHOLE_TABLE}")
            names.add(table)
            names.update(f"{table}/{name}" for name in directory_file_states(output_dir / table))
    return recorded


def _unchanged_member_files(output_dir: Path, name: str, recorded_bytes: Any) -> set[str]:
    path = output_dir / name
    if path.is_symlink() or not path.is_dir():
        return {name}
    members = [member for member in path.rglob("*") if member.is_symlink() or not member.is_dir()]
    if any(member.is_symlink() for member in members):
        return {name}
    if sum(member.stat().st_size for member in members) != recorded_bytes:
        return {name}
    return {member.relative_to(output_dir).as_posix() for member in members}


def owned_table_paths(output_dir: Path, manifest: Mapping[str, Any] | None) -> dict[str, set[str]]:
    owned = _unreplaced_table_paths(output_dir)
    for table, data in ((manifest or {}).get("tables") or {}).items():
        formats = data.get("formats", {}) if isinstance(data, dict) else {}
        files = owned.setdefault(table, set())
        for entry in (entry for entries in formats.values() for entry in entries):
            for name in _table_paths(table, recorded_entry_files(entry)):
                files |= _unchanged_member_files(output_dir, name, entry.get("size_bytes"))
    return owned


def record_replaceable_files(output_dir: Path, names: Mapping[str, Iterable[str]]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    publish_json(output_dir / REPLACED_FILES_FILENAME, {table: sorted(paths) for table, paths in names.items()})


def retire_manifest(
    output_dir: Path, owned: Mapping[str, set[str]], planned: Mapping[str, Iterable[str]] | None = None
) -> None:
    names = {table: set(paths) for table, paths in owned.items()}
    for table, paths in (planned or {}).items():
        names.setdefault(table, set()).update(paths)
    record_replaceable_files(output_dir, names)
    (output_dir / MANIFEST_FILENAME).unlink(missing_ok=True)


def _published_name(table: str, staged: Path, index: int, count: int) -> str:
    if len(staged.parts) > 1:
        return staged.as_posix()
    return f"{table}.parquet" if count == 1 else f"{table}/part-{index:05d}.parquet"


def _unowned_file_error(path: Path) -> DatagenBackendError:
    return DatagenBackendError(
        f"Refusing to replace {path}: this dataset's manifest does not list it. "
        f"Move it away or generate into a fresh directory."
    )


def refuse_unowned_files(
    output_dir: Path, tables: Iterable[str], owned: Mapping[str, set[str]], *, parquet_tables: Iterable[str] = ()
) -> None:
    for table in tables:
        names = owned.get(table, set())
        if any(PurePosixPath(name).parts[0] == table for name in names):
            _check_table_directory(output_dir, table, {}, names)
    for table in parquet_tables:
        path = output_dir / f"{table}.parquet"
        if path.name not in owned.get(table, ()) and (path.exists() or path.is_symlink()):
            raise _unowned_file_error(path)


def _check_table_directory(output_dir: Path, table: str, targets: Mapping[str, Any], owned: set[str]) -> None:
    directory = output_dir / table
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise DatagenBackendError(f"Refusing to write partition files through {directory}: not a regular directory")
    for path in directory.rglob("*") if directory.is_dir() else ():
        if path.is_dir() and not path.is_symlink():
            continue
        name = path.relative_to(output_dir).as_posix()
        staged = targets.get(name)
        if path.is_symlink() or not (
            name in owned or (staged is not None and matches_digest(path, staged.size_bytes, staged.sha256))
        ):
            raise _unowned_file_error(path)


def _remove_stale(output_dir: Path, table: str, stale: set[str]) -> None:
    for name in stale:
        path = output_dir / name
        if path.is_file() or path.is_symlink():
            path.unlink()
    directory = output_dir / table
    if not directory.is_dir():
        return
    for folder in sorted((path for path in directory.rglob("*") if path.is_dir()), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()
    if stale and not any(directory.iterdir()):
        directory.rmdir()


def remove_replaced_files(output_dir: Path, table: str, owned: Iterable[str], current: Iterable[Path]) -> None:
    kept = {path.resolve() for path in current}
    _remove_stale(output_dir, table, {name for name in owned if (output_dir / name).resolve() not in kept})


def remove_replaced_tables(output_dir: Path, owned: Mapping[str, set[str]], manifest: dict[str, Any]) -> None:
    for table in manifest["tables"]:
        entries = file_entries(manifest, [table])
        current = [output_dir / name for entry in entries for name in recorded_entry_files(entry)]
        remove_replaced_files(output_dir, table, owned.get(table, ()), current)
    forget_replaced_files(output_dir, manifest)


def _place_staged_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)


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
            for name, part in targets.items():
                target = output_dir / name
                if matches_digest(target, part.size_bytes, part.sha256):
                    continue
                _place_staged_file(part.path, target)
            remove_replaced_files(output_dir, table, owned.get(table, ()), [output_dir / name for name in targets])
    return {table: tuple(output_dir / name for name in targets) for table, targets in plan.items()}


def record_superseded_tables(output_dir: Path) -> None:
    manifest = _read_json(output_dir / MANIFEST_FILENAME)
    record_path = output_dir / SUPERSEDED_TABLES_FILENAME
    try:
        organization = manifest.get("data_organization") or {}
        replaced = {}
        for table, layout in (organization.get("tables") or {}).items():
            if layout_requested({"tables": {table: layout}}):
                continue
            for entry in file_entries(manifest, [table]):
                files = (entry.get("metadata") or {}).get("files")
                if files:
                    replaced[entry["path"]] = {
                        "table": table,
                        "bytes": entry["size_bytes"],
                        "files": [file["path"] for file in files],
                    }
        if replaced:
            with publication_lock(output_dir, wait=True):
                publish_json(record_path, {**_read_json(record_path), **replaced})
    except (DatagenBackendError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Not recording the replaced tables of %s: %s", output_dir, exc)


def remove_superseded_tables(output_dir: Path) -> None:
    record_path = output_dir / SUPERSEDED_TABLES_FILENAME
    if not (record_path.is_file() or record_path.is_symlink()):
        return
    manifest = _read_json(output_dir / MANIFEST_FILENAME)
    if not manifest:
        return
    try:
        with publication_lock(output_dir, wait=True):
            try:
                if record_path.is_symlink():
                    raise ValueError("the record is a symlink")
                _remove_recorded_tables(output_dir, manifest, json.loads(record_path.read_bytes()))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                logger.warning("Keeping replaced tables: cannot use %s: %s", record_path, exc)
            record_path.unlink(missing_ok=True)
    except (DatagenBackendError, OSError) as exc:
        logger.warning("Keeping replaced tables of %s: %s", output_dir, exc)


def _remove_recorded_tables(output_dir: Path, manifest: dict[str, Any], record: Mapping[str, Any]) -> None:
    listed = {entry["path"] for entry in file_entries(manifest, manifest["tables"])}
    for name, recorded in record.items():
        parts = PurePosixPath(name).parts
        if (
            name in listed
            or len(parts) != 4
            or parts[0] != "organized"
            or parts[1] not in ("delta", "iceberg")
            or ".." in parts
            or parts[3] != recorded["table"]
        ):
            continue
        directory = output_dir / name
        if _only_library_files(output_dir, directory, recorded):
            shutil.rmtree(directory)
            if not any(directory.parent.iterdir()):
                directory.parent.rmdir()


def _only_library_files(output_dir: Path, directory: Path, recorded: Mapping[str, Any]) -> bool:
    if not directory.is_dir() or directory.resolve() != output_dir.resolve() / directory.relative_to(output_dir):
        return False
    members = list(directory.rglob("*"))
    if any(member.is_symlink() for member in members):
        return False
    files = [member for member in members if member.is_file()]
    if sum(file.stat().st_size for file in files) != recorded["bytes"]:
        return False
    written = set(recorded["files"])
    for receipt in directory.glob("data-*/receipt.json"):
        folder = receipt.parent.name
        written.update({f"{folder}/receipt.json", f"{folder}/.receipt-sha256"})
        written.update(f"{folder}/{file['name']}" for file in _read_json(receipt).get("files", []))
    return all(
        (name := file.relative_to(directory)).as_posix() in written or _is_table_metadata(name.parts) for file in files
    )


def _is_table_metadata(parts: tuple[str, ...]) -> bool:
    if parts[0] in (".benchbox-commits", ".benchbox-owner"):
        return True
    if len(parts) != 2:
        return False
    folder, name = parts
    if folder == "_delta_log":
        return name.endswith((".json", ".crc"))
    return folder == "metadata" and (name.endswith((".avro", ".metadata.json")) or name == "version-hint.text")


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        document = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


__all__ = [
    "claim_table_directory",
    "matches_digest",
    "owned_table_paths",
    "publish_staged_tables",
    "record_replaceable_files",
    "record_superseded_tables",
    "refuse_unowned_files",
    "remove_replaced_files",
    "remove_replaced_tables",
    "remove_superseded_tables",
    "removing_new_files_on_failure",
    "retire_manifest",
    "staged_output",
]
