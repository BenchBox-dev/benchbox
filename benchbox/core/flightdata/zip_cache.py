from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

BTS_ZIP_CACHE_ENV = "BENCHBOX_BTS_ZIP_CACHE_DIR"


def cache_directory() -> Path | None:
    configured = os.environ.get(BTS_ZIP_CACHE_ENV)
    return Path(configured) if configured else None


def _entry(directory: Path, expected_sha256: str) -> Path:
    return directory / f"{expected_sha256}.zip"


def read_verified(expected_sha256: str | None) -> bytes | None:
    directory = cache_directory()
    if directory is None or expected_sha256 is None:
        return None
    path = _entry(directory, expected_sha256)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        path.unlink(missing_ok=True)
        return None
    return data


def store_verified(expected_sha256: str | None, data: bytes) -> None:
    directory = cache_directory()
    if directory is None or expected_sha256 is None:
        return
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        return
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".partial")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, _entry(directory, expected_sha256))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def has_verified(expected_sha256: str) -> bool:
    return read_verified(expected_sha256) is not None
