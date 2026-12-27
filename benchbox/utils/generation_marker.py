from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GENERATION_IN_PROGRESS_MARKER = ".benchbox-generation-in-progress"

_lock = threading.Lock()
_active: dict[Path, tuple[int, bool]] = {}
_held = threading.local()


def _local_directory(data_dir: Any) -> Path | None:
    from benchbox.utils.cloud_storage import CloudStagingPath, DatabricksPath

    if isinstance(data_dir, (DatabricksPath, CloudStagingPath)):
        data_dir = Path(os.fspath(data_dir))
    if not isinstance(data_dir, Path):
        return None
    return Path(os.path.realpath(data_dir))


def generation_in_progress(data_dir: Any) -> bool:
    directory = _local_directory(data_dir)
    if directory is None or not (directory / GENERATION_IN_PROGRESS_MARKER).exists():
        return False
    with _lock:
        active = _active.get(directory)
    return active is None or active[1]


@contextmanager
def dataset_lock(data_dir: Any) -> Iterator[None]:
    from benchbox.utils.host_lock import lock_exclusive, try_lock, unlock

    directory = _local_directory(data_dir)
    held: set[Path] = _held.__dict__.setdefault("directories", set())
    if directory is None or directory in held:
        yield
        return
    path = directory.with_name(f".{directory.name}.generation.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if not try_lock(lock.fileno()):
            logger.warning("Another BenchBox run is writing %s. Waiting for it to finish.", directory)
            lock_exclusive(lock.fileno())
        held.add(directory)
        try:
            yield
        finally:
            held.remove(directory)
            unlock(lock.fileno())


@contextmanager
def track_generation(data_dir: Any) -> Iterator[None]:
    directory = _local_directory(data_dir)
    if directory is None:
        yield
        return
    marker = directory / GENERATION_IN_PROGRESS_MARKER
    with dataset_lock(directory):
        with _lock:
            depth, stale = _active.get(directory, (0, False))
            _active[directory] = (depth + 1, stale if depth else marker.exists())
        try:
            if not depth:
                directory.mkdir(parents=True, exist_ok=True)
                marker.touch()
            yield
        except BaseException:
            _leave(directory)
            raise
        if _leave(directory):
            marker.unlink(missing_ok=True)


def _leave(directory: Path) -> bool:
    with _lock:
        depth, stale = _active[directory]
        if depth > 1:
            _active[directory] = (depth - 1, stale)
            return False
        del _active[directory]
        return True
