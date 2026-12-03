from __future__ import annotations

from collections.abc import Iterable

TPCDI_PLATFORMS = ("duckdb",)
TPCDI_PHASES = ("generate", "load", "power")

TPCDI_PLATFORM_REFUSAL = (
    "TPC-DI is unavailable while BenchBox reworks it to run the specification's workload "
    "(historical load, two incremental updates, automated audit). Earlier BenchBox TPC-DI results were withdrawn."
)
TPCDI_PHASES_REFUSAL = "TPC-DI supports only the generate, load and power phases."
TPCDI_ITERATIONS_REFUSAL = "TPC-DI runs once per invocation. --iterations above 1 and warm-up runs are not supported."
TPCDI_OFFICIAL_REFUSAL = (
    "TPC-DI has no official mode: BenchBox results derived from TPC-DI are never audited TPC results."
)


def _phase_names(phases: str | Iterable[str] | None) -> list[str]:
    if phases is None:
        return []
    items = phases.split(",") if isinstance(phases, str) else phases
    return [name.strip().lower() for name in items if name and name.strip()]


def tpcdi_refusal(
    *,
    platform: str | None = None,
    phases: str | Iterable[str] | None = None,
    iterations: int | None = None,
    official: bool = False,
) -> str | None:
    if platform is not None:
        from benchbox.core.platform_registry import PlatformRegistry

        if PlatformRegistry.resolve_platform_name(platform.strip()) not in TPCDI_PLATFORMS:
            return TPCDI_PLATFORM_REFUSAL
    if official:
        return TPCDI_OFFICIAL_REFUSAL
    if any(name not in TPCDI_PHASES for name in _phase_names(phases)):
        return TPCDI_PHASES_REFUSAL
    if iterations is not None and iterations > 1:
        return TPCDI_ITERATIONS_REFUSAL
    return None
