from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import gettempdir
from typing import IO, Any
from uuid import uuid4

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME


def part_stamp_paths(output_dir: Path) -> list[Path]:
    return sorted(output_dir.glob("_datagen_manifest.part-*.json")) if output_dir.is_dir() else []


def part_manifest(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        manifest = json.loads(path.read_bytes())
    except (ValueError, OSError):
        return None
    return manifest if isinstance(manifest, dict) and "part_set" in manifest else None


def is_part_set(output_dir: Path) -> bool:
    return bool(
        part_stamp_paths(output_dir)
        or next(output_dir.glob(".part-attempt-*"), None)
        or part_manifest(output_dir / MANIFEST_FILENAME)
        or pending_replacement(output_dir)
    )


def require_writable_dataset(directory: Path) -> None:
    if is_part_set(directory):
        raise DatagenBackendError(f"Refusing to regenerate a part set in {directory}; use a fresh directory")


def pending_replacement(directory: Path) -> bool:
    for journal in directory.parent.glob(".*.part-replace.json"):
        try:
            if journal.is_symlink():
                raise ValueError("symlink")
            record = json.loads(journal.read_bytes())
            if directory.name in (record["current"], record["replacement"], record["backup"]):
                return True
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DatagenBackendError(f"Unreadable part replacement journal; resolve it first: {journal}") from exc
    return False


_NOT_WRITABLE = (errno.EACCES, errno.EPERM, errno.EROFS)


def open_lock_file(directory: Path, kind: str) -> IO[bytes]:
    path = directory.with_name(f".{directory.name}.{kind}.lock")
    if path.is_symlink():
        raise DatagenBackendError(f"Refusing a symlinked lock: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return path.open("a+b")
    except OSError as exc:
        if path.exists() or exc.errno not in _NOT_WRITABLE:
            raise
        digest = hashlib.sha256(os.fsencode(directory.resolve())).hexdigest()[:16]
        return (Path(gettempdir()) / f"benchbox-{digest}.{kind}.lock").open("a+b")


@contextmanager
def publication_lock(directory: Path, *, wait: bool = False) -> Iterator[None]:
    from benchbox.utils.host_lock import try_lock, unlock

    if directory.is_symlink():
        raise DatagenBackendError(f"Refusing a symlinked part directory: {directory}")
    with open_lock_file(directory, "parts") as lock:
        start = mono_time()
        while not try_lock(lock.fileno()):
            if not wait or elapsed_seconds(start) >= 60:
                raise DatagenBackendError(f"Part publication in progress: {directory}")
            time.sleep(0.05)
        try:
            yield
        finally:
            unlock(lock.fileno())


def publish_json(
    path: Path, data: dict[str, Any], *, sort_keys: bool = True, allow_nan: bool = False, end: str = "\n"
) -> Path:
    def dump(stream: IO[str]) -> None:
        json.dump(data, stream, indent=2, sort_keys=sort_keys, allow_nan=allow_nan)
        stream.write(end)

    if not isinstance(path, Path):
        with path.open("w", encoding="utf-8") as stream:
            dump(stream)
        return path
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    stream = temporary.open("x", encoding="utf-8")
    try:
        with stream:
            dump(stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path
