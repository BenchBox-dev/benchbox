from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    DatagenBackendError,
    get_default_datagen_backend,
    manifest_backend_name,
    resolve_bound_backend,
    resolve_installed_package_version,
    validate_native_scale,
)

DELIMITED_EXTENSIONS: dict[str, str] = {"tpch": ".tbl", "tpcds": ".dat", "ssb": ".tbl", "tpch_skew": ".tbl"}

OBT_TABLE = "tpcds_sales_returns_obt"

PARQUET_WRITER_METADATA_KEY = b"benchbox.parquet_writer"
PARQUET_ROW_GROUP_ROWS = 122_880


@dataclass(frozen=True)
class NativeTableFile:
    path: Path
    rows: int
    size_bytes: int


@dataclass(frozen=True)
class NativeGeneration:
    version: str
    files: dict[str, NativeTableFile]


def load_benchbox_datagen() -> ModuleType:
    try:
        import benchbox_datagen
    except ImportError as exc:
        raise DatagenBackendError(
            "--datagen-backend native requires the benchbox-datagen package and a wheel for this platform "
            f"({exc}). Reinstall benchbox so that benchbox-datagen is installed, "
            "or pass --datagen-backend legacy."
        ) from exc
    return benchbox_datagen


def write_native_tables(
    benchmark: str,
    scale_factor: float,
    output_dir: Path,
    *,
    table_format: str = "tbl",
    compression: str | None = None,
    threads: int | None = None,
) -> NativeGeneration:
    benchmark_key = benchmark.strip().lower()
    validate_native_scale(benchmark_key, scale_factor)
    module = load_benchbox_datagen()
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = module.write_tables(
        benchmark_key,
        float(scale_factor),
        output_dir,
        format=table_format,
        compression=compression,
        threads=threads,
    )
    files: dict[str, NativeTableFile] = {}
    for stat in stats:
        path = Path(stat.path)
        if table_format == "tbl":
            target = path.with_suffix(DELIMITED_EXTENSIONS[benchmark_key])
            if target != path:
                path = path.replace(target)
        files[stat.table] = NativeTableFile(path=path, rows=stat.rows, size_bytes=stat.bytes)
    return NativeGeneration(version=str(module.__version__), files=files)


@dataclass(frozen=True)
class NativeObtGeneration:
    version: str
    files: list[NativeTableFile]
    manifest: Path


def write_native_obt(
    scale_factor: float,
    output_dir: Path,
    *,
    dimension_mode: str,
    channels: list[str],
    table_format: str,
    threads: int | None = None,
) -> NativeObtGeneration:
    validate_native_scale("tpcds_obt", scale_factor)
    module = load_benchbox_datagen()
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = module.write_source_files(
        "tpcds_obt",
        float(scale_factor),
        output_dir,
        threads,
        {"dimension_mode": dimension_mode, "channels": channels, "format": table_format},
    )
    manifest_path = next(Path(stat.path) for stat in stats if stat.table == f"{OBT_TABLE}_manifest")
    listed = json.loads(manifest_path.read_text(encoding="utf-8"))["output_files"]
    files = [
        NativeTableFile(path=output_dir / entry["file"], rows=int(entry["rows"]), size_bytes=int(entry["bytes"]))
        for entry in listed
    ]
    return NativeObtGeneration(version=str(module.__version__), files=files, manifest=manifest_path)


def read_parquet_writer(path: Path) -> str:
    import pyarrow.parquet as pq

    value = (pq.read_metadata(path).metadata or {}).get(PARQUET_WRITER_METADATA_KEY)
    if value is None:
        raise DatagenBackendError(f"{path} does not record its Parquet writer ({PARQUET_WRITER_METADATA_KEY.decode()})")
    return value.decode("utf-8")


class DatagenBackendBinding:
    datagen_binding: BoundDatagenBackend | None = None

    @property
    def uses_native_datagen(self) -> bool:
        return resolve_bound_backend(self).is_native


class NativeDatagenMixin(DatagenBackendBinding):
    def require_native_compatible_options(self) -> None:
        if self.should_use_compression():
            raise DatagenBackendError(
                "--datagen-backend native writes uncompressed delimited files; "
                "remove the compression setting or pass --datagen-backend legacy."
            )
        if getattr(self, "_data_organization_config", None) is not None:
            raise DatagenBackendError(
                "--datagen-backend native does not support data organization (sorting, partitioning, clustering); "
                "remove it or pass --datagen-backend legacy."
            )


_BINDING_COMPONENTS = (
    "data_generator",
    "query_manager",
    "tpch_generator",
    "_tpch_generator",
    "_data_generator",
    "_query_manager",
    "_param_generator",
)


def _instance_component(target: Any, name: str) -> Any:
    return getattr(target, "__dict__", {}).get(name)


def _apply_binding(target: Any, bound: BoundDatagenBackend, seen: set[int]) -> None:
    if target is None or id(target) in seen:
        return
    seen.add(id(target))
    target.datagen_binding = bound
    for name in _BINDING_COMPONENTS:
        _apply_binding(_instance_component(target, name), bound, seen)


def inherit_datagen_binding(child: Any, parent: Any) -> Any:
    bound = getattr(parent, "datagen_binding", None)
    if isinstance(bound, BoundDatagenBackend) and bound.name is not None:
        _apply_binding(child, bound, set())
    return child


def bind_datagen_backend(benchmark: Any, backend: str, version: str | None) -> None:
    implementation = benchmark.__dict__.get("_impl")
    if manifest_backend_name(backend) == NATIVE_BACKEND_NAME:
        for target in (benchmark, implementation):
            generator = _instance_component(target, "data_generator")
            check_options = getattr(generator, "require_native_compatible_options", None)
            if callable(check_options):
                check_options()
    bound = BoundDatagenBackend(backend, version)
    seen: set[int] = set()
    for target in (benchmark, implementation):
        _apply_binding(target, bound, seen)


DATA_ORGANIZATION_ENV = "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON"


def _environment_data_organization_in_effect() -> bool:
    return bool(os.getenv(DATA_ORGANIZATION_ENV))


def data_organization_in_effect(benchmark: Any) -> bool:
    generator = _instance_component(benchmark, "data_generator")
    components = (
        generator,
        _instance_component(generator, "tpch_generator"),
        _instance_component(benchmark, "_tpch_generator"),
        _instance_component(benchmark, "_data_generator"),
    )
    if any(getattr(component, "_data_organization_config", None) is not None for component in components):
        return True
    return _environment_data_organization_in_effect()


def bind_default_datagen_backend(benchmark: Any, benchmark_key: str, *, compression: bool | None = None) -> None:
    generator = _instance_component(benchmark, "data_generator")
    backend = get_default_datagen_backend(
        benchmark_key,
        scale_factor=getattr(benchmark, "scale_factor", None),
        data_organization=data_organization_in_effect(benchmark),
        compression=(
            compression
            if compression is not None
            else bool(getattr(generator, "should_use_compression", lambda: False)())
        ),
    )
    if backend != "native":
        return
    _apply_binding(
        benchmark,
        BoundDatagenBackend("native", resolve_installed_package_version(NATIVE_BACKEND_NAME), is_default=True),
        set(),
    )


__all__ = [
    "DatagenBackendBinding",
    "bind_datagen_backend",
    "bind_default_datagen_backend",
    "data_organization_in_effect",
    "inherit_datagen_binding",
    "DELIMITED_EXTENSIONS",
    "PARQUET_ROW_GROUP_ROWS",
    "PARQUET_WRITER_METADATA_KEY",
    "NativeDatagenMixin",
    "NativeGeneration",
    "NativeObtGeneration",
    "NativeTableFile",
    "load_benchbox_datagen",
    "read_parquet_writer",
    "write_native_obt",
    "write_native_tables",
]
