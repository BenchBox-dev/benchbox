# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import logging
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from benchbox.core.dataframe.memory_model import (
    GENERATION_ESTIMATE_MARGIN,
    PLATFORM_BASELINE_GB,
    SUBSET_MODEL_MAX_SF,
    generation_estimate_gb,
    subset_tables,
    tables_raw_gb,
)

logger = logging.getLogger(__name__)


class DataFormat(Enum):
    CSV = "csv"
    PARQUET = "parquet"
    ARROW = "arrow"


class ExecutionModel(Enum):
    EAGER = "eager"
    LAZY = "lazy"
    DISTRIBUTED = "distributed"
    OUT_OF_CORE = "out_of_core"


@dataclass
class PlatformCapabilities:
    platform_name: str
    max_recommended_sf: float
    memory_overhead_factor: float
    execution_model: ExecutionModel
    requires_partitioning: bool = False
    supports_streaming: bool = False
    gpu_required: bool = False
    recommended_data_format: DataFormat = DataFormat.PARQUET
    min_memory_gb: float = 2.0
    description: str = ""
    notes: list[str] = field(default_factory=list)

    def estimate_memory_for_sf(self, scale_factor: float) -> float:
        raw_data_gb = scale_factor
        return raw_data_gb * self.memory_overhead_factor

    def can_handle_sf(self, scale_factor: float) -> bool:
        return scale_factor <= self.max_recommended_sf


PLATFORM_CAPABILITIES: dict[str, PlatformCapabilities] = {
    "polars": PlatformCapabilities(
        platform_name="Polars",
        max_recommended_sf=100.0,
        memory_overhead_factor=2.0,
        execution_model=ExecutionModel.LAZY,
        supports_streaming=True,
        recommended_data_format=DataFormat.PARQUET,
        description="Fast Rust-based DataFrame library with lazy evaluation",
        notes=[
            "Streaming mode can handle data larger than memory",
            "LazyFrame optimizes query execution",
            "Excellent for single-machine workloads",
        ],
    ),
    "pandas": PlatformCapabilities(
        platform_name="Pandas",
        max_recommended_sf=10.0,
        memory_overhead_factor=2.5,
        execution_model=ExecutionModel.EAGER,
        recommended_data_format=DataFormat.CSV,
        min_memory_gb=4.0,
        description="Reference Python DataFrame library",
        notes=[
            "Loads entire dataset into memory",
            "Use smaller scale factors or switch to Dask for larger data",
            "Memory overhead can be 2-3x raw data size",
        ],
    ),
    "cudf": PlatformCapabilities(
        platform_name="cuDF",
        max_recommended_sf=1.0,
        memory_overhead_factor=1.8,
        execution_model=ExecutionModel.EAGER,
        gpu_required=True,
        recommended_data_format=DataFormat.PARQUET,
        min_memory_gb=8.0,
        description="NVIDIA RAPIDS GPU DataFrame library",
        notes=[
            "Limited by GPU VRAM (typically 8-24GB)",
            "Extremely fast for data that fits in GPU memory",
            "Requires NVIDIA GPU with CUDA support",
        ],
    ),
    "dask": PlatformCapabilities(
        platform_name="Dask",
        max_recommended_sf=1000.0,
        memory_overhead_factor=1.5,
        execution_model=ExecutionModel.OUT_OF_CORE,
        requires_partitioning=True,
        recommended_data_format=DataFormat.PARQUET,
        description="Parallel computing library for out-of-core processing",
        notes=[
            "Can process datasets larger than memory",
            "Requires proper partitioning for efficiency",
            "Supports distributed clusters",
        ],
    ),
    "vaex": PlatformCapabilities(
        platform_name="Vaex",
        max_recommended_sf=100.0,
        memory_overhead_factor=1.2,
        execution_model=ExecutionModel.OUT_OF_CORE,
        recommended_data_format=DataFormat.PARQUET,
        description="Memory-mapped DataFrame library for large datasets",
        notes=[
            "Uses memory mapping for efficient large dataset handling",
            "Lazy evaluation with expression system",
            "Good for exploratory analysis of large files",
        ],
    ),
    "pyspark": PlatformCapabilities(
        platform_name="PySpark",
        max_recommended_sf=10000.0,
        memory_overhead_factor=3.0,
        execution_model=ExecutionModel.DISTRIBUTED,
        requires_partitioning=True,
        recommended_data_format=DataFormat.PARQUET,
        min_memory_gb=8.0,
        description="Apache Spark Python API for distributed computing",
        notes=[
            "Designed for cluster-scale data processing",
            "Higher overhead for small datasets",
            "Best for very large scale factors (100+)",
        ],
    ),
    "lakesail": PlatformCapabilities(
        platform_name="LakeSail",
        max_recommended_sf=10000.0,
        memory_overhead_factor=3.0,
        execution_model=ExecutionModel.DISTRIBUTED,
        requires_partitioning=True,
        recommended_data_format=DataFormat.PARQUET,
        min_memory_gb=8.0,
        description="LakeSail Sail engine driven through the PySpark Spark Connect client",
        notes=[
            "Executes on a Sail server reached over Spark Connect",
            "Client-side memory is small; server memory governs capacity",
        ],
    ),
    "datafusion": PlatformCapabilities(
        platform_name="DataFusion",
        max_recommended_sf=100.0,
        memory_overhead_factor=1.8,
        execution_model=ExecutionModel.LAZY,
        supports_streaming=True,
        recommended_data_format=DataFormat.PARQUET,
        description="Apache Arrow DataFusion query engine",
        notes=[
            "SQL and DataFrame APIs available",
            "Built on Apache Arrow for efficient memory",
            "Good balance of performance and memory efficiency",
        ],
    ),
}


def get_platform_capabilities(platform: str) -> PlatformCapabilities:
    platform_lower = platform.lower()

    if platform_lower.endswith("-df"):
        platform_lower = platform_lower[:-3]

    if platform_lower not in PLATFORM_CAPABILITIES:
        available = ", ".join(sorted(PLATFORM_CAPABILITIES.keys()))
        raise ValueError(f"Unknown DataFrame platform: {platform}. Available: {available}")

    return PLATFORM_CAPABILITIES[platform_lower]


def list_platform_capabilities() -> dict[str, PlatformCapabilities]:
    return PLATFORM_CAPABILITIES.copy()


@dataclass(frozen=True)
class MeasuredPeak:
    peak_bytes: int
    run_id: str
    date: str

    @property
    def peak_gb(self) -> float:
        return self.peak_bytes / 1024**3


OFFICIAL_QUALIFICATION = "official-qualification"
TPCDI_POWER = "tpcdi-power"
TPCDI_PEAK_MARGIN = 1.25
TPCDI_FLOOR_GB = 1.0

MEASURED_PEAKS: dict[tuple[str, str, str, float], MeasuredPeak] = {
    (OFFICIAL_QUALIFICATION, "tpcds", "pandas", 1.0): MeasuredPeak(
        peak_bytes=9_684_066_304, run_id="49206511442", date="2026-12-14"
    ),
    (TPCDI_POWER, "tpcdi", "pandas", 3.0): MeasuredPeak(
        peak_bytes=2_293_714_944, run_id="51605269170", date="2026-12-24"
    ),
    (TPCDI_POWER, "tpcdi", "dask", 3.0): MeasuredPeak(
        peak_bytes=5_522_882_560, run_id="51844884452", date="2026-12-25"
    ),
    (TPCDI_POWER, "tpcdi", "dask", 5.0): MeasuredPeak(
        peak_bytes=8_071_213_056, run_id="51846857041", date="2026-12-25"
    ),
    (TPCDI_POWER, "tpcdi", "pandas", 5.0): MeasuredPeak(
        peak_bytes=3_303_202_816, run_id="51701319308", date="2026-12-24"
    ),
    (TPCDI_POWER, "tpcdi", "lakesail", 1.0): MeasuredPeak(
        peak_bytes=2_407_358_464, run_id="51996148260", date="2026-12-26"
    ),
    (TPCDI_POWER, "tpcdi", "lakesail", 3.0): MeasuredPeak(
        peak_bytes=3_316_408_320, run_id="51996148260", date="2026-12-26"
    ),
    (TPCDI_POWER, "tpcdi", "lakesail", 5.0): MeasuredPeak(
        peak_bytes=4_505_104_384, run_id="51998635421", date="2026-12-26"
    ),
    (TPCDI_POWER, "tpcdi", "pyspark", 1.0): MeasuredPeak(
        peak_bytes=6_878_572_544, run_id="51997508188", date="2026-12-26"
    ),
    (TPCDI_POWER, "tpcdi", "pyspark", 3.0): MeasuredPeak(
        peak_bytes=7_655_358_464, run_id="51997508188", date="2026-12-26"
    ),
    (TPCDI_POWER, "tpcdi", "pyspark", 5.0): MeasuredPeak(
        peak_bytes=8_173_441_024, run_id="52001200886", date="2026-12-26"
    ),
    (TPCDI_POWER, "tpcdi", "polars", 3.0): MeasuredPeak(
        peak_bytes=2_360_418_304, run_id="51370262518", date="2026-12-23"
    ),
    (TPCDI_POWER, "tpcdi", "polars", 5.0): MeasuredPeak(
        peak_bytes=3_266_949_120, run_id="51352448563", date="2026-12-23"
    ),
}


@dataclass
class MemoryEstimate:
    raw_data_gb: float
    estimated_memory_gb: float
    platform: str
    scale_factor: float
    benchmark: str
    scope: Literal["full", "subset"] = "full"
    tables: tuple[str, ...] = ()
    measured: MeasuredPeak | None = None


def estimate_memory_required(
    benchmark: str,
    scale_factor: float,
    platform: str,
    queries: Iterable[object] | None = None,
    *,
    workload: str | None = None,
) -> MemoryEstimate:
    caps = get_platform_capabilities(platform)
    platform_key = platform.lower().removesuffix("-df")

    if benchmark.lower() == "tpcdi" and workload is None:
        estimate = _estimate_from_tpcdi_peaks(scale_factor, platform_key, caps.platform_name)
        if estimate is not None:
            return estimate

    tables = (
        subset_tables(benchmark, queries)
        if platform_key in PLATFORM_BASELINE_GB and scale_factor <= SUBSET_MODEL_MAX_SF
        else None
    )
    if tables is not None:
        raw_data_gb = tables_raw_gb(benchmark, tables, scale_factor)
        modeled_gb = raw_data_gb * caps.memory_overhead_factor
        return MemoryEstimate(
            raw_data_gb=raw_data_gb,
            estimated_memory_gb=max(modeled_gb, PLATFORM_BASELINE_GB[platform_key]),
            platform=caps.platform_name,
            scale_factor=scale_factor,
            benchmark=benchmark,
            scope="subset",
            tables=tables,
        )

    raw_data_gb = scale_factor
    modeled_gb = raw_data_gb * caps.memory_overhead_factor
    peak = (
        MEASURED_PEAKS.get((workload, benchmark, platform_key, float(scale_factor)))
        if workload is not None and queries is None
        else None
    )
    if peak is not None and peak.peak_gb > modeled_gb:
        return MemoryEstimate(
            raw_data_gb=raw_data_gb,
            estimated_memory_gb=peak.peak_gb,
            platform=caps.platform_name,
            scale_factor=scale_factor,
            benchmark=benchmark,
            measured=peak,
        )
    return MemoryEstimate(
        raw_data_gb=raw_data_gb,
        estimated_memory_gb=modeled_gb,
        platform=caps.platform_name,
        scale_factor=scale_factor,
        benchmark=benchmark,
    )


def _estimate_from_tpcdi_peaks(scale_factor: float, platform_key: str, platform_name: str) -> MemoryEstimate | None:
    peaks = sorted(
        (measured_sf, peak)
        for (workload, _, platform, measured_sf), peak in MEASURED_PEAKS.items()
        if workload == TPCDI_POWER and platform == platform_key
    )
    if not peaks:
        return None
    measured_sf, peak = next((entry for entry in peaks if entry[0] >= scale_factor), peaks[-1])
    scaled_gb = scale_factor * peak.peak_gb / measured_sf
    passed_gb = max((entry.peak_gb for passed_sf, entry in peaks if passed_sf <= scale_factor), default=0.0)
    return MemoryEstimate(
        raw_data_gb=scale_factor,
        estimated_memory_gb=max(max(scaled_gb, passed_gb) * TPCDI_PEAK_MARGIN, TPCDI_FLOOR_GB),
        platform=platform_name,
        scale_factor=scale_factor,
        benchmark="tpcdi",
        measured=peak,
    )


def get_available_memory_gb() -> float:
    try:
        import psutil

        return psutil.virtual_memory().available / (1024**3)
    except ImportError:
        logger.debug("psutil not available, cannot determine available memory")
        return 0.0


def get_total_memory_gb() -> float:
    try:
        import psutil

        return psutil.virtual_memory().total / (1024**3)
    except ImportError:
        logger.debug("psutil not available, cannot determine total memory")
        return 0.0


def get_gpu_memory_gb() -> float | None:
    try:
        import pynvml

        pynvml.nvmlInit()
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        info = pynvml.nvmlDeviceGetMemoryInfo(handle)
        pynvml.nvmlShutdown()
        return info.free / (1024**3)
    except Exception:
        return None


@dataclass
class MemoryCheckResult:
    is_safe: bool
    message: str
    estimated_memory_gb: float
    available_memory_gb: float
    scale_factor: float
    platform: str
    suggestions: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.is_safe


def _describe_estimate_scope(estimate: MemoryEstimate, queries_selected: bool) -> str:
    if estimate.scope == "subset":
        return (
            f"the selected queries (a subset estimate counting only the tables they read: {', '.join(estimate.tables)})"
        )
    if queries_selected:
        return (
            "the full benchmark (a full-benchmark estimate counting every table, because no table-level "
            "estimate applies to the selected queries on this platform and scale factor)"
        )
    if estimate.benchmark == "tpcdi" and estimate.measured is not None:
        return f"the full benchmark (scaled from measured TPC-DI peak memory with a {TPCDI_PEAK_MARGIN - 1:.0%} margin)"
    return "the full benchmark (a full-benchmark estimate counting every table)"


def _insufficient_memory_suggestions(
    estimate: MemoryEstimate,
    caps: PlatformCapabilities,
    platform: str,
    scale_factor: float,
    available: float,
    safety_margin: float,
) -> list[str]:
    suggestions = []

    if scale_factor > caps.max_recommended_sf:
        suggestions.append(
            f"Scale factor {scale_factor} exceeds recommended limit for {caps.platform_name} "
            f"(max: {caps.max_recommended_sf})"
        )

    measured_tpcdi = estimate.benchmark == "tpcdi" and estimate.measured is not None

    if scale_factor > 1:
        if measured_tpcdi:
            safe_sf = available / (1 + safety_margin) * scale_factor / estimate.estimated_memory_gb
        else:
            safe_sf = available / caps.memory_overhead_factor * (1 - safety_margin)
        if safe_sf >= 0.01:
            suggestions.append(f"Try a smaller scale factor (suggested: SF {safe_sf:.2f} or less)")

    if measured_tpcdi:
        suggestions.append("Run TPC-DI in SQL mode on DuckDB, which keeps the warehouse in a database file")

    alternatives = []
    for name, alt_caps in PLATFORM_CAPABILITIES.items():
        if not measured_tpcdi and name != platform.lower() and alt_caps.can_handle_sf(scale_factor):
            if alt_caps.execution_model in (ExecutionModel.OUT_OF_CORE, ExecutionModel.DISTRIBUTED):
                alternatives.append(f"{alt_caps.platform_name} ({alt_caps.execution_model.value})")

    if alternatives:
        suggestions.append(f"Consider platforms that handle larger data: {', '.join(alternatives[:3])}")

    if caps.supports_streaming and not measured_tpcdi:
        suggestions.append(f"Enable streaming mode for {caps.platform_name}")

    return suggestions


def check_sufficient_memory(
    benchmark: str,
    scale_factor: float,
    platform: str,
    queries: Iterable[object] | None = None,
    *,
    safety_margin: float = 0.2,
    generation_required: bool = False,
    generation_workers: int | None = None,
) -> MemoryCheckResult:
    caps = get_platform_capabilities(platform)
    estimate = estimate_memory_required(benchmark, scale_factor, platform, queries)
    estimate_scope = _describe_estimate_scope(estimate, bool(queries))
    estimated_gb = estimate.estimated_memory_gb
    generation_bound = False

    if generation_required:
        workers = generation_workers or os.cpu_count() or 1
        generation_gb = generation_estimate_gb(benchmark, workers)
        if generation_gb is not None and generation_gb > estimated_gb:
            estimated_gb = generation_gb
            generation_bound = True
            estimate_scope = (
                f"data generation (the data is not cached, so the {workers} parallel generator processes run first; "
                f"the estimate is scaled from measured generator memory with a "
                f"{GENERATION_ESTIMATE_MARGIN - 1:.0%} margin and replaces the query-execution estimate "
                f"because the generator processes exit before loading starts)"
            )

    if caps.gpu_required:
        gpu_mem = get_gpu_memory_gb()
        if gpu_mem is None:
            return MemoryCheckResult(
                is_safe=False,
                message=f"{caps.platform_name} requires a GPU but none was detected.",
                estimated_memory_gb=estimated_gb,
                available_memory_gb=0,
                scale_factor=scale_factor,
                platform=platform,
                suggestions=[
                    "Ensure NVIDIA GPU is available with CUDA support",
                    "Try a CPU-based platform like Polars or Pandas",
                ],
            )
        available = gpu_mem
        memory_type = "GPU"
    else:
        available = get_available_memory_gb()
        memory_type = "system"

    if available == 0:
        return MemoryCheckResult(
            is_safe=True,
            message=f"Could not determine available {memory_type} memory. Proceeding with caution.",
            estimated_memory_gb=estimated_gb,
            available_memory_gb=0,
            scale_factor=scale_factor,
            platform=platform,
            suggestions=["Install psutil for memory checks: uv add psutil"],
        )

    required_with_margin = estimated_gb * (1 + safety_margin)

    if available >= required_with_margin:
        return MemoryCheckResult(
            is_safe=True,
            message=(
                f"Memory check passed: {available:.1f} GB available, "
                f"~{estimated_gb:.1f} GB estimated for {estimate_scope} at SF {scale_factor} "
                f"(+{safety_margin:.0%} safety margin = {required_with_margin:.1f} GB)."
            ),
            estimated_memory_gb=estimated_gb,
            available_memory_gb=available,
            scale_factor=scale_factor,
            platform=platform,
        )

    suggestions = _insufficient_memory_suggestions(estimate, caps, platform, scale_factor, available, safety_margin)
    if generation_bound:
        suggestions.insert(0, "Generate the data on a larger host, then reuse the cached data directory for this run")

    available_shown = math.floor(available * 10) / 10
    threshold_shown = math.ceil(required_with_margin * 10) / 10
    if threshold_shown <= available_shown:
        threshold_shown = available_shown + 0.1

    return MemoryCheckResult(
        is_safe=False,
        message=(
            f"Insufficient memory: {available_shown:.1f} GB available, but at least {threshold_shown:.1f} GB "
            f"is needed (~{estimated_gb:.1f} GB estimated + {safety_margin:.0%} safety margin). "
            f"The estimate is for {estimate_scope} at scale factor {scale_factor}.\n"
            f"Platform: {caps.platform_name}, Scale Factor: {scale_factor}"
        ),
        estimated_memory_gb=estimated_gb,
        available_memory_gb=available,
        scale_factor=scale_factor,
        platform=platform,
        suggestions=suggestions,
    )


def validate_scale_factor(
    scale_factor: float,
    platform: str,
    *,
    strict: bool = False,
) -> tuple[bool, str | None]:
    caps = get_platform_capabilities(platform)

    if scale_factor <= 0:
        return False, "Scale factor must be positive"

    if scale_factor > caps.max_recommended_sf:
        message = (
            f"Scale factor {scale_factor} exceeds recommended limit of {caps.max_recommended_sf} "
            f"for {caps.platform_name}.\n"
            f"Estimated memory: ~{caps.estimate_memory_for_sf(scale_factor):.1f} GB\n"
        )

        if caps.notes:
            message += f"Note: {caps.notes[0]}"

        if strict:
            return False, message
        return True, message

    return True, None


def format_memory_warning(check_result: MemoryCheckResult) -> str:
    lines = [check_result.message, ""]

    if check_result.suggestions:
        lines.append("Suggestions:")
        for suggestion in check_result.suggestions:
            lines.append(f"  • {suggestion}")
        lines.append("")

    lines.append("To proceed anyway (not recommended):")
    lines.append("  benchbox run --ignore-memory-warnings ...")

    return "\n".join(lines)


def recommend_platform_for_sf(scale_factor: float) -> str:
    if scale_factor <= 10:
        return "polars"

    if scale_factor <= 100:
        return "polars"

    if scale_factor <= 1000:
        return "dask"

    return "pyspark"
