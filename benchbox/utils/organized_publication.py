from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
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
    recorded_size,
    verify_file_digests,
)
from benchbox.utils.part_publication import publication_lock, publish_json

logger = logging.getLogger(__name__)

STAGING_PREFIX = ".organized-"
_GENERATION_FORMATS = ("delta", "iceberg")
_STAGING_OWNER = ".owner"
_CHANGE_TIME_SHOWS_EDITS = os.name != "nt"
_STAGING_MOVES = ".moves.json"
_CONVERSION_RECORDS = {fmt: f".benchbox-{fmt}.json" for fmt in ("delta", "iceberg", "parquet", "ducklake")}
_OPEN_TABLE_RECEIPTS = {_CONVERSION_RECORDS[fmt]: fmt for fmt in _GENERATION_FORMATS}
_Stamp = tuple[int, int | str, int, int, int, str]


def _publication(output_dir: Path) -> AbstractContextManager[None]:
    return publication_lock(output_dir.resolve(), wait=True)


@contextmanager
def staged_output(output_dir: Path) -> Iterator[Path]:
    from benchbox.utils.host_lock import try_lock, unlock

    output_dir.mkdir(parents=True, exist_ok=True)
    with _publication(output_dir):
        root = output_dir.resolve()
        if _interrupted(root):
            _require_unlisted_quarantines(root)
            _restore_moves(root, staged=True)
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


def recover_staged_moves(output_dir: Path, restored: Callable[[str, list[Any]], None]) -> None:
    with _publication(output_dir):
        root = output_dir.resolve()
        if _interrupted(root):
            _require_unlisted_quarantines(root)
            _restore_moves(root, staged=True, restored=restored)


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
            parents = _publication_parents(output_dir, moves)
            prior = _existing_targets(output_dir, moves, listed)
            if before_publish is not None:
                refuse_unlisted_files(output_dir, moves, listed)
                before_publish(moves)
            _place_files(staging, output_dir, moves, listed, parents, prior, companions)


def refuse_unlisted_files(output_dir: Path, names: Iterable[str], listed: Collection[str]) -> None:
    for name in names:
        target = output_dir / name
        if target.is_symlink() or (name not in listed and target.exists()):
            raise _unowned_file_error(target, unlisted=True)


def _existing_targets(
    root: Path, names: Iterable[str], listed: Collection[str]
) -> dict[str, tuple[int, int | str, int, int, int]]:
    return {name: _identity(root / name) for name in names if name in listed and (root / name).is_file()}


def _publication_parents(
    output_dir: Path, names: Iterable[str], *, root_key: tuple[int, int] | Path | None = None
) -> dict[Path, tuple[int, int] | Path]:
    parents = {Path(): root_key or _path_key(output_dir.resolve())}
    for name in names:
        relative = Path(name)
        if relative.anchor or ".." in relative.parts:
            raise _unowned_file_error(output_dir / name)
        for parent in reversed(relative.parents):
            if not parent.parts or parent in parents:
                continue
            directory = output_dir / parent
            key = _path_key(directory)
            _require_directory(directory, key)
            parents[parent] = key
    return parents


@contextmanager
def _pin_parents(root: Path, relative: Path, parents: dict[Path, tuple[int, int] | Path]) -> Iterator[int | None]:
    with ExitStack() as handles:
        fd = None
        for parent in reversed(relative.parents):
            directory = root / parent
            _require_directory(directory, parents[parent])
            if isinstance(parents[parent], Path):
                try:
                    os.mkdir(directory if fd is None else parent.name, dir_fd=fd)
                except FileExistsError as exc:
                    raise _unowned_file_error(directory) from exc
            if os.name == "nt":
                from _winapi import CloseHandle, CreateFile

                share_read_write = 3
                open_existing = 3
                open_directory = 0x02000000 | 0x00200000
                handle = CreateFile(str(directory), 1, share_read_write, 0, open_existing, open_directory, 0)
                handles.callback(CloseHandle, handle)
            else:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open(directory if fd is None else parent.name, flags, dir_fd=fd)
                handles.callback(os.close, fd)
                if not os.path.samestat(os.fstat(fd), directory.lstat()):
                    raise _unowned_file_error(directory)
            _require_directory(directory, parents[parent])
            parents[parent] = _path_key(directory)
        yield fd
        for parent in relative.parents:
            _require_directory(root / parent, parents[parent])


def _place_files(
    staging: Path,
    output_dir: Path,
    moves: Mapping[str, Path],
    listed: Collection[str],
    parents: dict[Path, tuple[int, int] | Path],
    prior: Mapping[str, tuple[int, int | str, int, int, int]],
    companions: Collection[str] = (),
) -> None:
    refuse_unlisted_files(output_dir, moves, listed)
    root = output_dir.resolve()
    added = {name: path.relative_to(staging).as_posix() for name, path in moves.items()}
    publish_json(
        staging / _STAGING_MOVES,
        {name: source for name, source in added.items() if name not in listed and name not in companions},
    )
    try:
        for name in sorted(moves, key=lambda name: (name in companions, name)):
            relative = Path(name)
            with _pin_parents(root, relative, parents) as fd:
                _place_staged_file(moves[name], root / relative, root=root, parent_fd=fd, previous=prior.get(name))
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
            for relative in (name, source):
                if (
                    not isinstance(relative, str)
                    or not Path(relative).parts
                    or Path(relative).anchor
                    or ".." in Path(relative).parts
                    or "\0" in relative
                ):
                    raise DatagenBackendError(f"Invalid file path in publication record {moves}")
            if not (moves.parent / source).exists():
                placed.setdefault(re.split(r"[./]", name, maxsplit=1)[0], set()).add(name)
    return placed


def _conversion_files(
    directory: Path,
    table_format: str,
    *,
    stamps: dict[str, _Stamp] | None = None,
    missing: set[Path] | None = None,
) -> dict[str, str]:
    record = directory / _CONVERSION_RECORDS[table_format]
    _require_directory(directory, _path_key(directory))
    if record.is_symlink():
        raise _unowned_file_error(record)
    if not record.exists():
        return {}
    if stamps is None:
        document = _read_json(record)
    else:
        identity = _identity(record)
        content = record.read_bytes()
        stamps[record.name] = (*identity, hashlib.sha256(content).hexdigest())
        document = _parse_json(content)
    files = document.get("files")
    if document.get("table") != directory.name or not isinstance(files, dict):
        raise _unowned_file_error(record)
    root = directory.resolve()
    previous = document.get("previous", {})
    if not isinstance(previous, dict) or (not files and table_format != "parquet"):
        raise _unowned_file_error(record)
    if table_format in _GENERATION_FORMATS:
        control = directory / ("_delta_log" if table_format == "delta" else "metadata")
        if control.is_symlink():
            raise _unowned_file_error(control)
        for member in control.rglob("*"):
            if member.is_symlink() or (member.is_file() and member.relative_to(directory).as_posix() not in files):
                raise _unowned_file_error(member)
    verified = {}
    for name, digest in files.items():
        path = directory / name
        if not name or Path(name).anchor or ".." in Path(name).parts or path.resolve() != root / name or path == record:
            raise _unowned_file_error(path)
        if not path.exists():
            if missing is not None:
                missing.update(parent for parent in Path(name).parents if parent.parts)
            continue
        if not path.is_file():
            raise _unowned_file_error(path)
        if stamps is not None:
            stamps[name] = _stamp(path)
            current = stamps[name][-1]
        else:
            current = file_sha256(path)
        if current != digest and current != previous.get(name):
            raise _unowned_file_error(path)
        verified[name] = current
    return verified


def _interrupted(directory: Path) -> bool:
    return any(directory.glob(".benchbox-retiring-*/replacement.json"))


def _recover_replacements(directory: Path, locks: ExitStack, *, replacing: bool = False) -> None:
    interrupted = _interrupted(directory)
    if (replacing or interrupted) and not _lock_generation(locks, directory, exclusive=True):
        raise DatagenBackendError(f"Cannot replace table {directory} while in use. Retry later.")
    if interrupted:
        _require_unlisted_quarantines(directory.parent)
        _restore_moves(directory)
        if _interrupted(directory):
            record = _read_generations(directory.parent) or {}
            for name, fmt in _OPEN_TABLE_RECEIPTS.items():
                entry = record.get(f"{directory.name}/{name}")
                if isinstance(entry, dict) and _valid_member(name, entry.get(fmt)) and "committed" not in entry:
                    _recover_retirement(directory / name, entry[fmt])
            if _interrupted(directory):
                raise _unowned_file_error(directory)


def _restore_moves(
    directory: Path,
    *,
    retirement: list[Any] | None = None,
    authorized: Mapping[str, str] | None = None,
    recovered: list[Path] | None = None,
    staged: bool = False,
    restored: Callable[[str, list[Any]], None] | None = None,
) -> None:
    directory_key = _path_key(directory)
    _require_directory(directory, directory_key)
    for retired in directory.glob(".benchbox-retiring-*"):
        if not retired.is_dir():
            continue
        quarantine_key = _path_key(retired)
        _require_directory(retired, quarantine_key)
        journal = retired / "replacement.json"
        if journal.is_symlink():
            raise _unowned_file_error(journal)
        move = _read_json(journal)
        name = move.get("name")
        if not isinstance(name, str) or not _valid_member(name, move.get("original")):
            if staged and journal.exists():
                logger.warning(
                    "Cannot read recovery journal %s; leaving the parked file at %s", journal, retired / "member"
                )
            continue
        if move.get("staged", False) != staged or move.get("retirement") != retirement:
            continue
        if retirement is not None:
            if (
                move.get("replacement") is not None
                or authorized is None
                or authorized.get(name) != move["original"][-1]
            ):
                continue
            if name in _OPEN_TABLE_RECEIPTS and move["original"] != retirement:
                continue
        target = directory / name
        saved = retired / "member"
        if target.resolve() != directory.resolve() / name or target.is_symlink() or saved.is_symlink():
            raise _unowned_file_error(retired)
        if saved.exists():
            if not saved.is_file() or not _matches_moved(saved, move["original"]):
                raise _unowned_file_error(saved)
            _require_directory(directory, directory_key)
            _require_directory(retired, quarantine_key)
            if not target.exists():
                parents = _publication_parents(directory, [name], root_key=directory_key)
                with (
                    _pin_parents(directory, Path(name), parents) as fd,
                    _pin_parents(retired, Path("member"), {Path(): quarantine_key}) as saved_fd,
                ):
                    _install_member(
                        saved if saved_fd is None else Path("member"),
                        target if fd is None else Path(target.name),
                        directory_fd=fd,
                        source_fd=saved_fd,
                    )
                if not _matches_moved(target, move["original"]):
                    raise _unowned_file_error(target)
            elif not saved.samefile(target) and file_sha256(target) != move.get("replacement"):
                raise _unowned_file_error(target)
            _require_directory(directory, directory_key)
            _discard_saved(saved, quarantine_key, move["original"])
        elif "restored" not in move and not _completed_move(target, move):
            raise _unowned_file_error(target)
        _report_restored(restored, target, move)
        if recovered is not None:
            recovered.append(journal)
        else:
            _finish_move(journal)


def _report_restored(restored: Callable[[str, list[Any]], None] | None, target: Path, move: dict[str, Any]) -> None:
    if restored is None or not target.is_file():
        return
    if move["restored"] == list(_identity(target)) if "restored" in move else _matches_moved(target, move["original"]):
        restored(move["name"], move["original"])


def _completed_move(target: Path, move: dict[str, Any]) -> bool:
    if target.is_file():
        return _matches_moved(target, move["original"]) or file_sha256(target) == move.get("replacement")
    return move.get("deleted") is True and move.get("replacement") is None and not target.exists()


def _verify_moved_identity(path: Path, fd: int | None, original: tuple[Any, ...] | list[Any]) -> os.stat_result:
    info = os.stat(path, dir_fd=fd, follow_symlinks=False)
    expected = original[0], int(original[1]), original[2], original[3]
    if (info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns) != expected:
        raise _unowned_file_error(path)
    return info


def _discard_saved(
    saved: Path,
    quarantine_key: tuple[int, int] | Path,
    original: list[Any],
    verified: tuple[int, int | str, int, int, int] | None = None,
) -> None:
    with _pin_parents(saved.parent, Path(saved.name), {Path(): quarantine_key}) as fd:
        unchanged = _CHANGE_TIME_SHOWS_EDITS and _identity(saved) == verified
        if saved.is_symlink() or not (unchanged or _matches_moved(saved, original)):
            raise _unowned_file_error(saved)
        leaf = saved if fd is None else Path(saved.name)
        _verify_moved_identity(leaf, fd, original)
        os.unlink(leaf, dir_fd=fd)


def _finish_move(journal: Path) -> None:
    _require_directory(journal.parent, _path_key(journal.parent))
    if journal.is_symlink():
        raise _unowned_file_error(journal)
    journal.unlink()
    if not any(journal.parent.iterdir()):
        journal.parent.rmdir()


def _matches_moved(path: Path, original: Sequence[Any]) -> bool:
    return _identity(path)[:4] == tuple(original[:4]) and file_sha256(path) == original[-1]


@contextmanager
def converting_table(directory: Path, table_format: str) -> Iterator[tuple[Path, set[str]]]:
    with staged_output(directory.parent.resolve()) as staging:
        work = staging / "output"
        work.mkdir()
        with _publication(directory.parent), ExitStack() as locks:
            record = directory / _CONVERSION_RECORDS[table_format]
            directory_key = _path_key(directory)
            _require_directory(directory, directory_key)
            _recover_replacements(directory, locks, replacing=table_format in _GENERATION_FORMATS and record.exists())
            stamps: dict[str, _Stamp] = {}
            files = _conversion_files(directory, table_format, stamps=stamps)
            receipt = stamps.get(record.name)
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
            _require_directory(directory, directory_key)
            if record.is_symlink() or (_stamp(record) if record.is_file() else None) != receipt:
                raise _unowned_file_error(record)
            _publish_conversion(directory, table_format, work, files, stamps, written, receipt, locks)


def _identity(path: Path) -> tuple[int, int | str, int, int, int]:
    info = path.lstat()
    inode = info.st_ino
    return info.st_mode, inode if inode < 1 << 64 else str(inode), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stamp(path: Path) -> _Stamp:
    return (*_identity(path), file_sha256(path))


def _unchanged(path: Path, stamp: _Stamp | None) -> bool:
    return stamp is not None and path.is_file() and not path.is_symlink() and _identity(path) == stamp[:5]


def _publish_conversion(
    directory: Path,
    table_format: str,
    work: Path,
    files: dict[str, str],
    stamps: Mapping[str, _Stamp],
    written: set[str],
    receipt: _Stamp | None,
    locks: ExitStack,
) -> None:
    directory_key = _path_key(directory)
    _require_directory(directory, directory_key)
    pointer = "metadata.ducklake" if table_format == "ducklake" else "metadata/v1.metadata.json"
    record = directory / _CONVERSION_RECORDS[table_format]
    if table_format == "ducklake" and (directory / "metadata.ducklake.wal").exists():
        raise _unowned_file_error(directory / "metadata.ducklake.wal")
    outputs = {path.relative_to(work).as_posix(): path for path in work.rglob("*") if path.is_file()}
    staged_files = {name: _stage_stamp(path, locks) for name, path in outputs.items()}
    incoming = {name: stamp[-1] for name, stamp in staged_files.items()}
    for name in outputs:
        target = directory / name
        if target.is_symlink() or target.resolve() != directory.resolve() / name:
            raise _unowned_file_error(target)
        if name in files:
            if not _unchanged(target, stamps[name]):
                raise _unowned_file_error(target)
        elif target.exists():
            raise _unowned_file_error(target)
    document = {"table": directory.name, "files": {**files, **incoming}}
    _require_directory(directory, directory_key)
    if not directory.exists():
        if os.name != "nt":
            staged_files[record.name] = _stamp(publish_json(work / record.name, document))
            work.rename(directory)
            _check_snapshot(directory, staged_files)
            written.update(incoming)
            written.add(record.name)
            return
        directory.mkdir()
        directory_key = _path_key(directory)
    parents = _publication_parents(directory, outputs)
    previous = {name: files[name] for name in incoming.keys() & files.keys() if files[name] != incoming[name]}

    installed: dict[str, _Stamp] = {}

    def publish_receipt(name: str, payload: dict[str, Any]) -> None:
        nonlocal receipt
        source = publish_json(work.parent / name, payload)
        staged = _stage_stamp(source, locks)
        _require_directory(directory, directory_key)
        receipt = _publish_member(directory, record.name, source, staged, receipt, parents)
        installed[record.name] = receipt

    publish_receipt("pending.json", {**document, "previous": previous} if previous else document)
    for name in sorted(outputs, key=lambda n: n == pointer or n.startswith("_delta_log/")):
        commit = name == pointer or name.startswith("_delta_log/")
        if commit:
            _check_snapshot(directory, installed)
        if files.get(name) == incoming[name]:
            installed[name] = stamps[name]
            continue
        _require_directory(directory, directory_key)
        installed[name] = _publish_member(
            directory,
            name,
            outputs[name],
            staged_files[name],
            stamps.get(name),
            parents,
            snapshot=installed if commit else None,
        )
    _check_snapshot(directory, installed)
    if table_format == "delta":
        if previous:
            publish_receipt("complete.json", document)
            _check_snapshot(directory, installed)
        written.update(files)
    else:
        _require_directory(directory, directory_key)
        _remove_stale_conversion_files(directory, files.keys() - incoming.keys(), stamps, table_format == "iceberg")
        publish_receipt("complete.json", {"table": directory.name, "files": incoming})
        _check_snapshot(directory, installed)
    written.update(incoming)
    written.add(record.name)


def _stage_stamp(path: Path, locks: ExitStack) -> _Stamp:
    if os.name == "nt":
        from _winapi import CloseHandle, CreateFile

        read_data = 1
        share_read_delete = 5
        open_existing = 3
        handle = CreateFile(str(path), read_data, share_read_delete, 0, open_existing, 0, 0)
        locks.callback(CloseHandle, handle)
    return _stamp(path)


_WINDOWS_SHARING_VIOLATION = 32


def _check_snapshot(directory: Path, members: Mapping[str, _Stamp]) -> None:
    for name, stamp in members.items():
        path = directory / name
        if not _unchanged(path, stamp):
            raise _unowned_file_error(path)


def _publish_member(
    directory: Path,
    name: str,
    source: Path,
    staged: _Stamp,
    prior: _Stamp | None,
    parents: dict[Path, tuple[int, int] | Path],
    *,
    snapshot: Mapping[str, _Stamp] | None = None,
) -> _Stamp:
    installed = staged

    def install(fd: int | None) -> None:
        nonlocal installed
        try:
            installed = _link_verified(source, directory / name, staged, directory_fd=fd)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != _WINDOWS_SHARING_VIOLATION:
                raise
            raise DatagenBackendError(f"Cannot add to table {directory} while in use. Retry later.") from exc
        if snapshot is not None:
            try:
                _check_snapshot(directory, snapshot)
            except (DatagenBackendError, OSError):
                _retire_members(directory, {name: installed}, remove_empty_folders=False)
                raise

    if prior is None:
        with _pin_parents(directory, Path(name), parents) as fd:
            install(fd)
    else:
        _retire_members(directory, {name: prior}, replacement=(staged[-1], install))
    return installed


@contextmanager
def _guard_link_writes(source: Path, staged: _Stamp) -> Iterator[None]:
    import select
    import sys

    with ExitStack() as locks:
        if os.name == "nt":
            yield
            return
        if sys.platform.startswith("linux"):
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
            if fd < 0:
                raise OSError(ctypes.get_errno(), "Cannot monitor staged file", source)
            locks.callback(os.close, fd)
            in_modify, in_close_write, in_open = 2, 8, 32
            if libc.inotify_add_watch(fd, os.fsencode(source), in_modify | in_close_write | in_open) < 0:
                raise OSError(ctypes.get_errno(), "Cannot monitor staged file", source)
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            yield
            changed = bool(poll.poll(0)) and file_sha256(source) != staged[-1]
        elif hasattr(select, "kqueue"):
            file = locks.enter_context(source.open("rb"))
            queue = select.kqueue()
            locks.callback(queue.close)
            event = select.kevent(
                file.fileno(),
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_ATTRIB,
            )
            queue.control([event], 0, 0)
            yield
            changed = bool(queue.control(None, 1, 0))
        else:
            yield
            changed = file_sha256(source) != staged[-1]
        if changed:
            raise _unowned_file_error(source)


def _link_verified(source: Path, target: Path, staged: _Stamp, *, directory_fd: int | None = None) -> _Stamp:
    with _guard_link_writes(source, staged):
        if not _unchanged(source, staged):
            raise _unowned_file_error(source)
        _install_member(source, target if directory_fd is None else Path(target.name), directory_fd=directory_fd)
        linked = _identity(source)
    if linked[:4] != staged[:4] or not _unchanged(target, (*linked, staged[-1])):
        raise _unowned_file_error(target)
    return (*linked, staged[-1])


def _install_member(
    source: Path, target: Path, *, directory_fd: int | None = None, source_fd: int | None = None
) -> None:
    os.link(source, target, src_dir_fd=source_fd, dst_dir_fd=directory_fd, follow_symlinks=False)


def _remove_stale_conversion_files(
    directory: Path,
    stale: Iterable[str],
    stamps: Mapping[str, _Stamp],
    remove_empty_folders: bool,
) -> None:
    members = {name: stamps[name] for name in stale}
    _retire_members(directory, members, remove_empty_folders=remove_empty_folders)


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
        if (
            not verified
            or members - {_CONVERSION_RECORDS[table_format]} - verified.keys()
            or (
                table_format in _GENERATION_FORMATS and recorded_size(directory, entry, verified) != entry["size_bytes"]
            )
        ):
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
    if _interrupted(directory):
        with _publication(output_dir), ExitStack() as locks:
            _recover_replacements(directory, locks)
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
    _require_directory(directory, _path_key(directory))
    for path in directory.rglob("*") if directory.is_dir() else ():
        if path.is_dir() and not path.is_symlink():
            _require_directory(path, _path_key(path))
            continue
        name = path.relative_to(output_dir).as_posix()
        staged = targets.get(name)
        if path.is_symlink() or not (
            name in owned or (staged is not None and matches_digest(path, staged.size_bytes, staged.sha256))
        ):
            raise _unowned_file_error(path, unlisted=name not in owned)


def _independent_members(output_dir: Path, table: str) -> set[str]:
    members = _unreplaced_table_paths(output_dir).get(table, set())
    manifest = _read_json(output_dir / MANIFEST_FILENAME)
    entries = get_table_files(manifest, table, "parquet")
    members.update(entry["path"] for entry in entries if not entry.get("is_directory"))
    return members


def _remove_stale(
    output_dir: Path,
    table: str,
    stale: set[str],
    *,
    before_unlink: Callable[[Path], None] | None = None,
    publishing: bool = False,
) -> None:
    directory = output_dir / table
    directory_key = _path_key(directory)
    _require_directory(directory, directory_key)
    formats = [fmt for fmt, receipt in _CONVERSION_RECORDS.items() if f"{table}/{receipt}" in stale]
    with ExitStack() as locks:
        busy = (
            any(fmt in _GENERATION_FORMATS for fmt in formats)
            and directory.is_dir()
            and not _lock_generation(locks, directory, exclusive=True)
        )
        deferred = {}
        verified: dict[str, _Stamp] = {}
        missing: set[Path] = set()
        for fmt in formats:
            receipt = _CONVERSION_RECORDS[fmt]
            marker = f"{table}/{receipt}"
            stamps: dict[str, _Stamp] = {}
            _conversion_files(directory, fmt, stamps=stamps, missing=missing)
            if not stamps:
                continue
            if busy and fmt in _GENERATION_FORMATS:
                deferred[marker] = {fmt: stamps[receipt]}
            else:
                verified.update({name: stamp for name, stamp in stamps.items() if f"{table}/{name}" in stale})
            stale.difference_update(f"{table}/{name}" for name in stamps)
        if deferred:
            with nullcontext() if publishing else _publication(output_dir):
                records = _read_generations(output_dir)
                if records is None:
                    raise _unowned_file_error(output_dir / SUPERSEDED_TABLES_FILENAME)
                publish_json(output_dir / SUPERSEDED_TABLES_FILENAME, {**records, **deferred})
        independent = _independent_members(output_dir, table) if formats and stale - {table} else set()
        for name in stale:
            if name == table:
                continue
            path = output_dir / name
            if path.is_symlink():
                raise _unowned_file_error(path)
            if not path.is_file():
                continue
            if path.is_relative_to(directory):
                if formats and name not in independent:
                    raise _unowned_file_error(path)
                verified[path.relative_to(directory).as_posix()] = _stamp(path)
            else:
                if before_unlink is not None:
                    before_unlink(path)
                path.unlink()
        _require_directory(directory, directory_key)
        _retire_members(directory, verified, before_unlink)
        if (stale or verified) and directory.is_dir():
            if "ducklake" in formats:
                missing.update((Path("data"), Path("data/main"), Path("data/main") / table))
            _remove_empty_directories(directory, missing)
            if not any(directory.iterdir()):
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


def _place_staged_file(
    source: Path,
    target: Path,
    *,
    root: Path,
    parent_fd: int | None,
    previous: tuple[int, int | str, int, int, int] | None,
) -> None:
    leaf = target if parent_fd is None else Path(target.name)
    if previous is None:
        if not _move_exclusive(source, leaf, target_fd=parent_fd):
            raise _unowned_file_error(target, unlisted=True)
        return
    original = _stamp(target)
    if original[:5] != previous:
        raise _unowned_file_error(target)
    move = {
        "name": target.relative_to(root).as_posix(),
        "original": original,
        "replacement": file_sha256(source),
        "staged": True,
    }
    retired = Path(mkdtemp(prefix=".benchbox-retiring-", dir=root))
    saved = retired / "member"
    journal = retired / "replacement.json"
    publish_json(journal, move)
    installed = False
    try:
        with _pin_parents(retired, Path(saved.name), {Path(): _path_key(retired)}) as fd:
            parked = saved if fd is None else Path(saved.name)
            if not _move_exclusive(leaf, parked, source_fd=parent_fd, target_fd=fd):
                raise _unowned_file_error(target)
            try:
                info = _verify_moved_identity(parked, fd, previous)
                installed = _move_exclusive(source, leaf, target_fd=parent_fd)
                if not installed:
                    raise _unowned_file_error(target, unlisted=True)
            finally:
                if not installed and not _move_exclusive(parked, leaf, source_fd=fd, target_fd=parent_fd):
                    logger.warning("Keeping displaced file in %s: cannot safely restore %s", saved, target)
            if not os.path.samestat(info, os.stat(parked, dir_fd=fd, follow_symlinks=False)):
                raise _unowned_file_error(saved)
            os.unlink(parked, dir_fd=fd)
    finally:
        if not saved.exists() and not saved.is_symlink():
            if installed:
                _finish_move(journal)
            elif _completed_move(target, move):
                publish_json(journal, {**move, "restored": _identity(target)})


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
        parents = _publication_parents(output_dir, (name for group in plan.values() for name in group))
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
        prior = _existing_targets(output_dir, moves, listed)
        root = output_dir.resolve()
        for parent, key in parents.items():
            _require_directory(root / parent, key)
        retire_manifest(output_dir, owned)
        _place_files(staging, output_dir, moves, listed, parents, prior)
        for table, targets in plan.items():
            _remove_stale(
                output_dir,
                table,
                owned.get(table, set()) - targets.keys(),
                before_unlink=before_unlink,
                publishing=True,
            )
    return {table: tuple(output_dir / name for name in targets) for table, targets in plan.items()}


def _lock_generation(locks: ExitStack, folder: Path, *, exclusive: bool, creating: bool = False) -> bool:
    if os.name == "nt":
        from _winapi import CloseHandle, CreateFile

        info = folder.stat()
        list_directory = 1
        add_file = 2
        delete_access = 0x10000
        share_read = 1
        share_read_write = 3
        share_delete = 4
        create_new = 1
        open_existing = 3
        backup_semantics = 0x02000000
        delete_on_close = 0x04000000
        with ExitStack() as acquired:
            try:
                if exclusive or creating:
                    guard = folder.with_name(f".benchbox-writer-{info.st_ino}.lock")
                    writer = CreateFile(str(guard), delete_access, 0, 0, create_new, delete_on_close, 0)
                    acquired.callback(CloseHandle, writer)
                sharing = share_read_write if creating else share_read
                handle = CreateFile(
                    str(folder),
                    add_file if exclusive else list_directory,
                    share_read_write | share_delete if exclusive else sharing,
                    0,
                    open_existing,
                    backup_semantics,
                    0,
                )
            except OSError as exc:
                if exc.winerror not in {5, 32, 80, 183}:
                    raise
                return False
            acquired.callback(CloseHandle, handle)
            if not folder.exists() or not os.path.samestat(info, folder.stat()):
                return False
            locks.enter_context(acquired.pop_all())
            return True

    import fcntl

    with ExitStack() as acquired:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        acquired.callback(os.close, fd)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not folder.exists() or not os.path.samestat(os.fstat(fd), folder.stat()):
            return False
        locks.enter_context(acquired.pop_all())
        return True


class GenerationLeases:
    def __init__(self) -> None:
        self._locks = ExitStack()
        self._converted = self._locks.enter_context(ExitStack())
        self._holds_converted = False
        finalize(self, self._locks.close)

    def close(self) -> None:
        self._locks.close()

    def release_converted(self) -> bool:
        self._converted.close()
        released = self._holds_converted
        self._holds_converted = False
        return released

    def hold(self, output_dir: Path, folder: Path, *, creating: bool = False, member_only: bool = False) -> None:
        relative = folder.relative_to(output_dir)
        if ".." in relative.parts or folder.resolve() != output_dir.resolve() / relative:
            raise DatagenBackendError(f"Refusing a linked table folder: {folder}")
        locks = self._locks if _is_generation_name(relative.as_posix()) else self._converted
        try:
            if _lock_generation(locks, folder, exclusive=False, creating=creating):
                if _interrupted(folder):
                    self.close()
                    raise DatagenBackendError(f"Interrupted conversion in {folder}. Retry conversion before loading.")
                if not creating and not member_only and _has_iceberg_metadata(folder):
                    from benchbox.utils.native_datagen import is_table_location

                    if not is_table_location("iceberg", folder):
                        self.close()
                        raise DatagenBackendError(f"Iceberg metadata points outside {folder}. Regenerate the table.")
                if locks is self._converted:
                    self._holds_converted = True
                return
        except FileNotFoundError:
            pass
        raise DatagenBackendError(f"Table folder changed before it could be locked: {folder}. Retry the run.")


def hold_generations(owner: Any, output_dir: Path, manifest: dict[str, Any], table_format: str | None = None) -> None:
    root = output_dir.resolve()
    folders: dict[Path, Path] = {}
    selected = set()
    shared: dict[str, Any] | None = None
    for table in manifest.get("tables", {}):
        for entry in get_table_files(manifest, table, table_format) or get_table_files(manifest, table):
            path = _manifest_path(root, entry["path"])
            dataset = root
            if not path.is_relative_to(root):
                generator = getattr(getattr(owner, "_impl", owner), "data_generator", None)
                source = getattr(generator, "source_dir", None)
                if not isinstance(source, Path) or source.is_symlink():
                    raise ValueError(f"Manifest entry outside the dataset: {path}")
                dataset = source.resolve()
                if shared is None:
                    shared = _read_json(dataset / MANIFEST_FILENAME)
                entries = get_table_files(shared, table, table_format) or get_table_files(shared, table)
                if not path.is_relative_to(dataset) or not any(
                    _manifest_path(dataset, item["path"]) == path for item in entries
                ):
                    raise ValueError(f"Manifest entry outside the declared source table: {path}")
            selected.add(path)
            generation = Path(*path.relative_to(dataset).parts[:4])
            if _is_generation_name(generation.as_posix()):
                folders[dataset / generation] = dataset
            if entry.get("is_directory"):
                members = (entry.get("metadata") or {}).get("directory_files", ())
                if not _OPEN_TABLE_RECEIPTS.keys().isdisjoint(members):
                    folders[path] = path.parent
    _hold_folders(owner, folders, selected, root)


def _manifest_path(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name:
        raise ValueError("the manifest does not list valid table paths")
    return root.joinpath(name).resolve()


def _listed_path(root: Path, name: str) -> Path | None:
    path = _manifest_path(root, name)
    if os.name != "nt" and "\\" in name and _manifest_path(root, name.replace("\\", "/")) != path:
        raise ValueError(f"ambiguous manifest path: {name}")
    return path.relative_to(root) if path.is_relative_to(root) else None


def _local_paths(value: Any) -> Iterator[Path]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _local_paths(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _local_paths(item)
    elif isinstance(value, (str, os.PathLike)):
        from benchbox.utils.cloud_storage import is_cloud_path

        name = os.fspath(value)
        if isinstance(value, str) and value.partition(":")[2].startswith("//") and is_cloud_path(value):
            return
        if isinstance(name, str):
            yield Path(name).resolve()


def _has_iceberg_metadata(folder: Path) -> bool:
    from benchbox.utils.iceberg_layout import is_iceberg_directory

    return (folder / _CONVERSION_RECORDS["iceberg"]).is_file() or is_iceberg_directory(folder)


def _external_table_root(folder: Path) -> bool:
    return (
        (folder / "_delta_log").is_dir()
        or (folder / ".benchbox-commits").is_dir()
        or _has_iceberg_metadata(folder)
        or (folder / _CONVERSION_RECORDS["delta"]).is_file()
        or _interrupted(folder)
    )


def hold_external_generations(owner: Any, tables: Mapping[str, Any]) -> None:
    _hold_folders(owner, {}, set(_local_paths(tables)))


def _hold_folders(owner: Any, folders: dict[Path, Path], selected: set[Path], root: Path | None = None) -> None:
    visited = set()
    for path in selected:
        for folder in (path, *path.parents):
            if folder == root or folder in visited:
                break
            visited.add(folder)
            if not folder.is_dir() or not _external_table_root(folder):
                continue
            if len(folder.parts) >= 5 and _is_generation_name(Path(*folder.parts[-4:]).as_posix()):
                folders[folder] = folder.parents[3]
            else:
                folders[folder] = folder.parent
    if folders:
        leases = GenerationLeases()
        for folder, root in folders.items():
            leases.hold(root, folder, member_only=folder not in selected)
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


def record_generation(
    output_dir: Path,
    folder: Path,
    files: Iterable[str] = (),
    *,
    hashes: Mapping[str, str] | None = None,
    data_files: Mapping[str, Mapping[str, Any]] | None = None,
    staged: Mapping[str, _Stamp] | None = None,
) -> dict[str, _Stamp]:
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
        if data_files is not None and relative in data_files:
            file = data_files[relative]
            identity = _identity(path)
            if identity[2:4] != (file["bytes"], file["modified_ns"]):
                raise DatagenBackendError(f"Data file changed before ownership was recorded: {path}")
            members[relative] = (*identity, file["sha256"])
        else:
            members[relative] = _stamp(path)
        if hashes is not None and relative in hashes and members[relative][-1] != hashes[relative]:
            raise DatagenBackendError(f"Committed file changed before ownership was recorded: {path}")
    if staged is not None and any(members.get(key) != stamp for key, stamp in staged.items()):
        raise DatagenBackendError(f"Staged files changed before ownership was recorded: {folder}")
    entry = {"files": members} if members else None
    with _publication(output_dir):
        record = _read_generations(output_dir)
        if record is not None:
            prior = (record.get(name) or {}).get("files", {})
            if any(list(members.get(key, ())) != stamp for key, stamp in prior.items()):
                raise DatagenBackendError(f"Staged files changed before ownership was recorded: {folder}")
            publish_json(output_dir / SUPERSEDED_TABLES_FILENAME, {**record, name: entry})
    return members


def deferred_converted_table(directory: Path) -> bool:
    if directory.is_symlink():
        return False
    record = _read_generations(directory.parent) or {}
    members = set()
    for name, fmt in _OPEN_TABLE_RECEIPTS.items():
        entry = record.get(f"{directory.name}/{name}")
        receipt = directory / name
        if not isinstance(entry, dict) or receipt.is_symlink() or not receipt.is_file():
            continue
        recorded = entry.get(fmt)
        if not _valid_member(name, recorded) or not _matches_moved(receipt, recorded):
            continue
        files = _read_json(receipt).get("files")
        if isinstance(files, dict) and files:
            members.add(name)
            members.update(files)
    return bool(members) and all(
        not path.is_symlink() and (path.is_dir() or path.relative_to(directory).as_posix() in members)
        for path in directory.rglob("*")
    )


def _path_key(path: Path) -> tuple[int, int] | Path:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not info.st_ino:
        raise ValueError(f"cannot identify {path}")
    return info.st_dev, info.st_ino


def _retire_conversions(output_dir: Path, record: dict[str, Any], listed: set[Path], manifest: dict[str, Any]) -> None:
    root = output_dir.resolve()
    listed_keys = None
    enclosing = {_path_key(root / path.parts[0]) for path in listed if len(path.parts) > 1 and (root / path).is_dir()}
    for name, entry in tuple(record.items()):
        marker = Path(name)
        fmt = _OPEN_TABLE_RECEIPTS.get(marker.name)
        if not fmt or len(marker.parts) != 2 or marker.anchor or marker.parts[0] == ".." or not isinstance(entry, dict):
            continue
        directory = output_dir / marker.parent
        receipt = output_dir / marker
        if directory.is_symlink() or directory.resolve() != root / marker.parent:
            continue
        table_key = _path_key(directory)
        current = any(
            (path := _listed_path(root, item["path"])) is not None and _path_key(root / path) == table_key
            for table in manifest["tables"]
            for item in get_table_files(manifest, table, fmt)
        )
        if isinstance(table_key, Path):
            del record[name]
            continue
        with ExitStack() as locks:
            if not _lock_generation(locks, directory, exclusive=True):
                continue
            _require_directory(directory, table_key)
            expected = entry.get(fmt)
            if not _valid_member(marker.name, expected) or receipt.is_symlink():
                logger.warning("Keeping %s: invalid deferred ownership evidence", directory)
                continue
            if "committed" in entry:
                if (
                    current
                    or entry.get("directory") != list(table_key)
                    or _listed_retirement_members(root, table_key, listed, entry["committed"])
                ):
                    continue
                _finish_retirement(directory, table_key, entry["committed"], expected)
                if not any(directory.iterdir()):
                    directory.rmdir()
                del record[name]
                continue
            if _interrupted(directory):
                _recover_retirement(receipt, expected)
                listed_keys = None
                if _interrupted(directory):
                    logger.warning("Keeping %s: unresolved publication journal", directory)
                    continue
            if current or not receipt.is_file():
                del record[name]
                continue
            stamps: dict[str, _Stamp] = {}
            missing: set[Path] = set()
            _conversion_files(directory, fmt, stamps=stamps, missing=missing)
            observed = stamps.get(marker.name)
            if not observed or list(observed[:4]) != expected[:4] or observed[-1] != expected[-1]:
                del record[name]
                continue
            if listed_keys is None:
                listed_keys = {_path_key(root / path) for path in listed}
            protected = table_key in enclosing or _path_key(root) in listed_keys
            if not protected and listed_keys.isdisjoint(_path_key(directory / member) for member in stamps):
                _require_directory(directory, table_key)
                _retire_members(directory, stamps, deferred=(record, name, table_key, expected))
                _require_directory(directory, table_key)
                _remove_empty_directories(directory, missing)
                if not any(directory.iterdir()):
                    directory.rmdir()
                del record[name]


def _listed_retirement_members(
    root: Path, table_key: tuple[int, int], listed: set[Path], moves: dict[str, Any]
) -> bool:
    members = {Path(move["name"]) for move in moves.values()}
    for path in listed:
        if not path.parts:
            return True
        if len(path.parts) > 1 and _path_key(root / path.parts[0]) == table_key:
            relative = Path(*path.parts[1:])
            if relative in members or any(relative in member.parents for member in members):
                return True
    return False


def _require_directory(directory: Path, identity: tuple[int, int] | Path) -> None:
    if (
        directory.is_symlink()
        or directory.resolve() != directory.parent.resolve() / directory.name
        or (isinstance(identity, tuple) and _path_key(directory) != identity)
    ):
        raise _unowned_file_error(directory)


def _finish_retirement(
    directory: Path,
    identity: tuple[int, int],
    committed: dict[str, Any],
    expected: list[Any],
    verified: Mapping[str, tuple[int, int | str, int, int, int]] | None = None,
) -> None:
    if not isinstance(committed, dict) or not committed:
        raise _unowned_file_error(directory)
    parents = set()
    for folder, move in committed.items():
        _require_directory(directory, identity)
        quarantine = directory / folder
        if (
            Path(folder).name != folder
            or not folder.startswith(".benchbox-retiring-")
            or quarantine.is_symlink()
            or quarantine.resolve() != directory.resolve() / folder
            or not isinstance(move, dict)
            or move.get("retirement") != expected
            or not _valid_member(move["name"], move["original"])
        ):
            raise _unowned_file_error(quarantine)
        parents.update(parent for parent in Path(move["name"]).parents if parent.parts)
        journal = quarantine / "replacement.json"
        saved = quarantine / "member"
        if not journal.exists() and not saved.exists():
            if quarantine.is_dir() and not any(quarantine.iterdir()):
                quarantine.rmdir()
            continue
        if journal.is_symlink() or _read_json(journal) != move or saved.is_symlink():
            raise _unowned_file_error(journal)
        if saved.exists():
            _require_directory(directory, identity)
            _discard_saved(saved, _path_key(quarantine), move["original"], (verified or {}).get(folder))
        _finish_move(journal)
    _require_directory(directory, identity)
    _remove_empty_directories(directory, parents)


def _recover_retirement(receipt: Path, expected: list[Any]) -> None:
    directory = receipt.parent
    recovered: list[Path] = []
    _restore_moves(directory, retirement=expected, authorized={receipt.name: expected[-1]}, recovered=recovered)
    if not receipt.is_file() or receipt.is_symlink() or not _matches_moved(receipt, expected):
        return
    document = _read_json(receipt)
    files = document.get("files")
    if document.get("table") != directory.name or not isinstance(files, dict):
        return
    _restore_moves(directory, retirement=expected, authorized=files, recovered=recovered)
    if _conversion_files(directory, _OPEN_TABLE_RECEIPTS[receipt.name]) != files:
        raise _unowned_file_error(directory)
    for journal in recovered:
        _finish_move(journal)


def _require_unlisted_quarantines(output_dir: Path, manifest: dict[str, Any] | None = None) -> set[Path]:
    root = output_dir.resolve()
    path = root / MANIFEST_FILENAME
    if manifest is None:
        if not path.exists() and not path.is_symlink():
            return set()
        manifest = _read_json(path)
    if not isinstance(manifest.get("tables"), dict) or not manifest["tables"]:
        raise _unowned_file_error(path)
    listed = set()
    has_entries = False
    for entry in file_entries(manifest, None):
        has_entries = True
        names = [entry["path"]]
        if (entry.get("metadata") or {}).get("directory_files") is not None:
            names.extend(recorded_entry_files(entry))
        for name in names:
            if (relative := _listed_path(root, name)) is not None:
                listed.add(relative)
    if not has_entries or any(
        part.casefold().startswith(".benchbox-retiring-") for item in listed for part in item.parts
    ):
        raise _unowned_file_error(path)
    return listed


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
            listed = _require_unlisted_quarantines(root, manifest)
            protected = {_path_key(root.joinpath(*path.parts[:4])) for path in listed}
            record = _read_generations(output_dir)
            for folder in candidates:
                relative = folder.relative_to(output_dir)
                if any(_path_key(root / part) in protected for part in (relative, *relative.parents)):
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
        and len(stamp) == 6
        and all(type(stamp[index]) is int for index in (0, 2, 3, 4))
        and (type(stamp[1]) is int or (isinstance(stamp[1], str) and stamp[1].isdecimal()))
        and isinstance(stamp[5], str)
        and len(stamp[5]) == 64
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
        observe = _identity if _CHANGE_TIME_SHOWS_EDITS else _stamp
        if not os.path.samestat(identity, moved.lstat()) or not _inventory_matches(moved, files, expected, observe):
            return False
        if not _remove_inventory(moved, files, quarantine / f"{folder.name}.retired"):
            return False
        for path in sorted(parents, reverse=True):
            (moved / path).rmdir()
        moved.rmdir()
        return True
    finally:
        if moved.exists() or moved.is_symlink():
            if not _move_exclusive(moved, folder):
                logger.warning("Keeping retired table in %s: cannot safely restore %s", moved, folder)
        if not any(quarantine.iterdir()):
            quarantine.rmdir()


def _rename_exclusive(source: Path, target: Path, source_fd: int | None, target_fd: int | None) -> None:
    import ctypes
    import errno
    import sys

    library = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin":
        rename, cwd, exclusive = getattr(library, "renameatx_np", None), -2, 0x4
    elif sys.platform.startswith("linux"):
        rename, cwd, exclusive = getattr(library, "renameat2", None), -100, 1
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), target)
    src_fd = cwd if source_fd is None else source_fd
    dst_fd = cwd if target_fd is None else target_fd
    if rename(src_fd, src, dst_fd, dst, exclusive) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), source, None, target)


def _move_exclusive(source: Path, target: Path, *, source_fd: int | None = None, target_fd: int | None = None) -> bool:
    import errno
    import stat

    try:
        if os.name == "nt":
            source.rename(target)
            return True
        try:
            _rename_exclusive(source, target, source_fd, target_fd)
        except OSError as exc:
            if exc.errno not in {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise
            original = os.stat(source, dir_fd=source_fd, follow_symlinks=False)
            if not stat.S_ISREG(original.st_mode):
                raise
            os.link(source, target, src_dir_fd=source_fd, dst_dir_fd=target_fd, follow_symlinks=False)
            if not os.path.samestat(original, os.stat(target, dir_fd=target_fd, follow_symlinks=False)):
                raise _unowned_file_error(target) from exc
            if not os.path.samestat(original, os.stat(source, dir_fd=source_fd, follow_symlinks=False)):
                raise _unowned_file_error(source) from exc
            os.unlink(source, dir_fd=source_fd)
    except FileExistsError:
        return False
    return True


def _isolate_generation(folder: Path, destination: Path) -> None:
    if not _move_exclusive(folder, destination):
        raise _unowned_file_error(destination)


def _retire_members(
    directory: Path,
    stamps: dict[str, _Stamp],
    before_unlink: Callable[[Path], None] | None = None,
    *,
    remove_empty_folders: bool = True,
    replacement: tuple[str, Callable[[int | None], None]] | None = None,
    deferred: tuple[dict[str, Any], str, tuple[int, int], list[Any]] | None = None,
) -> None:
    if not stamps:
        return
    identity = deferred[2] if deferred is not None else _path_key(directory)
    _require_directory(directory, identity)
    for name, stamp in stamps.items():
        if not _unchanged(directory / name, stamp):
            raise _unowned_file_error(directory / name)
    retirement = deferred[3] if deferred is not None else None
    pending = {}
    verified: dict[str, tuple[int, int | str, int, int, int]] = {}
    quarantine = None
    try:
        for name in sorted(stamps, key=lambda item: item in _CONVERSION_RECORDS.values()):
            _require_directory(directory, identity)
            original = stamps[name]
            if quarantine is None or retirement is not None:
                quarantine = Path(mkdtemp(prefix=".benchbox-retiring-", dir=directory))
            discard = quarantine / "member"
            journal = quarantine / "replacement.json"
            move = {
                "name": name,
                "original": list(original),
                "replacement": replacement[0] if replacement else None,
                "retirement": retirement,
            }
            publish_json(journal, move)
            if before_unlink is not None:
                before_unlink(directory / name)
            _require_directory(directory, identity)
            if not _remove_inventory(
                directory, {name: original}, discard, replacement, retain=replacement is None, verified=verified
            ):
                raise _unowned_file_error(directory / name)
            if retirement is None:
                _require_directory(directory, identity)
                if replacement is None:
                    publish_json(journal, {**move, "deleted": True})
                    _discard_saved(discard, _path_key(quarantine), list(original), verified[quarantine.name])
                journal.unlink()
            else:
                pending[quarantine.name] = move
    finally:
        if quarantine is not None and not any(quarantine.iterdir()):
            quarantine.rmdir()
    if deferred is not None:
        record, marker, identity, expected = deferred
        record[marker] = {**record[marker], "directory": list(identity), "committed": pending}
        publish_json(directory.parent / SUPERSEDED_TABLES_FILENAME, record)
        _finish_retirement(directory, identity, pending, expected, verified)
        return
    if remove_empty_folders:
        parents = {parent for name in stamps for parent in Path(name).parents if parent.parts}
        _remove_empty_directories(directory, parents)


def _remove_empty_directories(directory: Path, parents: set[Path]) -> None:
    root = directory.resolve()
    for parent in sorted(parents, reverse=True):
        folder = directory / parent
        if folder.resolve() == root / parent and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def _remove_inventory(
    folder: Path,
    files: dict[str, Any],
    discard: Path,
    replacement: tuple[str, Callable[[int | None], None]] | None = None,
    *,
    retain: bool = False,
    verified: dict[str, tuple[int, int | str, int, int, int]] | None = None,
) -> bool:
    folder_key, quarantine_key = _path_key(folder), _path_key(discard.parent)
    root = folder.resolve()
    for name in sorted(files, key=lambda name: name in _CONVERSION_RECORDS.values()):
        _require_directory(folder, folder_key)
        _require_directory(discard.parent, quarantine_key)
        stamp = files[name]
        member = folder / name
        if member.resolve() != root / name:
            return False
        parents = _publication_parents(folder, [name], root_key=folder_key)
        with (
            _pin_parents(folder, Path(name), parents) as fd,
            _pin_parents(discard.parent, Path(discard.name), {Path(): quarantine_key}) as dest_fd,
        ):
            source = member if fd is None else Path(member.name)
            saved = discard if dest_fd is None else Path(discard.name)
            if not _move_exclusive(source, saved, source_fd=fd, target_fd=dest_fd):
                return False
            try:
                _require_directory(folder, folder_key)
                _require_directory(discard.parent, quarantine_key)
                if not discard.is_file() or discard.is_symlink():
                    raise _unowned_file_error(member)
                moved_identity = _identity(discard)
                if not _matches_moved(discard, stamp):
                    raise _unowned_file_error(member)
                if verified is not None:
                    verified[discard.parent.name] = moved_identity
                if replacement is not None:
                    replacement[1](fd)
            except (DatagenBackendError, OSError):
                if not _move_exclusive(saved, source, source_fd=dest_fd, target_fd=fd):
                    logger.warning("Keeping unexpected member in %s: cannot safely restore %s", discard, member)
                return False
            if not retain:
                _require_directory(folder, folder_key)
                _require_directory(discard.parent, quarantine_key)
                os.unlink(saved, dir_fd=dest_fd)
    return True


def _inventory_matches(
    folder: Path,
    files: dict[str, Any],
    expected: set[Path],
    observe: Callable[[Path], tuple[Any, ...]] = _stamp,
) -> bool:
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
        elif not member.is_file() or list(current := observe(member)) != stamp[: len(current)]:
            return False
        observed += 1
    return observed == len(expected)


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        content = path.read_bytes()
    except OSError:
        return {}
    return _parse_json(content)


def _parse_json(content: bytes) -> dict[str, Any]:
    try:
        document = json.loads(content)
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


__all__ = [
    "GenerationLeases",
    "converting_table",
    "deferred_converted_table",
    "hold_external_generations",
    "hold_generations",
    "matches_digest",
    "owned_table_paths",
    "publish_staged_tables",
    "publishing_files",
    "recover_staged_moves",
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
