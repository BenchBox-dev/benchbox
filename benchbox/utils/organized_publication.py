from __future__ import annotations

import json
import logging
import os
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any
from weakref import finalize

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    REPLACED_FILES_FILENAME,
    SUPERSEDED_TABLES_FILENAME,
    file_entries,
    file_sha256,
    forget_replaced_files,
    get_table_files,
    manifest_entry_path,
    recorded_entry_files,
    verify_file_digests,
)
from benchbox.utils.part_publication import publication_lock, publish_json

logger = logging.getLogger(__name__)

STAGING_PREFIX = ".organized-"
_GENERATION_FORMATS = ("delta", "iceberg")
_STAGING_OWNER = ".owner"
_STAGING_MOVES = ".moves.json"
_CONVERSION_RECORDS = {fmt: f".benchbox-{fmt}.json" for fmt in ("delta", "iceberg", "parquet", "ducklake")}


def _publication(output_dir: Path) -> AbstractContextManager[None]:
    return publication_lock(output_dir.resolve(), wait=True)


@contextmanager
def staged_output(output_dir: Path) -> Iterator[Path]:
    from benchbox.utils.host_lock import try_lock, unlock

    output_dir.mkdir(parents=True, exist_ok=True)
    with _publication(output_dir):
        _remove_abandoned_staging(output_dir)
        work = TemporaryDirectory(dir=output_dir, prefix=STAGING_PREFIX)
        owner = (Path(work.name) / _STAGING_OWNER).open("a+b")
        try_lock(owner.fileno())
    try:
        yield Path(work.name)
    finally:
        with _publication(output_dir):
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
        if (staging / _STAGING_MOVES).exists():
            _record_placed_files(output_dir)
        shutil.rmtree(staging)


@contextmanager
def publishing_files(
    output_dir: Path,
    owned: Mapping[str, Iterable[str]],
    expected: Iterable[str] = (),
    *,
    companions: Collection[str] = (),
    before_publish: Callable[[Mapping[str, Path]], None] | None = None,
) -> Iterator[Path]:
    listed = {name for names in owned.values() for name in names}
    refuse_unlisted_files(output_dir, (*expected, *companions), listed)
    with staged_output(output_dir) as staging:
        work = staging / "output"
        work.mkdir()
        yield work
        moves = {path.relative_to(work).as_posix(): path for path in work.rglob("*") if path.is_file()}
        with _publication(output_dir):
            if before_publish is not None:
                refuse_unlisted_files(output_dir, moves, listed)
                before_publish(moves)
            _place_files(staging, output_dir, moves, listed, companions)


def refuse_unlisted_files(output_dir: Path, names: Iterable[str], listed: Collection[str]) -> None:
    for name in names:
        target = output_dir / name
        if target.is_symlink() or (name not in listed and target.exists()):
            raise _unowned_file_error(target, unlisted=True)


def _place_files(
    staging: Path,
    output_dir: Path,
    moves: Mapping[str, Path],
    listed: Collection[str],
    companions: Collection[str] = (),
) -> None:
    refuse_unlisted_files(output_dir, moves, listed)
    added = {name: path.relative_to(staging).as_posix() for name, path in moves.items()}
    publish_json(
        staging / _STAGING_MOVES,
        {name: source for name, source in added.items() if name not in listed and name not in companions},
    )
    try:
        for name in sorted(moves, key=lambda name: (name in companions, name)):
            _place_staged_file(moves[name], output_dir / name)
    finally:
        _record_placed_files(output_dir)


def _record_placed_files(output_dir: Path) -> None:
    if names := _unreplaced_table_paths(output_dir):
        record_replaceable_files(output_dir, names)


def _placed_files(output_dir: Path) -> dict[str, set[str]]:
    placed: dict[str, set[str]] = {}
    for moves in output_dir.glob(f"{STAGING_PREFIX}*/{_STAGING_MOVES}"):
        if moves.is_symlink() or moves.parent.is_symlink():
            continue
        for name, source in _read_json(moves).items():
            if not (moves.parent / source).exists():
                placed.setdefault(re.split(r"[./]", name, maxsplit=1)[0], set()).add(name)
    return placed


def _conversion_files(directory: Path, table_format: str) -> dict[str, str]:
    record = directory / _CONVERSION_RECORDS[table_format]
    if directory.is_symlink() or record.is_symlink():
        raise _unowned_file_error(record)
    if not record.exists():
        return {}
    document = _read_json(record)
    files = document.get("files")
    if document.get("table") != directory.name or not isinstance(files, dict):
        raise _unowned_file_error(record)
    root = directory.resolve()
    previous = document.get("previous", {})
    if not isinstance(previous, dict) or (not files and table_format != "parquet"):
        raise _unowned_file_error(record)
    verified = {}
    for name, digest in files.items():
        path = directory / name
        if not name or Path(name).is_absolute() or ".." in Path(name).parts or path.resolve() != root / name:
            raise _unowned_file_error(path)
        if not path.exists():
            continue
        if not path.is_file():
            raise _unowned_file_error(path)
        current = file_sha256(path)
        if current != digest and current != previous.get(name):
            raise _unowned_file_error(path)
        verified[name] = current
    return verified


@contextmanager
def converting_table(directory: Path, table_format: str) -> Iterator[tuple[Path, set[str]]]:
    with staged_output(directory.parent.resolve()) as staging:
        work = staging / "output"
        work.mkdir()
        with _publication(directory.parent), ExitStack() as locks:
            if table_format == "iceberg" and directory.is_dir():
                if not _lock_generation(locks, directory, exclusive=True):
                    raise DatagenBackendError(f"Cannot replace Iceberg table {directory} while in use. Retry later.")
            record = directory / _CONVERSION_RECORDS[table_format]
            stamps = {path.relative_to(directory).as_posix(): _stamp(path) for path in directory.rglob("*")}
            files = _conversion_files(directory, table_format)
            receipt = file_sha256(record) if record.exists() else None
            for path in directory.rglob("*"):
                name = path.relative_to(directory).as_posix()
                if path.is_symlink():
                    raise _unowned_file_error(path)
                if not path.is_file():
                    continue
                if table_format == "parquet" and name.endswith(".parquet") and name not in files:
                    raise _unowned_file_error(path)
                if table_format == "delta" and name.startswith("_delta_log/"):
                    if name not in files:
                        raise _unowned_file_error(path)
                    (work / name).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, work / name)
            written: set[str] = set()
            yield work, written
            if record.is_symlink() or (file_sha256(record) if record.is_file() else None) != receipt:
                raise _unowned_file_error(record)
            _publish_conversion(directory, table_format, work, files, stamps, written)


def _stamp(path: Path) -> tuple[int, int, int, int, int]:
    info = path.lstat()
    return info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _unchanged(path: Path, stamp: tuple[int, int, int, int, int] | None) -> bool:
    return path.is_file() and not path.is_symlink() and _stamp(path) == stamp


def _publish_conversion(
    directory: Path,
    table_format: str,
    work: Path,
    files: dict[str, str],
    stamps: Mapping[str, tuple[int, int, int, int, int]],
    written: set[str],
) -> None:
    pointer = "metadata.ducklake" if table_format == "ducklake" else "metadata/v1.metadata.json"
    record = directory / _CONVERSION_RECORDS[table_format]
    if table_format == "ducklake" and (directory / "metadata.ducklake.wal").exists():
        raise _unowned_file_error(directory / "metadata.ducklake.wal")
    outputs = {path.relative_to(work).as_posix(): path for path in work.rglob("*") if path.is_file()}
    incoming = {name: file_sha256(path) for name, path in outputs.items()}
    for name in outputs:
        target = directory / name
        if target.is_symlink() or target.resolve() != directory.resolve() / name:
            raise _unowned_file_error(target)
        if target.exists() and (name not in files or not _unchanged(target, stamps.get(name))):
            raise _unowned_file_error(target)
    document = {"table": directory.name, "files": {**files, **incoming}}
    if not directory.exists():
        publish_json(work / record.name, document)
        work.rename(directory)
        written.update(incoming)
        written.add(record.name)
        return
    previous = {name: files[name] for name in incoming.keys() & files.keys() if files[name] != incoming[name]}
    publish_json(record, {**document, "previous": previous} if previous else document)
    for name in sorted(outputs, key=lambda n: n == pointer or n.startswith("_delta_log/")):
        target = directory / name
        if files.get(name) == incoming[name]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if name in files:
            if not _unchanged(target, stamps.get(name)):
                raise _unowned_file_error(target)
            os.replace(outputs[name], target)
        else:
            _install_member(outputs[name], target)
    if table_format == "delta":
        if previous:
            publish_json(record, document)
        written.update(files)
    else:
        _remove_stale_conversion_files(directory, files.keys() - incoming.keys(), stamps, table_format == "iceberg")
        publish_json(record, {"table": directory.name, "files": incoming})
    written.update(incoming)
    written.add(record.name)


def _install_member(source: Path, target: Path) -> None:
    os.link(source, target)


def _remove_stale_conversion_files(
    directory: Path,
    stale: Iterable[str],
    stamps: Mapping[str, tuple[int, int, int, int, int]],
    remove_empty_folders: bool,
) -> None:
    stale_parents = set()
    for name in stale:
        target = directory / name
        if not target.exists() and not target.is_symlink():
            continue
        if not _unchanged(target, stamps.get(name)):
            raise _unowned_file_error(target)
        target.unlink()
        if remove_empty_folders:
            stale_parents.update(directory / parent for parent in PurePosixPath(name).parents if parent.parts)
    for folder in sorted(stale_parents, reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()


def matches_digest(path: Path, size_bytes: int, sha256: str | None) -> bool:
    return (
        sha256 is not None
        and not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == size_bytes
        and file_sha256(path) == sha256
    )


def verify_dataset_digests(manifest: dict[str, Any], output_dir: Path) -> None:
    entries: list[dict[str, Any]] = []
    converted = False
    for entry in file_entries(manifest, None):
        members = set((entry.get("metadata") or {}).get("directory_files") or ())
        table_format = next((fmt for fmt, record in _CONVERSION_RECORDS.items() if record in members), None)
        if table_format is None:
            entries.append(entry)
            continue
        converted = True
        directory = manifest_entry_path(output_dir, entry)
        try:
            verified = _conversion_files(directory, table_format)
        except DatagenBackendError:
            verified = {}
        if not verified or members - {_CONVERSION_RECORDS[table_format]} - verified.keys():
            raise ValueError(f"Files changed since generation: ['{entry['path']}']")
    if entries or not converted:
        verify_file_digests({"tables": {"dataset": entries}}, output_dir)


def _table_paths(table: str, names: Iterable[Any]) -> set[str]:
    owned = set()
    for name in names:
        relative = PurePosixPath(str(name))
        single_file = len(relative.parts) == 1 and relative.name.startswith((f"{table}.", f"{table}_"))
        if ".." not in relative.parts and (relative.parts[:1] == (table,) or single_file):
            owned.add(relative.as_posix())
    return owned


def _unreplaced_table_paths(output_dir: Path) -> dict[str, set[str]]:
    path = output_dir / REPLACED_FILES_FILENAME
    recorded: dict[str, set[str]] = {}
    if path.is_file() and not path.is_symlink():
        try:
            recorded = {table: _table_paths(table, names) for table, names in json.loads(path.read_bytes()).items()}
        except (ValueError, AttributeError, TypeError) as exc:
            raise DatagenBackendError(f"Unreadable record of replaced files {path}: {exc}") from exc
    for table, names in _placed_files(output_dir).items():
        recorded.setdefault(table, set()).update(_table_paths(table, names))
    for table, names in recorded.items():
        if f"{table}/**" in names:
            names.remove(f"{table}/**")
            names.add(table)
    return recorded


def _include_conversions(output_dir: Path, table: str, names: set[str]) -> None:
    directory = output_dir / table
    if directory.is_symlink():
        raise _unowned_file_error(directory)
    for fmt, record in _CONVERSION_RECORDS.items():
        if not (directory / record).exists():
            continue
        verified = _conversion_files(directory, fmt)
        names.update(f"{table}/{name}" for name in verified)
        names.add(f"{table}/{record}")


def owned_table_paths(output_dir: Path, manifest: Mapping[str, Any] | None) -> dict[str, set[str]]:
    owned = _unreplaced_table_paths(output_dir)
    for table, data in ((manifest or {}).get("tables") or {}).items():
        formats = data.get("formats", {}) if isinstance(data, dict) else {"tbl": data}
        files = owned.setdefault(table, set())
        for fmt, entries in formats.items():
            for entry in entries:
                if fmt in _CONVERSION_RECORDS and entry.get("path") == table:
                    files.add(table)
                else:
                    files.update(_table_paths(table, recorded_entry_files(entry)))
    for table, names in owned.items():
        if PurePosixPath(table).parts == (table,) and table != "..":
            _include_conversions(output_dir, table, names)
    return owned


def record_replaceable_files(output_dir: Path, names: Mapping[str, Iterable[str]]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    pending = {}
    for table, paths in names.items():
        remaining = set(paths)
        for fmt, record in _CONVERSION_RECORDS.items():
            if f"{table}/{record}" in remaining:
                remaining.difference_update(f"{table}/{name}" for name in _conversion_files(output_dir / table, fmt))
                remaining.remove(f"{table}/{record}")
                remaining.add(table)
        pending[table] = sorted(remaining)
    publish_json(output_dir / REPLACED_FILES_FILENAME, pending)


def retire_manifest(output_dir: Path, owned: Mapping[str, set[str]]) -> None:
    record_replaceable_files(output_dir, owned)
    (output_dir / MANIFEST_FILENAME).unlink(missing_ok=True)


def retire_tables(
    output_dir: Path,
    owned: Mapping[str, set[str]],
    tables: Collection[str],
    *,
    before_unlink: Callable[[Path], None] | None = None,
) -> dict[str, set[str]]:
    retire_manifest(output_dir, owned)
    for table in tables:
        remove_replaced_files(output_dir, table, owned.get(table, ()), [], before_unlink=before_unlink)
    kept = {table: names for table, names in owned.items() if table not in tables}
    record_replaceable_files(output_dir, kept)
    return kept


def _published_name(table: str, staged: Path, index: int, count: int) -> str:
    if len(staged.parts) > 1:
        return staged.as_posix()
    return f"{table}.parquet" if count == 1 else f"{table}/part-{index:05d}.parquet"


def _unowned_file_error(path: Path, *, unlisted: bool = False) -> DatagenBackendError:
    reason = (
        "this dataset's manifest does not list it"
        if unlisted
        else "BenchBox cannot verify that it wrote the current contents"
    )
    return DatagenBackendError(
        f"Refusing to replace {path}: {reason}. Move it away or generate into a fresh directory."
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
            raise _unowned_file_error(path, unlisted=True)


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
            raise _unowned_file_error(path, unlisted=name not in owned)


def _remove_stale(
    output_dir: Path,
    table: str,
    stale: set[str],
    *,
    before_unlink: Callable[[Path], None] | None = None,
    publishing: bool = False,
) -> None:
    directory = output_dir / table
    receipt = directory / _CONVERSION_RECORDS["iceberg"]
    marker = f"{table}/{receipt.name}"
    with ExitStack() as locks:
        if marker in stale and receipt.exists() and not _lock_generation(locks, directory, exclusive=True):
            members = _conversion_files(directory, "iceberg")
            with nullcontext() if publishing else _publication(output_dir):
                records = _read_generations(output_dir)
                if records is None:
                    raise _unowned_file_error(output_dir / SUPERSEDED_TABLES_FILENAME)
                records[marker] = {"iceberg": _stamp(receipt)}
                publish_json(output_dir / SUPERSEDED_TABLES_FILENAME, records)
            stale.difference_update(f"{table}/{name}" for name in members)
            stale.remove(marker)
        _unlink_stale(output_dir, table, stale, before_unlink)


def _unlink_stale(output_dir: Path, table: str, stale: set[str], before_unlink: Callable[[Path], None] | None) -> None:
    directory = output_dir / table
    records = {f"{table}/{record}": fmt for fmt, record in _CONVERSION_RECORDS.items()}
    for name in stale & records.keys():
        _conversion_files(directory, records[name])
    for name in sorted(stale, key=records.__contains__):
        if name == table:
            continue
        path = output_dir / name
        if path.is_symlink():
            raise _unowned_file_error(path)
        if path.is_file():
            if before_unlink is not None:
                before_unlink(path)
            path.unlink()
    if not directory.is_dir():
        return
    for folder in sorted((path for path in directory.rglob("*") if path.is_dir()), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()
    if stale and not any(directory.iterdir()):
        directory.rmdir()


def remove_replaced_files(
    output_dir: Path,
    table: str,
    owned: Iterable[str],
    current: Iterable[Path],
    *,
    before_unlink: Callable[[Path], None] | None = None,
) -> None:
    kept = {path.resolve() for path in current}
    _remove_stale(
        output_dir,
        table,
        {name for name in owned if (output_dir / name).resolve() not in kept},
        before_unlink=before_unlink,
    )


def remove_replaced_tables(
    output_dir: Path,
    owned: Mapping[str, set[str]],
    manifest: dict[str, Any],
    *,
    before_unlink: Callable[[Path], None] | None = None,
) -> None:
    for table in manifest["tables"]:
        entries = file_entries(manifest, [table])
        current = [output_dir / name for entry in entries for name in recorded_entry_files(entry)]
        remove_replaced_files(output_dir, table, owned.get(table, ()), current, before_unlink=before_unlink)
    forget_replaced_files(output_dir, manifest)


def _place_staged_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)


def publish_staged_tables(
    staging: Path,
    output_dir: Path,
    tables: Mapping[str, tuple[Any, ...]],
    owned: Mapping[str, set[str]],
    *,
    before_unlink: Callable[[Path], None] | None = None,
) -> dict[str, tuple[Path, ...]]:
    plan = {
        table: {
            _published_name(table, part.path.relative_to(staging), index, len(parts)): part
            for index, part in enumerate(parts)
        }
        for table, parts in tables.items()
    }
    with _publication(output_dir):
        for table, targets in plan.items():
            if any("/" in name for name in targets):
                _check_table_directory(output_dir, table, targets, owned.get(table, set()))
        moves = {}
        for targets in plan.values():
            for name, part in targets.items():
                if matches_digest(output_dir / name, part.size_bytes, part.sha256):
                    part.path.unlink()
                else:
                    moves[name] = part.path
        listed = {name for names in owned.values() for name in names}
        refuse_unlisted_files(output_dir, moves, listed)
        retire_manifest(output_dir, owned)
        _place_files(staging, output_dir, moves, listed)
        for table, targets in plan.items():
            _remove_stale(
                output_dir,
                table,
                owned.get(table, set()) - targets.keys(),
                before_unlink=before_unlink,
                publishing=True,
            )
    return {table: tuple(output_dir / name for name in targets) for table, targets in plan.items()}


def _lock_generation(locks: ExitStack, folder: Path, *, exclusive: bool) -> bool:
    if os.name == "nt":
        from _winapi import CloseHandle, CreateFile

        list_directory = 1
        add_file = 2
        share_read_delete = 5
        open_existing = 3
        backup_semantics = 0x02000000
        try:
            handle = CreateFile(
                str(folder),
                add_file if exclusive else list_directory,
                share_read_delete,
                0,
                open_existing,
                backup_semantics,
                0,
            )
        except PermissionError:
            return False
        locks.callback(CloseHandle, handle)
        return True

    import fcntl

    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    locks.callback(os.close, fd)
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return folder.exists() and os.path.samestat(os.fstat(fd), folder.stat())


class GenerationLeases:
    def __init__(self) -> None:
        self._locks = ExitStack()
        self._converted = self._locks.enter_context(ExitStack())
        finalize(self, self._locks.close)

    def release_converted(self) -> None:
        self._converted.close()

    def hold(self, output_dir: Path, folder: Path) -> None:
        relative = folder.relative_to(output_dir)
        if ".." in relative.parts or folder.resolve() != output_dir.resolve() / relative:
            raise DatagenBackendError(f"Refusing a linked table folder: {folder}")
        locks = self._locks if _is_generation_name(relative.as_posix()) else self._converted
        try:
            if _lock_generation(locks, folder, exclusive=False):
                return
        except FileNotFoundError:
            pass
        raise DatagenBackendError(f"Table folder changed before it could be locked: {folder}. Retry the run.")


def hold_generations(owner: Any, output_dir: Path, manifest: dict[str, Any], table_format: str | None = None) -> None:
    root = output_dir.resolve()
    folders = set()
    for table in manifest.get("tables", {}):
        for entry in get_table_files(manifest, table, table_format) or get_table_files(manifest, table):
            if not entry.get("is_directory"):
                continue
            relative = _listed_path(root, entry["path"])
            members = (entry.get("metadata") or {}).get("directory_files", ())
            if _is_generation_name(relative.as_posix()) or _CONVERSION_RECORDS["iceberg"] in members:
                folders.add(root / relative)
    _hold_folders(owner, root, folders)


def _listed_path(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name:
        raise ValueError("the manifest does not list valid table paths")
    return (root / name.replace("\\", "/")).resolve().relative_to(root)


def _local_paths(value: Any) -> Iterator[Path]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _local_paths(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _local_paths(item)
    elif isinstance(value, (str, Path)) and "://" not in str(value):
        yield Path(value).resolve()


def hold_external_generations(owner: Any, tables: Mapping[str, Any]) -> None:
    folders: dict[Path, Path] = {}
    for path in _local_paths(tables):
        for folder in (path, *path.parents):
            if len(folder.parts) >= 5 and _is_generation_name(Path(*folder.parts[-4:]).as_posix()):
                folders[folder] = folder.parents[3]
                break
        else:
            for directory in (path, *path.parents):
                if (directory / _CONVERSION_RECORDS["iceberg"]).is_file():
                    folders[directory] = directory.parent
                    break
    if folders:
        leases = GenerationLeases()
        for folder, root in folders.items():
            leases.hold(root, folder)
        owner._generation_leases = leases


def _hold_folders(owner: Any, root: Path, folders: set[Path]) -> None:
    if folders:
        leases = GenerationLeases()
        for folder in folders:
            leases.hold(root, folder)
        owner._generation_leases = leases


def _folder_name(output_dir: Path, folder: Path) -> str:
    return folder.resolve().relative_to(output_dir.resolve()).as_posix()


def _read_generations(output_dir: Path) -> dict[str, Any] | None:
    path = output_dir / SUPERSEDED_TABLES_FILENAME
    if not (path.exists() or path.is_symlink()):
        return {}
    try:
        if path.is_symlink():
            raise ValueError("it is a symlink")
        document = json.loads(path.read_bytes())
        if not isinstance(document, dict):
            raise ValueError("it is not a record of table folders")
    except (OSError, ValueError) as exc:
        logger.warning("Keeping replaced tables: cannot use %s: %s. Check it before moving it aside.", path, str(exc))
        return None
    return document


def _is_generation_name(name: str) -> bool:
    path = PurePosixPath(name)
    parts = path.parts
    return (
        len(parts) == 4
        and parts[0] == "organized"
        and parts[1] in _GENERATION_FORMATS
        and ".." not in parts
        and path.as_posix() == name
    )


def record_generation(output_dir: Path, folder: Path, files: Iterable[str] = ()) -> None:
    name = _folder_name(output_dir, folder)
    if not _is_generation_name(name):
        raise ValueError(f"Not an organized table folder: {folder}")
    members = {}
    root = folder.resolve()
    for relative in files:
        path = folder / relative
        parts = PurePosixPath(relative)
        if (
            not parts.parts
            or parts.is_absolute()
            or ".." in parts.parts
            or path.resolve() != root / relative
            or path.is_symlink()
            or not path.is_file()
        ):
            raise DatagenBackendError(f"Cannot record ownership of generated file: {path}")
        members[relative] = _stamp(path)
    entry = {"files": members} if members else None
    with _publication(output_dir):
        record = _read_generations(output_dir)
        if record is not None:
            publish_json(output_dir / SUPERSEDED_TABLES_FILENAME, {**record, name: entry})


def deferred_iceberg_table(directory: Path) -> bool:
    receipt = directory / _CONVERSION_RECORDS["iceberg"]
    if directory.is_symlink() or not receipt.is_file() or receipt.is_symlink():
        return False
    record = _read_generations(directory.parent)
    entry = (record or {}).get(f"{directory.name}/{receipt.name}")
    if not isinstance(entry, dict) or list(_stamp(receipt)) != entry.get("iceberg"):
        return False
    files = _read_json(receipt).get("files")
    if not isinstance(files, dict):
        return False
    return all(
        not path.is_symlink() and (path.is_dir() or path == receipt or path.relative_to(directory).as_posix() in files)
        for path in directory.rglob("*")
    )


def _retire_conversions(output_dir: Path, record: dict[str, Any], listed: set[Path], manifest: dict[str, Any]) -> None:
    for name, entry in tuple(record.items()):
        marker = Path(name)
        if (
            len(marker.parts) != 2
            or marker.parts[0] == ".."
            or marker.name != _CONVERSION_RECORDS["iceberg"]
            or marker.is_absolute()
            or not isinstance(entry, dict)
            or "iceberg" not in entry
        ):
            continue
        directory = output_dir / marker.parent
        receipt = output_dir / marker
        active = get_table_files(manifest, marker.parent.name, "iceberg")
        current = any(_listed_path(output_dir.resolve(), item["path"]) == marker.parent for item in active)
        if not receipt.exists() or list(_stamp(receipt)) != entry["iceberg"] or current:
            del record[name]
            continue
        with ExitStack() as locks:
            if directory.is_symlink() or not _lock_generation(locks, directory, exclusive=True):
                continue
            members = _conversion_files(directory, "iceberg")
            stale = {f"{marker.parent}/{member}" for member in members}
            if listed.isdisjoint(map(Path, stale)):
                _unlink_stale(output_dir, marker.parent.name, stale | {name}, None)
                del record[name]


def remove_superseded_tables(output_dir: Path) -> None:
    candidates = [
        folder for table_format in _GENERATION_FORMATS for folder in output_dir.glob(f"organized/{table_format}/*/*")
    ]
    if not candidates and not (output_dir / SUPERSEDED_TABLES_FILENAME).exists():
        return
    try:
        with _publication(output_dir):
            manifest = _read_json(output_dir / MANIFEST_FILENAME)
            if not manifest.get("tables"):
                logger.warning(
                    "Keeping organized tables in %s: restore a readable manifest before cleanup.", output_dir
                )
                return
            root = output_dir.resolve()
            listed = {_listed_path(root, entry["path"]) for entry in file_entries(manifest, None)}
            if not listed:
                raise ValueError("the manifest does not list valid table paths")
            protected = {Path(*path.parts[:4]) for path in listed}
            record = _read_generations(output_dir)
            for folder in candidates:
                relative = folder.relative_to(output_dir)
                if relative in protected or any(parent in listed for parent in relative.parents):
                    continue
                name = relative.as_posix()
                with ExitStack() as locks:
                    if (
                        not folder.is_dir()
                        or folder.is_symlink()
                        or not _lock_generation(locks, folder, exclusive=True)
                    ):
                        continue
                    removed = _remove_proven(output_dir, folder, (record or {}).get(name))
                if removed:
                    if not any(folder.parent.iterdir()):
                        folder.parent.rmdir()
                else:
                    logger.warning(
                        "Keeping %s: BenchBox cannot prove it wrote every file in it. "
                        "Delete it yourself once no run is using it.",
                        folder,
                    )
            if record:
                kept = {
                    name: entry
                    for name, entry in record.items()
                    if not _is_generation_name(name)
                    or not isinstance(entry, dict)
                    or not entry.get("files")
                    or (output_dir / name).exists()
                    or (output_dir / name).is_symlink()
                }
                _retire_conversions(output_dir, kept, listed, manifest)
                if kept != record:
                    publish_json(output_dir / SUPERSEDED_TABLES_FILENAME, kept)
    except (DatagenBackendError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Keeping replaced tables of %s: %s", output_dir, str(exc))


def _valid_member(name: str, stamp: Any) -> bool:
    path = Path(name)
    return (
        bool(path.parts)
        and not path.anchor
        and ".." not in path.parts
        and "\\" not in name
        and path.as_posix() == name
        and isinstance(stamp, list)
        and len(stamp) == 5
        and all(type(field) is int for field in stamp)
    )


def _remove_proven(output_dir: Path, folder: Path, entry: Any) -> bool:
    files = entry.get("files") if isinstance(entry, dict) else None
    if (
        folder.is_symlink()
        or folder.resolve() != output_dir.resolve() / folder.relative_to(output_dir)
        or not folder.is_dir()
        or not isinstance(files, dict)
        or not files
        or not all(_valid_member(name, stamp) for name, stamp in files.items())
    ):
        return False
    identity = folder.lstat()
    members = {Path(name) for name in files}
    parents = {parent for path in members for parent in path.parents if parent.parts}
    expected = members | parents
    if not _inventory_matches(folder, files, expected):
        return False
    quarantine = Path(mkdtemp(prefix=".benchbox-retiring-", dir=output_dir))
    moved = quarantine / folder.name
    try:
        _isolate_generation(folder, moved)
        if not os.path.samestat(identity, moved.lstat()) or not _inventory_matches(moved, files, expected):
            return False
        if not _remove_inventory(moved, files):
            return False
        for path in sorted(parents, reverse=True):
            (moved / path).rmdir()
        moved.rmdir()
        return True
    finally:
        if moved.exists() or moved.is_symlink():
            if not _restore_directory(moved, folder):
                logger.warning("Keeping retired table in %s: cannot safely restore %s", moved, folder)
        if not any(quarantine.iterdir()):
            quarantine.rmdir()


def _restore_directory(source: Path, target: Path) -> bool:
    if os.name == "nt":
        try:
            source.rename(target)
        except FileExistsError:
            return False
        return True

    import ctypes
    import sys

    library = ctypes.CDLL(None)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin":
        rename = getattr(library, "renamex_np", None)
        return rename is not None and rename(src, dst, 0x4) == 0
    if sys.platform.startswith("linux"):
        rename = getattr(library, "renameat2", None)
        return rename is not None and rename(-100, src, -100, dst, 1) == 0
    return False


def _isolate_generation(folder: Path, destination: Path) -> None:
    folder.rename(destination)


def _remove_inventory(folder: Path, files: dict[str, Any]) -> bool:
    discard = folder.with_name(f"{folder.name}.retired")
    root = folder.resolve()
    for name, stamp in files.items():
        member = folder / name
        if member.resolve() != root / name:
            return False
        with ExitStack() as handles:
            fd = None
            if os.name != "nt":
                fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                handles.callback(os.close, fd)
                for part in Path(name).parts[:-1]:
                    fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    handles.callback(os.close, fd)
            source = member if fd is None else member.name
            os.rename(source, discard, src_dir_fd=fd)
            if not discard.is_file() or discard.is_symlink() or list(_stamp(discard)[:4]) != stamp[:4]:
                try:
                    os.link(discard, source, dst_dir_fd=fd, follow_symlinks=False)
                except OSError:
                    logger.warning("Keeping unexpected member in %s: cannot safely restore %s", discard, member)
                else:
                    discard.unlink()
                return False
            discard.unlink()
    return True


def _inventory_matches(folder: Path, files: dict[str, Any], expected: set[Path]) -> bool:
    if folder.is_symlink() or not folder.is_dir():
        return False
    observed = 0
    for member in folder.rglob("*"):
        relative = member.relative_to(folder)
        if member.is_symlink() or relative not in expected:
            return False
        stamp = files.get(relative.as_posix())
        if stamp is None:
            if not member.is_dir():
                return False
        elif not member.is_file() or stamp != list(_stamp(member)):
            return False
        observed += 1
    return observed == len(expected)


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        document = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


__all__ = [
    "GenerationLeases",
    "converting_table",
    "deferred_iceberg_table",
    "hold_external_generations",
    "hold_generations",
    "matches_digest",
    "owned_table_paths",
    "publish_staged_tables",
    "publishing_files",
    "record_replaceable_files",
    "record_generation",
    "refuse_unlisted_files",
    "refuse_unowned_files",
    "remove_replaced_files",
    "remove_replaced_tables",
    "remove_superseded_tables",
    "retire_manifest",
    "retire_tables",
    "staged_output",
    "verify_dataset_digests",
]
