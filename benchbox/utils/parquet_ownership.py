from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path


def file_checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def ownership_path(destination: Path, identity: os.stat_result) -> Path:
    return destination.with_name(f".{destination.name}.{identity.st_dev}-{identity.st_ino}.benchbox-owner")


def record_ownership(destination: Path, identity: os.stat_result, manifest: Path, checksums: Mapping[str, str]) -> Path:
    path = ownership_path(destination, identity)
    with path.open("x", encoding="utf-8") as stream:
        json.dump({"manifest": str(manifest.resolve()), "checksums": checksums}, stream)
    return path


def published_checksums(destination: Path, identity: os.stat_result, manifest: Path) -> dict[str, str] | None:
    receipt = ownership_path(destination, identity)
    if not receipt.is_file() or receipt.is_symlink():
        return None
    try:
        record = json.loads(receipt.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("manifest") != str(manifest.resolve()):
        return None
    checksums = record.get("checksums")
    return checksums if isinstance(checksums, dict) else None
