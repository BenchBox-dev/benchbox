import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from benchbox.utils.host_lock import lock_exclusive, unlock

_GENERATION_PREFIX = ".benchbox-generation-"


def _lock_name(manifest_name: str) -> str:
    return f".{manifest_name}.conversion.lock"


def is_dataset_generation_artifact(path: Path, manifest_name: str) -> bool:
    return path.name.startswith(_GENERATION_PREFIX) or path.name == _lock_name(manifest_name)


@contextmanager
def dataset_lock(manifest_path: Path) -> Iterator[None]:
    manifest_path = manifest_path.resolve()
    lock_path = manifest_path.with_name(_lock_name(manifest_path.name))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "rb" if os.name != "nt" and lock_path.exists() else "a+b"
    with lock_path.open(mode) as lock:
        lock_exclusive(lock.fileno())
        try:
            yield
        finally:
            unlock(lock.fileno())


def new_generation(root: Path) -> Path:
    directory = root / f"{_GENERATION_PREFIX}{uuid4().hex}"
    directory.mkdir(parents=True)
    return directory
