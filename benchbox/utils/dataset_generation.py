import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from uuid import uuid4

from benchbox.utils.host_lock import lock_exclusive, unlock

_GENERATION_PREFIX = ".benchbox-generation-"
_Snapshots = dict[Path, dict[str, Any]]
_selection: ContextVar[_Snapshots | None] = ContextVar("dataset_selection", default=None)


@contextmanager
def capture_manifests() -> Iterator[None]:
    parent = _selection.get()
    captured: _Snapshots = {}
    token = _selection.set(captured)
    try:
        yield
        if parent is not None:
            parent.update(captured)
    finally:
        _selection.reset(token)


def selected_manifest(path: Path) -> dict[str, Any] | None:
    captured = _selection.get()
    return captured.get(path.resolve()) if captured else None


def remember_manifest(path: Path, payload: dict[str, Any]) -> None:
    captured = _selection.get()
    if captured is not None:
        captured[path.resolve()] = payload


def remember_serialized_manifest(path: Path, payload: str) -> None:
    if _selection.get() is not None:
        remember_manifest(path, json.loads(payload))


def publish_legacy_manifest(target_dir: Path, generation_dir: Path) -> None:
    from benchbox.utils.atomic_manifest import atomic_write_manifest
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

    staging = generation_dir / MANIFEST_FILENAME
    manifest = json.loads(staging.read_bytes())
    root = generation_dir.resolve()
    for table in manifest["tables"].values():
        groups = (table,) if isinstance(table, list) else table["formats"].values()
        for entries in groups:
            for entry in entries:
                file = (root / entry["path"]).resolve(strict=True)
                entry["path"] = (Path(generation_dir.name) / file.relative_to(root)).as_posix()
    staging.unlink()
    atomic_write_manifest(target_dir / MANIFEST_FILENAME, json.dumps(manifest, indent=2) + "\n")


def _lock_name(manifest_name: str) -> str:
    return f".{manifest_name}.conversion.lock"


def is_dataset_generation_artifact(path: Path, manifest_name: str) -> bool:
    return path.name.startswith(_GENERATION_PREFIX) or path.name == _lock_name(manifest_name)


@contextmanager
def dataset_lock(manifest_path: Path) -> Iterator[None]:
    manifest_path = manifest_path.resolve()
    lock_path = manifest_path.with_name(_lock_name(manifest_path.name))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock = lock_path.open("a+b")
    except PermissionError:
        if os.name == "nt":
            raise
        lock = lock_path.open("rb")
    with lock:
        lock_exclusive(lock.fileno())
        try:
            yield
        finally:
            unlock(lock.fileno())


def is_immutable_inventory(manifest: dict[str, Any] | None) -> bool:
    from benchbox.utils.table_inventory import table_formats

    tables = (manifest or {}).get("tables")
    if not isinstance(tables, dict) or not tables:
        return False
    for table in tables.values():
        formats = table_formats(table)
        if not formats:
            return False
        for entries in formats.values():
            if not entries:
                return False
            for entry in entries:
                parts = Path(entry["path"]).parts
                if len(parts) < 2 or not parts[0].startswith(_GENERATION_PREFIX) or ".." in parts:
                    return False
    return True


def new_generation(root: Path) -> Path:
    directory = root / f"{_GENERATION_PREFIX}{uuid4().hex}"
    directory.mkdir(parents=True)
    return directory
