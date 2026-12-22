from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import benchbox
from benchbox.core.exceptions import ConfigurationError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256, load_manifest, recorded_sha256

logger = logging.getLogger(__name__)

MARKER_FILENAME = "_benchbox.json"


class UploadTarget(Protocol):
    def upload_file(self, local_path: Path, remote_path: str) -> object: ...

    def file_exists(self, remote_path: str) -> bool: ...


def upload_dataset(
    target: UploadTarget,
    *,
    root_uri: str,
    benchmark: str,
    scale: float | None,
    file_format: str,
    platform_name: str,
    tables: Mapping[str, Sequence[tuple[Path, str]]],
    manifest_dir: Path | None = None,
    force: bool = False,
    relocate: Callable[[str, str], tuple[Sequence[tuple[Path, str]], str]] | None = None,
) -> dict[str, str]:
    empty = sorted(table for table, files in tables.items() if not files)
    if empty:
        raise ConfigurationError(
            f"No source files found for table(s) {', '.join(empty)}. Generate the data before loading."
        )

    scale = float(scale) if isinstance(scale, int) else scale
    generated = _generation_entries(manifest_dir)
    described: list[tuple[str, str, int, str]] = []
    row_counts: dict[str, int | None] = {}
    for table, files in sorted(tables.items()):
        counts = []
        for local_path, relative_path in sorted(files, key=lambda item: item[1]):
            size = local_path.stat().st_size
            entry = generated.get(local_path.resolve(), {})
            if entry.get("size_bytes") != size:
                entry = {}
            counts.append(entry.get("row_count"))
            described.append((table, relative_path, size, recorded_sha256(entry) or file_sha256(local_path)))
        row_counts[table] = sum(counts) if all(isinstance(count, int) for count in counts) else None

    identity = json.dumps([benchmark, scale, file_format, described], default=str)
    fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    table_uris = {table: f"{root_uri.rstrip('/')}/{fingerprint}/{table}/" for table in tables}
    metadata_locations: dict[str, str] = {}
    if relocate is not None:
        relocated = {table: relocate(table, uri) for table, uri in table_uris.items()}
        tables = {table: files for table, (files, _) in relocated.items()}
        metadata_locations = {table: location for table, (_, location) in relocated.items()}
    marker_path = f"{fingerprint}/{MARKER_FILENAME}"
    if not force and target.file_exists(marker_path):
        logger.info(f"Dataset {fingerprint} is already uploaded, skipping upload")
        return table_uris

    logger.info(f"Uploading {len(tables)} tables as dataset {fingerprint}")
    for table, files in tables.items():
        for local_path, relative_path in files:
            target.upload_file(local_path, f"{fingerprint}/{table}/{relative_path}")

    marker = {
        "version": 1,
        "fingerprint": fingerprint,
        "benchmark": benchmark,
        "scale": scale,
        "format": file_format,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": platform_name,
        "benchbox_version": benchbox.__version__,
        "tables": {
            table: {
                "location": uri,
                "row_count": row_counts[table],
                "metadata_location": metadata_locations.get(table),
                "files": sorted(relative_path for _, relative_path in tables[table]),
            }
            for table, uri in table_uris.items()
        },
    }
    with tempfile.TemporaryDirectory(prefix="benchbox-upload-") as directory:
        local_marker = Path(directory) / MARKER_FILENAME
        local_marker.write_text(json.dumps(marker, default=str), encoding="utf-8")
        target.upload_file(local_marker, marker_path)
    return table_uris


def _generation_entries(manifest_dir: Path | None) -> dict[Path, dict[str, Any]]:
    if manifest_dir is None:
        return {}
    try:
        manifest = load_manifest(manifest_dir / MANIFEST_FILENAME)
    except (OSError, ValueError):
        return {}
    entries: dict[Path, dict[str, Any]] = {}
    for table in manifest.get("tables", {}).values():
        groups = table.get("formats", {}).values() if isinstance(table, dict) else [table]
        for group in groups:
            for entry in group:
                entries[(manifest_dir / str(entry.get("path", ""))).resolve()] = entry
    return entries
