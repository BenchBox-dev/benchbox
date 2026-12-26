from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.schema import CORE_TABLES
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE

EXPORT_ENV = "BENCHBOX_TPCDI_WAREHOUSE_EXPORT"
MANIFEST_NAME = "manifest.json"


def export_directory() -> Path | None:
    value = os.environ.get(EXPORT_ENV, "").strip()
    return Path(value) if value else None


def _checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def export_warehouse(runtime: TPCDIRuntime, connection: Any, directory: Path | None = None) -> Path | None:
    directory = directory or export_directory()
    if directory is None:
        return None
    import pyarrow.parquet as parquet

    directory.mkdir(parents=True, exist_ok=True)
    tables: dict[str, dict[str, Any]] = {}
    for table in CORE_TABLES.values():
        name = table["name"]
        with step_timings.step(name), step_timings.timed("conversion"):
            arrow = runtime.hooks.export_arrow(connection, name)
            path = directory / f"{name}.parquet"
            parquet.write_table(arrow, path, compression=DEFAULT_OUTPUT_COMPRESSION_TYPE)
            tables[name] = {"rows": arrow.num_rows, "sha256": _checksum(path)}
    manifest = {"platform": runtime.profile.platform, "tables": tables}
    (directory / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    step_timings.write(directory)
    return directory
