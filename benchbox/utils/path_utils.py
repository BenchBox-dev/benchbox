# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from benchbox.core.runtime_paths import (
    default_benchmark_runs_root as _default_benchmark_runs_root,
    resolve_benchmark_runs_root,
)
from benchbox.utils.scale_factor import format_scale_factor

DATASET_FORMAT_MARKER = "__format_"
DATASET_LAYOUT_SUFFIX = "_layout"
_DATASET_FOLDER_NAME = re.compile(r"_sf\d+(__backend_[\w-]+)?$")


def get_default_data_directory() -> Path:

    value = os.environ.get("BENCHBOX_DATA_DIR")
    if value:
        return Path(value)

    return Path.cwd() / "data"


def find_work_tree_root(start: Path | None = None) -> Path | None:

    origin = Path.cwd() if start is None else Path(start).resolve()
    for candidate in (origin, *origin.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def default_benchmark_runs_root(start: Path | None = None) -> Path:

    return _default_benchmark_runs_root(start)


def resolve_benchmark_runs_dir() -> Path:

    return resolve_benchmark_runs_root(env=os.environ)


def get_benchmark_runs_datagen_path(
    benchmark_name: str,
    scale_factor: float,
    base_dir: str | Path | None = None,
) -> Path:

    base = Path(base_dir) if base_dir is not None else resolve_benchmark_runs_dir() / "datagen"
    sf_fragment = format_scale_factor(scale_factor)
    return base / f"{benchmark_name}_{sf_fragment}"


def dataset_format_path(path: Any, table_format: str | None, *, inside_other_folders: bool = False) -> Any:
    from benchbox.utils.cloud_storage import CloudStagingPath, DatabricksPath

    name = path.name
    suffix = f"{DATASET_FORMAT_MARKER}{table_format.strip().lower()}" if table_format else ""
    _, scheme, location = str(path).partition("://")
    base, marker, _ = name.partition(DATASET_FORMAT_MARKER)
    local = Path(path) if isinstance(path, (DatabricksPath, CloudStagingPath)) else path
    if (
        name in ("", "..")
        or (scheme and "/" not in location.rstrip("/"))
        or (inside_other_folders and not marker and not _DATASET_FOLDER_NAME.search(name))
    ):
        if not suffix:
            return path
        target = local / suffix
    elif marker and not base:
        target = local.parent / suffix if suffix else local.parent
    elif f"{base}{suffix}" == name:
        return path
    else:
        target = local.with_name(f"{base}{suffix}")
    if isinstance(path, DatabricksPath):
        return DatabricksPath(target, path.dbfs_target)
    if isinstance(path, CloudStagingPath):
        return CloudStagingPath(target, path.cloud_target)
    return target


def dataset_path_format(path: Any) -> str | None:
    return path.name.partition(DATASET_FORMAT_MARKER)[2] or None


def dataset_format_refusal(path: Any, stored: str, flag: str) -> str:
    if stored.endswith(DATASET_LAYOUT_SUFFIX):
        return (
            f"{path} holds a {stored.removesuffix(DATASET_LAYOUT_SUFFIX)} file layout: "
            "repeat the layout options that wrote it, or choose another --output"
        )
    return f"{path} holds {stored} data: pass {flag} {stored} to use it"


def get_benchmark_runs_databases_path(
    benchmark_name: str,
    scale_factor: float,
    base_dir: str | Path | None = None,
) -> Path:

    base = Path(base_dir) if base_dir is not None else resolve_benchmark_runs_dir() / "databases"
    sf_fragment = format_scale_factor(scale_factor)
    return base / f"{benchmark_name}_{sf_fragment}"


def get_benchmark_runs_dataframe_path(base_dir: str | Path | None = None) -> Path:

    if base_dir is not None:
        return Path(base_dir)
    return resolve_benchmark_runs_dir() / "datagen"


def get_results_path(benchmark_name: str, timestamp: str, base_dir: str | Path | None = None) -> Path:

    base_dir = get_default_data_directory() if base_dir is None else Path(base_dir)

    results_dir = base_dir / "results" / f"{benchmark_name}_{timestamp}"
    return results_dir


def ensure_directory(path: str | Path) -> Path:

    path_obj = Path(path)
    path_obj.mkdir(parents=True, exist_ok=True)
    return path_obj
