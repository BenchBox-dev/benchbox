from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.host_lock import try_lock, unlock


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


@contextmanager
def publication_lock(directory: Path, *, wait: bool = False) -> Iterator[None]:
    path = directory.with_name(f".{directory.name}.parts.lock")
    if directory.is_symlink() or path.is_symlink():
        raise DatagenBackendError(f"Refusing a symlinked part directory or lock: {directory}")
    with path.open("a+b") as lock:
        start = mono_time()
        while not try_lock(lock.fileno()):
            if not wait or elapsed_seconds(start) >= 60:
                raise DatagenBackendError(f"Part publication in progress: {directory}")
            time.sleep(0.05)
        try:
            yield
        finally:
            unlock(lock.fileno())


def publish_json(path: Path, data: dict[str, Any]) -> Path:
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except (OSError, TypeError, ValueError):
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path
