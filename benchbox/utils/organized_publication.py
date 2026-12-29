from __future__ import annotations

import json
import logging
import os
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    REPLACED_FILES_FILENAME,
    SUPERSEDED_TABLES_FILENAME,
    file_entries,
    file_sha256,
    forget_replaced_files,
    layout_requested,
    manifest_entry_path,
    recorded_entry_files,
    verify_file_digests,
)
from benchbox.utils.part_publication import publication_lock, publish_json

logger = logging.getLogger(__name__)

STAGING_PREFIX = ".organized-"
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
        with _publication(directory.parent):
            record = directory / _CONVERSION_RECORDS[table_format]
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
            _publish_conversion(directory, table_format, work, files, written)


def _publish_conversion(
    directory: Path, table_format: str, work: Path, files: dict[str, str], written: set[str]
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
        if target.exists() and (name not in files or not target.is_file() or file_sha256(target) != files[name]):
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
            if target.is_symlink() or not target.is_file() or file_sha256(target) != files[name]:
                raise _unowned_file_error(target)
            os.replace(outputs[name], target)
        else:
            os.link(outputs[name], target)
    if table_format in {"parquet", "ducklake"}:
        for name in files.keys() - incoming.keys():
            target = directory / name
            if target.is_symlink() or not target.is_file() or file_sha256(target) != files[name]:
                raise _unowned_file_error(target)
            target.unlink()
        publish_json(record, {"table": directory.name, "files": incoming})
    else:
        if previous:
            publish_json(record, document)
        written.update(files)
    written.update(incoming)
    written.add(record.name)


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
    output_dir: Path, table: str, stale: set[str], *, before_unlink: Callable[[Path], None] | None = None
) -> None:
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
            remove_replaced_files(
                output_dir,
                table,
                owned.get(table, ()),
                [output_dir / name for name in targets],
                before_unlink=before_unlink,
            )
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
            with _publication(output_dir):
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
        with _publication(output_dir):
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
    "converting_table",
    "matches_digest",
    "owned_table_paths",
    "publish_staged_tables",
    "publishing_files",
    "record_replaceable_files",
    "record_superseded_tables",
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
