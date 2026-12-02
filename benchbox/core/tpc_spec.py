from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from datetime import datetime
from typing import Any

from benchbox.core.constants import QUERY_PHASES
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, manifest_backend_name

TPCH_MIN_STREAMS: Mapping[float, int] = {
    1.0: 2,
    10.0: 3,
    30.0: 4,
    100.0: 5,
    300.0: 6,
    1000.0: 7,
    3000.0: 8,
    10000.0: 9,
    30000.0: 10,
    100000.0: 11,
}

TPCDS_MIN_STREAMS = 4

FULL_SPEC_BENCHMARKS = frozenset({"tpch", "tpcds"})

_REQUIRED_PHASES: Mapping[str, tuple[str, ...]] = {
    "tpch": ("power", "throughput"),
    "tpcds": ("load", "power", "throughput", "maintenance"),
}

_LABELS = {"tpch": "TPC-H", "tpcds": "TPC-DS"}

OFFICIAL_POWER_OPTIONS: Mapping[str, int] = {"power_warmup_iterations": 0, "power_iterations": 1}

_OFFICIAL_POWER_OPTION_VIOLATIONS = {
    "power_warmup_iterations": "the power test runs immediately after the load, so no warm-up is allowed",
    "power_iterations": "the power test runs once, so --iterations is not allowed",
}

SEED_SOURCE_LOAD_END_TIME = "load_end_time"

OFFICIAL_SEED_REFUSAL = (
    "--seed cannot be used: official runs derive the seed from the load end time and record it as execution.seed; "
    "to replay an official run, run without --official and pass --seed <recorded seed>"
)


def min_streams_for_scale(benchmark: str, scale_factor: float) -> int | None:
    name = (benchmark or "").lower()
    scale = float(scale_factor)
    if name == "tpch":
        return TPCH_MIN_STREAMS.get(scale)
    if name == "tpcds":
        return TPCDS_MIN_STREAMS
    return None


def full_spec_violations(
    benchmark: str | None,
    scale_factor: float,
    *,
    seed: int | None,
    phases: Iterable[str] | None,
    streams: int | None,
    query_subset: Sequence[str] | None,
    refresh_functions: bool | None = None,
    datagen_backend: str | None = None,
    power_options: Mapping[str, Any] | None = None,
) -> list[str]:
    name = (benchmark or "").lower()
    if name not in FULL_SPEC_BENCHMARKS:
        return []
    label = _LABELS[name]
    violations: list[str] = []

    if manifest_backend_name(datagen_backend) == NATIVE_BACKEND_NAME:
        violations.append(
            f"--datagen-backend native uses benchbox-datagen instead of the TPC-supplied {label} query generator; "
            "pass --datagen-backend legacy for --official runs"
        )

    if seed is not None:
        violations.append(OFFICIAL_SEED_REFUSAL)

    if query_subset:
        violations.append(f"query subsets are not allowed; all {label} queries must run (remove --queries)")

    phase_set = {str(p).strip().lower() for p in phases or ()}
    missing = [p for p in _REQUIRED_PHASES[name] if p not in phase_set]
    if missing:
        violations.append(
            f"partial runs are not allowed; missing phases: {', '.join(missing)} "
            f"(required: {', '.join(_REQUIRED_PHASES[name])})"
        )

    if "throughput" in _REQUIRED_PHASES[name]:
        minimum = min_streams_for_scale(name, scale_factor)
        if streams is None:
            violations.append(
                f"--streams is required; {label} scale factor {scale_factor:g} needs at least {minimum} streams"
            )
        elif minimum is not None and streams < minimum:
            violations.append(
                f"{label} scale factor {scale_factor:g} requires at least {minimum} throughput streams; got {streams}"
            )
        elif name == "tpcds" and streams % 2:
            violations.append(f"{label} requires an even number of throughput streams; got {streams}")

    if name == "tpch" and refresh_functions is not True:
        violations.append(
            "TPC-H refresh functions RF1/RF2 must run in the power and throughput tests "
            "(--benchmark-option tpch_refresh_functions=true)"
        )

    if name == "tpch" and "maintenance" in phase_set:
        violations.append(
            "TPC-H has no separate maintenance phase; its refresh functions run inside the power and "
            "throughput tests (remove maintenance from --phases)"
        )

    for key, required in OFFICIAL_POWER_OPTIONS.items():
        value = (power_options or {}).get(key)
        if value is not None and int(value) != required:
            violations.append(_OFFICIAL_POWER_OPTION_VIOLATIONS[key])

    return violations


def require_full_spec(
    benchmark: str | None,
    scale_factor: float,
    *,
    seed: int | None,
    phases: Iterable[str] | None,
    streams: int | None,
    query_subset: Sequence[str] | None,
    refresh_functions: bool | None = None,
    datagen_backend: str | None = None,
    power_options: Mapping[str, Any] | None = None,
) -> None:
    violations = full_spec_violations(
        benchmark,
        scale_factor,
        seed=seed,
        phases=phases,
        streams=streams,
        query_subset=query_subset,
        refresh_functions=refresh_functions,
        datagen_backend=datagen_backend,
        power_options=power_options,
    )
    if violations:
        label = _LABELS.get((benchmark or "").lower(), "TPC")
        details = "\n".join(f"  - {item}" for item in violations)
        raise ValueError(f"--official requires the full {label} specification; this run does not meet it:\n{details}")


def require_official_datagen_backend(benchmark: str | None, datagen_backend: str | None) -> None:
    name = (benchmark or "").lower()
    if name not in FULL_SPEC_BENCHMARKS:
        return
    if manifest_backend_name(datagen_backend) == NATIVE_BACKEND_NAME:
        label = _LABELS[name]
        raise ValueError(
            f"--official {label} runs cannot use --datagen-backend native because benchbox-datagen replaces the "
            "TPC-supplied query generator; pass --datagen-backend legacy instead."
        )


def refresh_functions_enabled(config_options: Mapping[str, Any] | None, benchmark_instance: Any = None) -> bool:
    options = dict(config_options or {})
    benchmark_options = options.get("benchmark_options") or {}
    for key in ("tpch_refresh_functions", "tpch-refresh-functions"):
        if key in benchmark_options:
            return benchmark_options[key] is True
    return getattr(benchmark_instance, "tpch_refresh_functions", False) is True


def official_run_needs_qualification(benchmark: str | None, official: bool, phases: Iterable[str] | None) -> bool:
    return (
        bool(official)
        and (benchmark or "").lower() in FULL_SPEC_BENCHMARKS
        and (phases is None or bool(set(QUERY_PHASES).intersection(phases)))
    )


def with_official_power_options(benchmark: str | None, options: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = dict(options or {})
    if (benchmark or "").lower() in FULL_SPEC_BENCHMARKS:
        merged.update(OFFICIAL_POWER_OPTIONS)
    return merged


def load_end_seed(benchmark: str, load_end: datetime) -> int:
    stamp = load_end.strftime("%m%d%H%M%S")
    if benchmark.lower() == "tpcds":
        stamp += str(load_end.microsecond // 100_000)
    return int(stamp)


def apply_load_end_seed(options: MutableMapping[str, Any], benchmark: str | None, *, official: bool) -> bool:
    name = (benchmark or "").lower()
    if not official or name not in FULL_SPEC_BENCHMARKS:
        return False
    options["seed"] = load_end_seed(name, datetime.now())
    options["seed_source"] = SEED_SOURCE_LOAD_END_TIME
    return True
