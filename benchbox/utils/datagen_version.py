from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, resolve_installed_package_version
from benchbox.utils.datagen_contract import (
    cache_staleness,
    evidence_class_for,
    is_verified_class,
    recorded_output_stamp,
    stamp_identity,
    stamp_is_verified,
    stamp_verified_at_scale,
)
from benchbox.utils.datagen_contract_registry import contract_benchmark, registry_benchmarks
from benchbox.utils.datagen_frozen_history import VERIFIED_BYTE_IDENTICAL_BACKENDS, VERIFIED_OBT_OUTPUT_SCALES

DATA_GENERATION_VERSION = 1

BENCHMARK_DATAGEN_VERSIONS: dict[str, int] = {"datavault": 2, "nyctaxi": 2, "vector_search": 2}

NATIVE_BENCHMARK_DATAGEN_VERSIONS: dict[str, int] = {
    "ssb": 2,
    "tpch_skew": 2,
    "h2odb": 2,
    "vector_search": 3,
    "coffeeshop": 2,
    "clickbench": 2,
    "joinorder_synthetic": 2,
    "amplab": 2,
    "tsbs_devops": 2,
    "nyctaxi": 3,
    "flightdata": 2,
}

BYTE_IDENTICAL_SOURCE_BENCHMARKS: Mapping[str, str] = MappingProxyType(
    {
        "tpchavoc": "tpch",
        "read_primitives": "tpch",
        "write_primitives": "tpch",
        "transaction_primitives": "tpch",
        "ai_primitives": "tpch",
        "datavault": "tpch",
    }
)

PARQUET_WRITER = "benchbox-pyarrow-streaming-v3"
PARTITIONED_PARQUET_WRITER = "benchbox-pyarrow-partitioned-v3"
_CURRENT_PARQUET_WRITERS = frozenset({PARQUET_WRITER, PARTITIONED_PARQUET_WRITER})
_RETIRED_PARQUET_WRITERS = frozenset(
    {
        "benchbox-legacy",
        "benchbox-streaming",
        "benchbox-duckdb-streaming",
        "benchbox-pyarrow-streaming",
        "benchbox-pyarrow-partitioned",
        "benchbox-pyarrow-streaming-v2",
        "benchbox-pyarrow-partitioned-v2",
    }
)
BENCHBOX_PARQUET_WRITERS = _CURRENT_PARQUET_WRITERS | _RETIRED_PARQUET_WRITERS

_BENCHMARK_SPECS_FILES: dict[str, tuple[str, ...]] = {
    "tpch": ("benchbox/core/tpch/generator_specs.yaml",),
    "tpch_skew": (
        "benchbox/core/tpch/generator_specs.yaml",
        "benchbox/core/tpch_skew/generator_specs.yaml",
    ),
    "tsbs_devops": ("benchbox/core/tsbs_devops/generator_specs.yaml",),
    "tsbs": ("benchbox/core/tsbs_devops/generator_specs.yaml",),
}

_GENERATOR_BINARIES: dict[str, str] = {
    "tpch": "dbgen",
    "tpchavoc": "dbgen",
    "tpch_skew": "dbgen",
    "read_primitives": "dbgen",
    "write_primitives": "dbgen",
    "transaction_primitives": "dbgen",
    "ai_primitives": "dbgen",
    "datavault": "dbgen",
    "tpcds": "dsdgen",
}

_DEFECTIVE_GENERATOR_BINARIES: dict[str, frozenset[str]] = {
    "dbgen": frozenset(
        {
            "1ef8282179910b38e517a9393ad8ab0df9f2b6575bbcab6455b38a6617475bc1",
            "1077578cf4d2bf6754f458d26a7ac95759e3ef1bb02e05d33d0ce17bc2fd8e06",
            "7f90ccc6fa0313067830b3f04318259a4c2ec182ded55143bbcec4791fdb7fc2",
            "e08b12a356314a3b305e583c6d4c5621423ec9df5d2ebea4267df3203ed5367a",
        }
    ),
}

_PACKAGE_ROOT = Path(__file__).resolve().parents[2]

_binary_digest_cache: dict[tuple[str, int, int], str] = {}


def _spec_files_for(benchmark: str | None) -> list[Path]:
    if not benchmark:
        return []
    return [_PACKAGE_ROOT / rel for rel in _BENCHMARK_SPECS_FILES.get(str(benchmark).lower(), ())]


def _generator_binary_name(benchmark: str | None) -> str | None:
    return _GENERATOR_BINARIES.get(str(benchmark).lower()) if benchmark else None


def generator_binary_digest(benchmark: str | None) -> str | None:
    binary_name = _generator_binary_name(benchmark)
    if binary_name is None:
        return None
    try:
        from benchbox.utils.tpc_compilation import get_tpc_compiler

        resolved = get_tpc_compiler(auto_compile=False).get_binary_path(binary_name)
        if resolved is None:
            return None
        path = Path(resolved)
        info = path.stat()
        key = (str(path), info.st_mtime_ns, info.st_size)
        digest = _binary_digest_cache.get(key)
        if digest is None:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            _binary_digest_cache[key] = digest
        return digest
    except Exception:
        return None


def _is_native_backend(backend: str | None) -> bool:
    return backend is not None and str(backend).strip().lower() in {"native", "benchbox-datagen"}


def get_benchmark_datagen_version(benchmark: str | None, backend: str | None = None) -> int:
    if not benchmark:
        return 1
    key = str(benchmark).lower()
    if _is_native_backend(backend) and key in NATIVE_BENCHMARK_DATAGEN_VERSIONS:
        return int(NATIVE_BENCHMARK_DATAGEN_VERSIONS[key])
    return int(BENCHMARK_DATAGEN_VERSIONS.get(key, 1))


_REFERENCE_EQUAL_BENCHMARKS = frozenset({"tpch", "tpcds", "tpcds_obt"})


def is_byte_identical_source_data(
    benchmark: str | None,
    *,
    backend_version: str | None = None,
    scale_factor: float | None = None,
    output_stamp: Mapping[str, Any] | None = None,
) -> bool:
    if not benchmark or scale_factor is None:
        return False
    if output_stamp is not None:
        key = contract_benchmark(benchmark)
        return key in _REFERENCE_EQUAL_BENCHMARKS and stamp_verified_at_scale(key, output_stamp, float(scale_factor))
    if not backend_version:
        return False
    if str(benchmark).lower() == "tpcds_obt":
        return float(scale_factor) in VERIFIED_OBT_OUTPUT_SCALES.get(str(backend_version).strip(), frozenset())
    source = BYTE_IDENTICAL_SOURCE_BENCHMARKS.get(str(benchmark).lower(), str(benchmark).lower())
    verified_scales = VERIFIED_BYTE_IDENTICAL_BACKENDS.get((source, str(backend_version).strip()))
    if not verified_scales:
        return False
    return float(scale_factor) in verified_scales


def is_current_output_byte_identical(benchmark: str | None, scale_factor: float | None) -> bool:
    key = contract_benchmark(benchmark)
    if key not in _REFERENCE_EQUAL_BENCHMARKS or scale_factor is None:
        return False
    return is_verified_class(
        evidence_class_for(key, float(scale_factor), resolve_installed_package_version(NATIVE_BACKEND_NAME))
    )


def is_benchbox_parquet_writer(parquet_writer: str | None) -> bool:
    if parquet_writer is None:
        return True
    parts = [part.strip().lower() for part in str(parquet_writer).split("+") if part.strip()]
    return bool(parts) and all(part in BENCHBOX_PARQUET_WRITERS for part in parts)


def is_byte_identical_backend_output(
    benchmark: str | None,
    *,
    backend_version: str | None = None,
    parquet_writer: str | None = None,
    scale_factor: float | None = None,
    output_stamp: Mapping[str, Any] | None = None,
) -> bool:
    if not is_benchbox_parquet_writer(parquet_writer):
        return False
    return is_byte_identical_source_data(
        benchmark,
        backend_version=backend_version,
        scale_factor=scale_factor,
        output_stamp=output_stamp,
    )


def compute_base_constants_hash(benchmark: str | None = None, backend: str | None = None) -> str:

    digest = hashlib.sha256(f"datagen-v{DATA_GENERATION_VERSION}".encode())
    benchmark_version = get_benchmark_datagen_version(benchmark, backend)
    if benchmark_version > 1:
        digest.update(f"benchmark-datagen-v{benchmark_version}".encode())
    for path in _spec_files_for(benchmark):
        try:
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            continue
    return digest.hexdigest()


def current_datagen_stamp(
    benchmark: str | None = None,
    *,
    backend: str | None = None,
    backend_version: str | None = None,
    output_stamp: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    stamp: dict[str, Any] = {
        "data_generation_version": DATA_GENERATION_VERSION,
        "base_constants_hash": compute_base_constants_hash(benchmark, backend),
    }
    benchmark_version = get_benchmark_datagen_version(benchmark, backend)
    if benchmark_version > 1:
        stamp["benchmark_datagen_version"] = benchmark_version
    if backend is not None:
        stamp["generator_backend"] = str(backend).lower()
    if backend_version is not None:
        stamp["generator_backend_version"] = str(backend_version)
    if output_stamp is not None:
        stamp.update(output_stamp)
    if backend is None or str(backend).lower() == "legacy":
        binary_digest = generator_binary_digest(benchmark)
        if binary_digest is not None:
            stamp["generator_binary_sha256"] = binary_digest
    return stamp


def _obt_identity_payload(
    *,
    scale_factor: float,
    dimension_mode: str,
    channels: Iterable[str],
    output_format: str,
    obt_schema_version: int,
    parquet_writer: str | None,
    parquet_row_group_size: int | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "benchmark": "tpcds_obt",
        "channels": sorted(str(channel).lower() for channel in channels),
        "data_generation_version": DATA_GENERATION_VERSION,
        "dimension_mode": str(dimension_mode).lower(),
        "obt_schema_version": int(obt_schema_version),
        "output_format": str(output_format).lower(),
        "scale_factor": float(scale_factor),
    }
    if parquet_writer is not None:
        payload["parquet_writer"] = str(parquet_writer)
    if parquet_row_group_size is not None:
        payload["parquet_row_group_size"] = int(parquet_row_group_size)
    return payload


def _hash_payload(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_obt_identity_hash_v1(
    *,
    scale_factor: float,
    dimension_mode: str,
    channels: Iterable[str],
    output_format: str,
    obt_schema_version: int,
    backend_version: str | None = None,
    parquet_writer: str | None = None,
    parquet_row_group_size: int | None = None,
) -> str:
    payload = _obt_identity_payload(
        scale_factor=scale_factor,
        dimension_mode=dimension_mode,
        channels=channels,
        output_format=output_format,
        obt_schema_version=obt_schema_version,
        parquet_writer=parquet_writer,
        parquet_row_group_size=parquet_row_group_size,
    )
    if not is_byte_identical_source_data("tpcds_obt", backend_version=backend_version, scale_factor=scale_factor):
        payload["generator_backend_version"] = None if backend_version is None else str(backend_version).strip()
    return _hash_payload(payload)


def compute_obt_identity_hash(
    *,
    scale_factor: float,
    dimension_mode: str,
    channels: Iterable[str],
    output_format: str,
    obt_schema_version: int,
    backend_version: str | None = None,
    parquet_writer: str | None = None,
    parquet_row_group_size: int | None = None,
    output_stamp: Mapping[str, Any] | None = None,
) -> str:
    if output_stamp is None:
        return compute_obt_identity_hash_v1(
            scale_factor=scale_factor,
            dimension_mode=dimension_mode,
            channels=channels,
            output_format=output_format,
            obt_schema_version=obt_schema_version,
            backend_version=backend_version,
            parquet_writer=parquet_writer,
            parquet_row_group_size=parquet_row_group_size,
        )
    payload = _obt_identity_payload(
        scale_factor=scale_factor,
        dimension_mode=dimension_mode,
        channels=channels,
        output_format=output_format,
        obt_schema_version=obt_schema_version,
        parquet_writer=parquet_writer,
        parquet_row_group_size=parquet_row_group_size,
    )
    payload["output_contract"] = stamp_identity(output_stamp)
    if not is_byte_identical_source_data("tpcds_obt", scale_factor=scale_factor, output_stamp=output_stamp):
        payload["generator_backend_version"] = None if backend_version is None else str(backend_version).strip()
    return _hash_payload(payload)


def _datagen_identity_payload(
    benchmark: str | None,
    configuration: Mapping[str, Any] | None,
    backend: str | None,
    parquet_writer: str | None,
    parquet_row_group_size: int | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "base_constants_hash": compute_base_constants_hash(benchmark, backend),
        "configuration": dict(configuration) if configuration is not None else None,
        "data_generation_version": DATA_GENERATION_VERSION,
    }
    benchmark_version = get_benchmark_datagen_version(benchmark, backend)
    if benchmark_version > 1:
        payload["benchmark_datagen_version"] = benchmark_version
    if parquet_writer is not None:
        payload["parquet_writer"] = str(parquet_writer)
    if parquet_row_group_size is not None:
        payload["parquet_row_group_size"] = int(parquet_row_group_size)
    return payload


def compute_datagen_identity_hash_v1(
    benchmark: str | None,
    configuration: Mapping[str, Any] | None = None,
    *,
    backend: str | None = None,
    backend_version: str | None = None,
    parquet_writer: str | None = None,
    parquet_row_group_size: int | None = None,
    scale_factor: float | None = None,
) -> str:
    payload = _datagen_identity_payload(benchmark, configuration, backend, parquet_writer, parquet_row_group_size)
    byte_identical = is_byte_identical_backend_output(
        benchmark,
        backend_version=backend_version,
        parquet_writer=parquet_writer,
        scale_factor=scale_factor,
    )
    if not byte_identical:
        if backend is not None and str(backend).lower() != "legacy":
            payload["generator_backend"] = str(backend).lower()
            if backend_version is not None:
                payload["generator_backend_version"] = str(backend_version)
        elif backend_version is not None:
            payload["generator_backend_version"] = str(backend_version)
    return _hash_payload(payload)


def compute_datagen_identity_hash(
    benchmark: str | None,
    configuration: Mapping[str, Any] | None = None,
    *,
    backend: str | None = None,
    backend_version: str | None = None,
    parquet_writer: str | None = None,
    parquet_row_group_size: int | None = None,
    scale_factor: float | None = None,
    output_stamp: Mapping[str, Any] | None = None,
) -> str:
    if output_stamp is None:
        return compute_datagen_identity_hash_v1(
            benchmark,
            configuration,
            backend=backend,
            backend_version=backend_version,
            parquet_writer=parquet_writer,
            parquet_row_group_size=parquet_row_group_size,
            scale_factor=scale_factor,
        )
    payload = _datagen_identity_payload(benchmark, configuration, backend, parquet_writer, parquet_row_group_size)
    byte_identical = is_byte_identical_backend_output(
        benchmark,
        parquet_writer=parquet_writer,
        scale_factor=scale_factor,
        output_stamp=output_stamp,
    )
    if not byte_identical:
        if backend is not None and str(backend).lower() != "legacy":
            payload["generator_backend"] = str(backend).lower()
        payload["output_contract"] = stamp_identity(output_stamp)
        if not stamp_is_verified(output_stamp) and backend_version is not None:
            payload["generator_backend_version"] = str(backend_version)
    return _hash_payload(payload)


def _backend_staleness(
    manifest: Mapping[str, Any],
    benchmark: str | None,
    *,
    expected_backend: str | None,
    expected_table_format: str | None = None,
) -> str | None:
    from benchbox.utils.datagen_backend import manifest_backend_name

    recorded_backend = manifest_backend_name(manifest.get("generator_backend") or "legacy")
    wanted_backend = manifest_backend_name(expected_backend if expected_backend is not None else "legacy")
    scale_factor_raw = manifest.get("scale_factor")
    scale_factor = (
        float(scale_factor_raw)
        if isinstance(scale_factor_raw, (int, float)) and not isinstance(scale_factor_raw, bool)
        else None
    )
    parquet_writer = manifest.get("parquet_writer")
    writer = str(parquet_writer) if parquet_writer is not None else None
    recorded_version = manifest.get("generator_backend_version")
    output_stamp = recorded_output_stamp(manifest)
    if (
        recorded_backend != wanted_backend
        and NATIVE_BACKEND_NAME in {recorded_backend, wanted_backend}
        and expected_table_format is not None
        and str(expected_table_format).strip().lower() == "parquet"
    ):
        return (
            f"cached dataset was generated with backend '{recorded_backend}'; "
            f"Parquet from backend '{wanted_backend}' needs data it generated"
        )
    if recorded_backend != wanted_backend:
        if recorded_backend == NATIVE_BACKEND_NAME:
            identical = is_byte_identical_backend_output(
                benchmark,
                backend_version=str(recorded_version) if recorded_version is not None else None,
                parquet_writer=writer,
                scale_factor=scale_factor,
                output_stamp=output_stamp,
            )
        else:
            identical = is_benchbox_parquet_writer(writer) and is_current_output_byte_identical(benchmark, scale_factor)
        if identical:
            return None
        return (
            f"cached dataset was generated with backend '{recorded_backend}', not requested backend '{wanted_backend}'"
        )
    if recorded_backend == NATIVE_BACKEND_NAME:
        return _native_cache_staleness(manifest, benchmark, scale_factor, writer, output_stamp)
    return None


def _native_cache_staleness(
    manifest: Mapping[str, Any],
    benchmark: str | None,
    scale_factor: float | None,
    parquet_writer: str | None,
    output_stamp: Mapping[str, Any] | None,
) -> str | None:
    key = contract_benchmark(benchmark)
    if key is None or key not in registry_benchmarks():
        return f"benchmark '{benchmark}' has no output contract to judge the cached dataset against"
    if output_stamp is None and is_byte_identical_backend_output(
        benchmark,
        backend_version=str(manifest.get("generator_backend_version") or ""),
        parquet_writer=parquet_writer,
        scale_factor=scale_factor,
    ):
        if is_current_output_byte_identical(benchmark, scale_factor):
            return None
    return cache_staleness(
        key,
        manifest,
        scale=scale_factor,
        release=resolve_installed_package_version(NATIVE_BACKEND_NAME),
    )


def native_parquet_identity(
    manifest: Mapping[str, Any],
    *,
    parquet_writer: str,
    parquet_row_group_size: int | None,
    table_layouts: Mapping[str, Any] | None,
) -> str:
    configuration: dict[str, Any] | None = None
    raw_skew = manifest.get("skew_configuration")
    native_seed = manifest.get("native_seed")
    native_configuration = manifest.get("data_generation_configuration")
    if isinstance(raw_skew, Mapping):
        configuration = dict(raw_skew)
    elif isinstance(native_configuration, Mapping):
        configuration = dict(native_configuration)
    elif native_seed is not None:
        configuration = {"seed": native_seed}
    layout = manifest.get("data_organization")
    if layout or table_layouts:
        native_options = manifest.get("native_options")
        configuration = {
            **(configuration or {}),
            **({"options": native_options} if native_options else {}),
            **({"data_organization": layout} if layout else {}),
            "parquet_table_layouts": table_layouts,
        }
    backend = manifest.get("generator_backend")
    backend_version = manifest.get("generator_backend_version")
    return compute_datagen_identity_hash(
        manifest.get("benchmark"),
        configuration,
        backend=str(backend) if backend is not None else None,
        backend_version=str(backend_version) if backend_version is not None else None,
        parquet_writer=parquet_writer,
        parquet_row_group_size=parquet_row_group_size,
        scale_factor=manifest.get("scale_factor"),
        output_stamp=recorded_output_stamp(manifest),
    )


def native_source_staleness(manifest: Mapping[str, Any]) -> str | None:
    scale_raw = manifest.get("scale_factor")
    scale_factor = float(scale_raw) if isinstance(scale_raw, (int, float)) and not isinstance(scale_raw, bool) else None
    writer = manifest.get("parquet_writer")
    return _native_cache_staleness(
        manifest,
        manifest.get("benchmark"),
        scale_factor,
        str(writer) if writer is not None else None,
        recorded_output_stamp(manifest),
    )


def _manifest_has_parquet(manifest: Mapping[str, Any]) -> bool:
    for key in ("formats", "format_preference"):
        values = manifest.get(key)
        if isinstance(values, (list, tuple)) and any(str(v).lower() == "parquet" for v in values):
            return True
    tables = manifest.get("tables")
    if isinstance(tables, Mapping):
        for table_entry in tables.values():
            if not isinstance(table_entry, Mapping):
                continue
            table_formats = table_entry.get("formats")
            if isinstance(table_formats, Mapping) and "parquet" in table_formats:
                return True
    return False


def _parquet_layout_staleness(manifest: Mapping[str, Any], *, expected_table_format: str | None) -> str | None:
    if expected_table_format is None or str(expected_table_format).strip().lower() != "parquet":
        return None
    if not _manifest_has_parquet(manifest):
        return None
    parquet_writer = manifest.get("parquet_writer")
    parquet_rg = manifest.get("parquet_row_group_size")
    table_layouts = manifest.get("parquet_table_layouts")
    if (
        not isinstance(parquet_writer, str)
        or not parquet_writer.strip()
        or (
            (not isinstance(parquet_rg, int) or isinstance(parquet_rg, bool))
            and not (
                isinstance(table_layouts, Mapping)
                and table_layouts
                and all(
                    isinstance(layout, Mapping) and type(layout.get("row_group_size")) is int
                    for layout in table_layouts.values()
                )
            )
        )
    ):
        return (
            "cached Parquet files predate streaming row-group layout stamping; "
            "regenerating with the current Parquet layout"
        )
    writer = parquet_writer.strip().lower()
    if _RETIRED_PARQUET_WRITERS.intersection(writer.split("+")):
        return f"cached Parquet files were written by {writer}; regenerating with the current Parquet writer"
    return None


def manifest_datagen_is_current(
    manifest: Mapping[str, Any] | None,
    benchmark: str | None = None,
    *,
    expected_backend: str | None = None,
    expected_table_format: str | None = None,
) -> bool:
    return (
        describe_datagen_staleness(
            manifest,
            benchmark=benchmark,
            expected_backend=expected_backend,
            expected_table_format=expected_table_format,
        )
        is None
    )


def manifest_backend_is_current(
    manifest: Mapping[str, Any] | None,
    benchmark: str | None = None,
    *,
    expected_backend: str | None = None,
) -> bool:
    return (
        _backend_staleness(
            manifest or {},
            benchmark,
            expected_backend=expected_backend,
        )
        is None
    )


def _generator_binary_staleness(manifest: Mapping[str, Any], benchmark: str | None) -> str | None:
    binary_name = _generator_binary_name(benchmark)
    if binary_name is None:
        return None
    recorded_backend = str(manifest.get("generator_backend") or "legacy").lower()
    if recorded_backend != "legacy":
        recorded_version = manifest.get("generator_backend_version")
        if not isinstance(recorded_version, str) or not recorded_version.strip():
            return (
                f"this dataset uses backend '{recorded_backend}' without recording generator_backend_version; "
                "it regenerates once to establish provenance"
            )
        return None
    recorded = manifest.get("generator_binary_sha256")
    if not isinstance(recorded, str) or not recorded:
        return (
            f"this dataset does not record which {binary_name} binary wrote it; "
            "it regenerates once to establish provenance"
        )
    if recorded in _DEFECTIVE_GENERATOR_BINARIES.get(binary_name, frozenset()):
        return f"this dataset was written by a known-defective {binary_name} build"
    return None


def describe_datagen_staleness(
    manifest: Mapping[str, Any] | None,
    benchmark: str | None = None,
    *,
    expected_backend: str | None = None,
    expected_table_format: str | None = None,
) -> str | None:

    if not isinstance(manifest, Mapping):
        return "datagen manifest is missing or unreadable"
    if manifest.get("data_generation_version") != DATA_GENERATION_VERSION:
        if "data_generation_version" not in manifest:
            return (
                "this dataset predates version stamping and is treated as stale; "
                "it regenerates once to establish provenance"
            )
        return (
            f"datagen version {manifest.get('data_generation_version')!r} "
            f"does not match current version {DATA_GENERATION_VERSION}"
        )
    name = benchmark if benchmark is not None else manifest.get("benchmark")
    recorded_backend = manifest.get("generator_backend")
    expected_benchmark_version = get_benchmark_datagen_version(name, recorded_backend)
    recorded_benchmark_version = manifest.get("benchmark_datagen_version", 1)
    if recorded_benchmark_version != expected_benchmark_version:
        return (
            f"benchmark '{name}' datagen version {recorded_benchmark_version!r} "
            f"does not match current version {expected_benchmark_version}"
        )
    if manifest.get("base_constants_hash") != compute_base_constants_hash(name, recorded_backend):
        return "datagen base constants changed since this data was generated"
    binary_reason = _generator_binary_staleness(manifest, name)
    if binary_reason is not None:
        return binary_reason
    backend_reason = _backend_staleness(
        manifest,
        name,
        expected_backend=expected_backend,
        expected_table_format=expected_table_format,
    )
    if backend_reason is not None:
        return backend_reason
    return _parquet_layout_staleness(manifest, expected_table_format=expected_table_format)


_DELIMITED_FORMATS: frozenset[str] = frozenset({"tbl", "csv", "dat"})


def _manifest_is_parquet_only(manifest: Mapping[str, Any]) -> bool:
    formats = manifest.get("formats")
    if isinstance(formats, (list, tuple)) and formats:
        normalized = {str(fmt).strip().lower() for fmt in formats if str(fmt).strip()}
        if normalized:
            return "parquet" in normalized and not bool(normalized & _DELIMITED_FORMATS)
    tables = manifest.get("tables")
    if isinstance(tables, Mapping) and tables:
        found: set[str] = set()
        for table_entry in tables.values():
            if not isinstance(table_entry, Mapping):
                continue
            table_formats = table_entry.get("formats")
            if isinstance(table_formats, Mapping):
                found.update(str(k).strip().lower() for k in table_formats)
        if found:
            return "parquet" in found and not bool(found & _DELIMITED_FORMATS)
    return False


def resolve_manifest_datagen_hash(
    manifest: Mapping[str, Any],
    *,
    table_format: str | None = None,
) -> str | None:
    benchmark = manifest.get("benchmark")
    backend = manifest.get("generator_backend")
    backend_version = manifest.get("generator_backend_version")
    parquet_writer = manifest.get("parquet_writer")
    parquet_row_group_raw = manifest.get("parquet_row_group_size")
    parquet_row_group_size = (
        int(parquet_row_group_raw)
        if isinstance(parquet_row_group_raw, int) and not isinstance(parquet_row_group_raw, bool)
        else None
    )
    benchmark_version = manifest.get("benchmark_datagen_version", 1)
    output_stamp = recorded_output_stamp(manifest)
    scale_raw = manifest.get("scale_factor")
    scale_factor = float(scale_raw) if isinstance(scale_raw, (int, float)) and not isinstance(scale_raw, bool) else None
    configuration_raw = manifest.get("skew_configuration")
    native_seed = manifest.get("native_seed")
    configuration = (
        configuration_raw
        if isinstance(configuration_raw, Mapping)
        else ({"seed": native_seed} if native_seed is not None else None)
    )

    use_parquet_identity = (table_format is not None and str(table_format).strip().lower() == "parquet") or (
        table_format is None and _manifest_is_parquet_only(manifest)
    )
    if use_parquet_identity:
        parquet_identity_hash = manifest.get("parquet_data_generation_identity_hash")
        if isinstance(parquet_identity_hash, str) and parquet_identity_hash:
            return parquet_identity_hash
        if parquet_writer is not None or parquet_row_group_size is not None:
            return compute_datagen_identity_hash(
                benchmark,
                configuration,
                backend=str(backend) if backend is not None else None,
                backend_version=str(backend_version) if backend_version is not None else None,
                parquet_writer=str(parquet_writer) if parquet_writer is not None else None,
                parquet_row_group_size=parquet_row_group_size,
                scale_factor=scale_factor,
                output_stamp=output_stamp,
            )

    identity_hash = manifest.get("data_generation_identity_hash")
    if isinstance(identity_hash, str) and identity_hash:
        return identity_hash
    source_byte_identical = is_byte_identical_source_data(
        benchmark,
        backend_version=str(backend_version) if backend_version is not None else None,
        scale_factor=scale_factor,
        output_stamp=output_stamp,
    )
    if (backend is not None and str(backend).lower() != "legacy" and not source_byte_identical) or (
        isinstance(benchmark_version, int) and not isinstance(benchmark_version, bool) and benchmark_version > 1
    ):
        return compute_datagen_identity_hash(
            benchmark,
            configuration,
            backend=str(backend) if backend is not None else None,
            backend_version=str(backend_version) if backend_version is not None else None,
            scale_factor=scale_factor,
            output_stamp=output_stamp,
        )
    base_hash = manifest.get("base_constants_hash")
    return base_hash if isinstance(base_hash, str) else None
