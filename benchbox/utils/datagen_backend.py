from __future__ import annotations

import importlib.metadata
import importlib.util
import platform
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

NATIVE_BACKEND_NAME: Literal["benchbox-datagen"] = "benchbox-datagen"

NATIVE_MAX_VECTOR_DIMENSIONS = 65_536

DatagenBackend = Literal["legacy", "native"]

VALID_DATAGEN_BACKENDS: tuple[DatagenBackend, ...] = ("legacy", "native")


class DatagenBackendError(ValueError):
    pass


@dataclass(frozen=True)
class NativeBackendSpec:
    benchmark: str
    mechanism: Literal["benchbox-datagen"]
    implemented: bool = False
    required_module: str | None = None
    required_package: str | None = None
    min_scale_factor: float | None = None
    wheel_platforms: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class DatagenBackendSelection:
    benchmark: str
    backend: DatagenBackend
    source: Literal["default", "explicit"]
    mechanism: str | None = None
    backend_version: str | None = None


PARQUET_CODECS: tuple[str, ...] = ("snappy", "gzip", "zstd", "none")
DEFAULT_PARQUET_CODEC = "snappy"


@dataclass(frozen=True)
class BoundDatagenBackend:
    name: str | None = None
    version: str | None = None
    is_default: bool = False
    table_format: str | None = None
    parquet_codec: str | None = None

    @property
    def is_native(self) -> bool:
        return manifest_backend_name(self.name) == NATIVE_BACKEND_NAME

    @property
    def writes_parquet(self) -> bool:
        return self.is_native and self.table_format == "parquet"


TPCH_DERIVED_BENCHMARKS: tuple[str, ...] = (
    "tpchavoc",
    "read_primitives",
    "write_primitives",
    "transaction_primitives",
    "datavault",
    "ai_primitives",
)

TPCDS_DERIVED_BENCHMARKS: tuple[str, ...] = ("tpcds_obt",)

NATIVE_ONLY_BENCHMARKS: frozenset[str] = frozenset({"tpcds_obt", "tpcdi", "vector_search"})

LAST_RELEASE_WITH_SOURCE_BUILD = "0.5.1"
LAST_RELEASE_WITH_PYTHON_TPCDI = "0.5.1"
LAST_RELEASE_WITH_LEGACY_VECTOR_SEARCH = "0.5.1"

_NATIVE_ONLY_REMOVALS: Mapping[str, str] = MappingProxyType(
    {
        "tpcds_obt": f"the dsdgen and DuckDB build was removed after BenchBox {LAST_RELEASE_WITH_SOURCE_BUILD}",
        "tpcdi": f"the built-in Python TPC-DI generator was removed after BenchBox {LAST_RELEASE_WITH_PYTHON_TPCDI}",
        "vector_search": (
            f"the NumPy vector generator was removed after BenchBox {LAST_RELEASE_WITH_LEGACY_VECTOR_SEARCH}"
        ),
    }
)

_GENERATION_ORDER_ONLY_BENCHMARKS = frozenset({"tpcds_obt"})

NATIVE_SYNTHETIC_BENCHMARKS: tuple[str, ...] = (
    "coffeeshop",
    "clickbench",
    "joinorder_synthetic",
    "amplab",
    "tsbs_devops",
)

NATIVE_SOURCE_BENCHMARKS: tuple[str, ...] = ("nyctaxi", "flightdata")

STAGED_FROM_TPCH_BENCHMARKS: frozenset[str] = frozenset({"write_primitives", "transaction_primitives", "datavault"})

DIRECT_PARQUET_BENCHMARKS: frozenset[str] = frozenset(
    {
        "tpch",
        "tpcds",
        "ssb",
        "tpch_skew",
        "h2odb",
        "vector_search",
        "tpchavoc",
        "read_primitives",
        "ai_primitives",
        *STAGED_FROM_TPCH_BENCHMARKS,
        *NATIVE_SYNTHETIC_BENCHMARKS,
        *NATIVE_SOURCE_BENCHMARKS,
    }
)

FLIGHTDATA_SYNTHETIC_BELOW_SCALE_FACTOR = 0.1

NATIVE_DEFAULT_BELOW_SCALE_FACTOR: Mapping[str, float] = MappingProxyType(
    {"flightdata": FLIGHTDATA_SYNTHETIC_BELOW_SCALE_FACTOR}
)

DEFAULT_DATAGEN_BACKENDS: Mapping[str, DatagenBackend] = MappingProxyType(
    {
        "tpch": "native",
        "tpcds": "native",
        "tpcdi": "native",
        "ssb": "native",
        "tpch_skew": "native",
        "h2odb": "native",
        "vector_search": "native",
        "flightdata": "native",
        **dict.fromkeys(NATIVE_SYNTHETIC_BENCHMARKS, "native"),
        **dict.fromkeys(TPCH_DERIVED_BENCHMARKS, "native"),
        **dict.fromkeys(TPCDS_DERIVED_BENCHMARKS, "native"),
    }
)

_NATIVE_ORGANIZATION_UNSUPPORTED_BENCHMARKS = frozenset({"tpcdi"})


def _organization_error(benchmark: str) -> DatagenBackendError:
    return DatagenBackendError(
        f"benchbox-datagen does not support data organization for {benchmark} (sorting, partitioning, "
        f"clustering); remove the organization options to generate plain {benchmark} data."
    )


def require_native_organization_support(benchmark: str) -> None:
    if benchmark in _NATIVE_ORGANIZATION_UNSUPPORTED_BENCHMARKS:
        raise _organization_error(benchmark)


def require_native_benchmark_options(benchmark: str, options: Mapping[str, Any] | None) -> None:
    if benchmark != "vector_search" or not options or "dimensions" not in options:
        return
    dimensions = options["dimensions"]
    if type(dimensions) is not int or not 1 <= dimensions <= NATIVE_MAX_VECTOR_DIMENSIONS:
        raise DatagenBackendError(
            f"Vector Search supports 1 to {NATIVE_MAX_VECTOR_DIMENSIONS:,} dimensions, got {dimensions}; "
            "set the width with --benchmark-option dimensions=N."
        )


NATIVE_WHEEL_PLATFORMS: frozenset[tuple[str, str]] = frozenset(
    {
        ("darwin", "arm64"),
        ("darwin", "x86_64"),
        ("linux", "x86_64"),
        ("linux", "aarch64"),
        ("windows", "amd64"),
        ("windows", "arm64"),
    }
)

_TPCH_SPEC = NativeBackendSpec(
    benchmark="tpch",
    mechanism=NATIVE_BACKEND_NAME,
    implemented=True,
    required_module="benchbox_datagen",
    required_package="benchbox-datagen",
    wheel_platforms=NATIVE_WHEEL_PLATFORMS,
)

_TPCDS_SPEC = NativeBackendSpec(
    benchmark="tpcds",
    mechanism=NATIVE_BACKEND_NAME,
    implemented=True,
    required_module="benchbox_datagen",
    required_package="benchbox-datagen",
    min_scale_factor=0.009,
    wheel_platforms=NATIVE_WHEEL_PLATFORMS,
)

_TPCDI_SPEC = replace(_TPCH_SPEC, benchmark="tpcdi")

NATIVE_BACKEND_SPECS: Mapping[str, NativeBackendSpec] = MappingProxyType(
    {
        "tpch": _TPCH_SPEC,
        "tpcds": _TPCDS_SPEC,
        "tpcdi": _TPCDI_SPEC,
        **{name: replace(_TPCH_SPEC, benchmark=name) for name in TPCH_DERIVED_BENCHMARKS},
        **{name: replace(_TPCDS_SPEC, benchmark=name) for name in TPCDS_DERIVED_BENCHMARKS},
        "ssb": replace(_TPCH_SPEC, benchmark="ssb"),
        "tpch_skew": replace(_TPCH_SPEC, benchmark="tpch_skew"),
        "h2odb": replace(_TPCH_SPEC, benchmark="h2odb"),
        "vector_search": replace(_TPCH_SPEC, benchmark="vector_search"),
        **{name: replace(_TPCH_SPEC, benchmark=name) for name in NATIVE_SYNTHETIC_BENCHMARKS},
        **{name: replace(_TPCH_SPEC, benchmark=name) for name in NATIVE_SOURCE_BENCHMARKS},
    }
)


def normalize_datagen_backend(value: str) -> DatagenBackend:
    normalized = str(value).strip().lower()
    if normalized == "auto":
        raise DatagenBackendError(
            "Invalid --datagen-backend value 'auto': 'auto' mode is not supported. "
            "Choose 'legacy' or 'native', or omit the flag to use the benchmark default."
        )
    if normalized == "legacy":
        return "legacy"
    if normalized == "native":
        return "native"
    allowed = ", ".join(VALID_DATAGEN_BACKENDS)
    raise DatagenBackendError(f"Invalid --datagen-backend value {value!r}. Must be one of: {allowed}.")


def get_default_datagen_backend(
    benchmark: str | None,
    *,
    scale_factor: float | None = None,
    platform_system: str | None = None,
    platform_machine: str | None = None,
    platform_libc: tuple[str, str] | None = None,
) -> DatagenBackend:
    if not benchmark:
        return "legacy"
    key = str(benchmark).strip().lower()
    if key in NATIVE_ONLY_BENCHMARKS:
        return "native"
    if DEFAULT_DATAGEN_BACKENDS.get(key, "legacy") != "native":
        return "legacy"
    spec = NATIVE_BACKEND_SPECS.get(key)
    if spec is None:
        return "legacy"
    below = NATIVE_DEFAULT_BELOW_SCALE_FACTOR.get(key)
    if below is not None and (scale_factor is None or float(scale_factor) >= below):
        return "legacy"
    if not native_wheel_available(spec, platform_system=platform_system, platform_machine=platform_machine):
        return "legacy"
    if platform_libc is None and platform_system is None:
        platform_libc = platform.libc_ver()
    if platform_libc is not None and _glibc_older_than_wheel_baseline(
        platform_system or platform.system(), platform_libc
    ):
        return "legacy"
    if scale_factor is not None and spec.min_scale_factor is not None and float(scale_factor) < spec.min_scale_factor:
        return "legacy"
    return "native"


def resolve_effective_backend(
    backend: str | None, benchmark: str, *, scale_factor: float | None = None
) -> DatagenBackend:
    if backend is not None:
        return "native" if manifest_backend_name(backend) == NATIVE_BACKEND_NAME else "legacy"
    return get_default_datagen_backend(benchmark, scale_factor=scale_factor)


def reject_legacy_backend_request(benchmark: str, requested: str | None) -> None:
    key = str(benchmark).strip().lower()
    if manifest_backend_name(requested) == "legacy":
        raise DatagenBackendError(
            f"Benchmark '{key}' is generated by benchbox-datagen only: {_NATIVE_ONLY_REMOVALS[key]}. "
            "Omit --datagen-backend or pass --datagen-backend native."
        )


def require_native_only_backend(
    benchmark: str,
    *,
    requested: str | None = None,
    scale_factor: float | None = None,
    data_organization: bool = False,
    platform_system: str | None = None,
    platform_machine: str | None = None,
    platform_libc: tuple[str, str] | None = None,
    extra_checker: Callable[[str], bool] | None = None,
) -> None:
    key = str(benchmark).strip().lower()
    spec = NATIVE_BACKEND_SPECS[key]
    reject_legacy_backend_request(key, requested)
    if data_organization:
        require_native_organization_support(key)
    if data_organization and key in _GENERATION_ORDER_ONLY_BENCHMARKS:
        raise DatagenBackendError(
            f"Benchmark '{key}' does not support data organization (sorting, partitioning, clustering): "
            "benchbox-datagen writes the table in generation order. Remove the data organization settings."
        )
    if scale_factor is not None and spec.min_scale_factor is not None and float(scale_factor) < spec.min_scale_factor:
        raise DatagenBackendError(
            f"Benchmark '{key}' requires scale_factor >= {spec.min_scale_factor:g} (got {float(scale_factor):g}); "
            "benchbox-datagen does not generate smaller TPC-DS scales."
        )
    platform_key = _current_platform_key(platform_system, platform_machine)
    wheel_hint = (
        f"Benchmark '{key}' needs the benchbox-datagen native wheel, which is published for CPython on macOS, "
        "Windows, glibc 2.28+ Linux and musl 1.2+ Linux"
    )
    if not native_wheel_available(spec, platform_system=platform_system, platform_machine=platform_machine):
        raise DatagenBackendError(
            f"{wheel_hint}; it is not available for {platform_key[0]} {platform_key[1]} "
            f"{platform.python_implementation()}. Run on a supported platform."
        )
    if platform_libc is None and platform_system is None:
        platform_libc = platform.libc_ver()
    if platform_libc is not None and _glibc_older_than_wheel_baseline(
        platform_system or platform.system(), platform_libc
    ):
        raise DatagenBackendError(
            f"{wheel_hint}; this host has glibc {platform_libc[1]}, older than 2.28. Run on a newer distribution."
        )
    if spec.required_module and not is_native_module_available(
        spec.required_module, package_name=spec.required_package, extra_checker=extra_checker
    ):
        raise DatagenBackendError(
            f"Benchmark '{key}' requires the '{spec.required_package}' package (module '{spec.required_module}' "
            f"was not found in this Python environment). Reinstall benchbox so that '{spec.required_package}' "
            "is installed."
        )


MANYLINUX_WHEEL_GLIBC: tuple[int, int] = (2, 28)


def _glibc_older_than_wheel_baseline(system: str, libc: tuple[str, str]) -> bool:
    name, version = libc
    if system.lower() != "linux" or name != "glibc":
        return False
    try:
        major, minor = (int(part) for part in version.split(".")[:2])
    except ValueError:
        return False
    return (major, minor) < MANYLINUX_WHEEL_GLIBC


def native_wheel_available(
    spec: NativeBackendSpec,
    *,
    platform_system: str | None = None,
    platform_machine: str | None = None,
) -> bool:
    if platform.python_implementation() != "CPython":
        return False
    return _current_platform_key(platform_system, platform_machine) in spec.wheel_platforms


def manifest_backend_name(backend: str | None) -> str | None:
    if backend is None:
        return None
    normalized = str(backend).strip().lower()
    return NATIVE_BACKEND_NAME if normalized == "native" else normalized


def backend_omits_dbgen_version(backend: str | None) -> bool:
    return manifest_backend_name(backend) == NATIVE_BACKEND_NAME


def resolve_bound_backend(target: Any = None, options: Mapping[str, Any] | None = None) -> BoundDatagenBackend:
    bound = getattr(target, "datagen_binding", None)
    if isinstance(bound, BoundDatagenBackend) and bound.name is not None:
        return bound
    option_values = options or {}
    name = option_values.get("datagen_backend")
    if name is None:
        return BoundDatagenBackend()
    return BoundDatagenBackend(str(name), option_values.get("datagen_backend_version"))


def resolve_installed_package_version(package_name: str) -> str | None:
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def required_datagen_range() -> str:
    from packaging.requirements import Requirement

    for line in importlib.metadata.requires("benchbox") or ():
        requirement = Requirement(line)
        if requirement.name == NATIVE_BACKEND_NAME:
            return str(requirement.specifier)
    raise LookupError(f"benchbox does not require {NATIVE_BACKEND_NAME}")


def is_native_module_available(
    module: str,
    *,
    package_name: str | None = None,
    extra_checker: Callable[[str], bool] | None = None,
) -> bool:
    if extra_checker is not None:
        return bool(extra_checker(module))
    if importlib.util.find_spec(module) is None:
        return False
    if package_name is not None and resolve_installed_package_version(package_name) is None:
        return False
    return True


def _current_platform_key(
    platform_system: str | None,
    platform_machine: str | None,
) -> tuple[str, str]:
    system_name = (platform_system if platform_system is not None else platform.system()).strip().lower()
    machine_name = (platform_machine if platform_machine is not None else platform.machine()).strip().lower()
    return system_name, machine_name


def validate_native_scale(benchmark_key: str, scale_factor: float | None) -> NativeBackendSpec:
    spec = NATIVE_BACKEND_SPECS.get(benchmark_key)
    if spec is None:
        raise DatagenBackendError(
            f"Benchmark '{benchmark_key}' does not support --datagen-backend native. "
            "Omit --datagen-backend or pass --datagen-backend legacy."
        )
    if scale_factor is None:
        return spec
    sf = float(scale_factor)
    if spec.min_scale_factor is not None and sf < spec.min_scale_factor:
        raise DatagenBackendError(
            f"Benchmark '{benchmark_key}' with --datagen-backend native requires "
            f"scale_factor >= {spec.min_scale_factor:g} (got {sf:g}). "
            "Use --datagen-backend legacy."
        )
    return spec


def _validate_native_request(
    benchmark_key: str,
    *,
    scale_factor: float | None,
    platform_system: str | None,
    platform_machine: str | None,
    extra_checker: Callable[[str], bool] | None,
    version_resolver: Callable[[str], str | None] | None,
) -> tuple[NativeBackendSpec, str | None]:
    spec = validate_native_scale(benchmark_key, scale_factor)

    platform_key = _current_platform_key(platform_system, platform_machine)
    if not native_wheel_available(spec, platform_system=platform_system, platform_machine=platform_machine):
        raise DatagenBackendError(
            f"Benchmark '{benchmark_key}' with --datagen-backend native is not supported on "
            f"{platform_key[0]} {platform_key[1]} {platform.python_implementation()} (no published native wheel). "
            "Use --datagen-backend legacy on this platform."
        )

    if not spec.implemented:
        raise DatagenBackendError(
            f"Native data generation adapter for '{benchmark_key}' is not enabled in this build yet. "
            "Use --datagen-backend legacy."
        )

    if spec.required_module and not is_native_module_available(
        spec.required_module,
        package_name=spec.required_package,
        extra_checker=extra_checker,
    ):
        raise DatagenBackendError(
            f"Benchmark '{benchmark_key}' with --datagen-backend native requires the '{spec.required_package}' "
            f"package (module '{spec.required_module}' was not found in this Python environment). "
            f"Reinstall benchbox so that '{spec.required_package}' is installed, or pass --datagen-backend legacy."
        )

    resolved_version: str | None = None
    if spec.required_package:
        resolver = version_resolver if version_resolver is not None else resolve_installed_package_version
        resolved_version = resolver(spec.required_package)

    return spec, resolved_version


def resolve_datagen_backend(
    benchmark: str | None,
    requested: str | None = None,
    *,
    scale_factor: float | None = None,
    data_organization: bool = False,
    benchmark_options: Mapping[str, Any] | None = None,
    platform_system: str | None = None,
    platform_machine: str | None = None,
    extra_checker: Callable[[str], bool] | None = None,
    version_resolver: Callable[[str], str | None] | None = None,
) -> DatagenBackendSelection:
    benchmark_key = str(benchmark).strip().lower() if benchmark else ""
    explicit = None if requested is None else normalize_datagen_backend(requested)
    require_native_benchmark_options(benchmark_key, benchmark_options)

    backend = explicit or get_default_datagen_backend(
        benchmark_key,
        scale_factor=scale_factor,
        platform_system=platform_system,
        platform_machine=platform_machine,
    )
    source: Literal["default", "explicit"] = "default" if requested is None else "explicit"

    if benchmark_key in NATIVE_ONLY_BENCHMARKS:
        require_native_only_backend(
            benchmark_key,
            requested=requested,
            scale_factor=scale_factor,
            data_organization=data_organization,
            platform_system=platform_system,
            platform_machine=platform_machine,
            extra_checker=extra_checker,
        )
        backend = "native"

    if backend == "legacy":
        return DatagenBackendSelection(
            benchmark=benchmark_key,
            backend="legacy",
            source=source,
            mechanism="legacy",
        )

    below = NATIVE_DEFAULT_BELOW_SCALE_FACTOR.get(benchmark_key, 0.0)
    if benchmark_key in NATIVE_SOURCE_BENCHMARKS and (scale_factor is None or float(scale_factor) >= below):
        raise DatagenBackendError(
            f"Benchmark '{benchmark_key}' downloads real data at this scale; benchbox-datagen only generates its "
            "synthetic fallback (allow_synthetic_fallback=true). Omit --datagen-backend."
        )
    if not benchmark_key:
        raise DatagenBackendError(
            "--datagen-backend native requires a benchmark name. Specify --benchmark or use --datagen-backend legacy."
        )

    spec, version = _validate_native_request(
        benchmark_key,
        scale_factor=scale_factor,
        platform_system=platform_system,
        platform_machine=platform_machine,
        extra_checker=extra_checker,
        version_resolver=version_resolver,
    )
    return DatagenBackendSelection(
        benchmark=benchmark_key,
        backend="native",
        source=source,
        mechanism=spec.mechanism,
        backend_version=version,
    )


def resolve_backend_output_dir(
    base_dir: Path,
    benchmark: str | None,
    *,
    backend: str | None,
    scale_factor: float | None = None,
    parquet_writer: str | None = None,
) -> Path:
    if backend is None or str(backend).strip().lower() == "legacy":
        return base_dir
    from benchbox.utils.datagen_version import is_benchbox_parquet_writer, is_current_output_byte_identical

    if is_benchbox_parquet_writer(parquet_writer) and is_current_output_byte_identical(benchmark, scale_factor):
        return base_dir
    backend_slug = str(backend).strip().lower()
    return base_dir.parent / f"{base_dir.name}__backend_{backend_slug}"


__all__ = [
    "DEFAULT_DATAGEN_BACKENDS",
    "DEFAULT_PARQUET_CODEC",
    "STAGED_FROM_TPCH_BENCHMARKS",
    "DIRECT_PARQUET_BENCHMARKS",
    "PARQUET_CODECS",
    "LAST_RELEASE_WITH_PYTHON_TPCDI",
    "LAST_RELEASE_WITH_LEGACY_VECTOR_SEARCH",
    "LAST_RELEASE_WITH_SOURCE_BUILD",
    "NATIVE_BACKEND_NAME",
    "NATIVE_BACKEND_SPECS",
    "NATIVE_ONLY_BENCHMARKS",
    "NATIVE_WHEEL_PLATFORMS",
    "TPCDS_DERIVED_BENCHMARKS",
    "TPCH_DERIVED_BENCHMARKS",
    "VALID_DATAGEN_BACKENDS",
    "DatagenBackend",
    "DatagenBackendError",
    "BoundDatagenBackend",
    "DatagenBackendSelection",
    "NativeBackendSpec",
    "get_default_datagen_backend",
    "is_native_module_available",
    "manifest_backend_name",
    "native_wheel_available",
    "normalize_datagen_backend",
    "resolve_backend_output_dir",
    "resolve_bound_backend",
    "resolve_datagen_backend",
    "resolve_effective_backend",
    "reject_legacy_backend_request",
    "require_native_only_backend",
    "required_datagen_range",
    "resolve_installed_package_version",
]
