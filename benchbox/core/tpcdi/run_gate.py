from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from benchbox.core.deployment import DEPLOYMENT_SELECTOR_PLATFORMS
from benchbox.core.results.subscale_policy import normalize_tpc_benchmark_id
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME, EXECUTION_MODES, EXECUTION_SQL, profile_for

TPCDI_PHASES = ("generate", "load", "power")
TPCDI_SESSION_SCOPE = "tpcdi session"
HARNESS_REQUIRED_MECHANISM = "harness_required"

EXECUTION_MODE_LABELS = {EXECUTION_SQL: "SQL", EXECUTION_DATAFRAME: "DataFrame"}

TPCDI_PLATFORM_REFUSAL = (
    "TPC-DI is unavailable while BenchBox reworks it to run the specification's workload "
    "(historical load, two incremental updates, automated audit). Earlier BenchBox TPC-DI results were withdrawn."
)
_SELECTORS: dict[str, tuple[str, str | None]] = {
    "clickhouse": ("clickhouse-local", None),
    "clickhouse:local": ("clickhouse-local", None),
    "clickhouse:server": ("clickhouse-server", None),
    "spark": ("pyspark", EXECUTION_SQL),
}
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


def _record_harness_settings(adapter: Any, hooks: TPCDIHooks) -> None:
    from benchbox.core.tuning.applied_ledger import HARNESS_DEFAULT, PHASE_SESSION

    settings = hooks.harness_settings()
    ledger = getattr(adapter, "_applied_tuning_ledger", None)
    if ledger is None or not settings:
        return
    rendered = ", ".join(
        f"{name} = {value!r}" if isinstance(value, str) else f"{name} = {value}" for name, value in settings.items()
    )
    statement = f"{TPCDI_SESSION_SCOPE} SETTINGS {rendered}"
    if any(entry.statement == statement for entry in ledger.statements):
        return
    ledger.record(statement, PHASE_SESSION, status=HARNESS_DEFAULT, mechanism=HARNESS_REQUIRED_MECHANISM)


def tpcdi_runtime(adapter: Any) -> TPCDIRuntime:
    from benchbox.core.run_service import RunRefusedError

    factory = getattr(adapter, "tpcdi_hooks", None)
    hooks = factory() if callable(factory) else None
    profile = profile_for(hooks.platform, hooks.execution_mode) if hooks is not None else None
    if profile is None or not profile.admitted:
        raise RunRefusedError(TPCDI_PLATFORM_REFUSAL)
    if profile.table_format and getattr(adapter, "table_format", None) != profile.table_format:
        raise RunRefusedError(
            f"TPC-DI on {profile.platform} needs --platform-option table_format={profile.table_format}: "
            "other table formats cannot replace a table atomically"
        )
    _record_harness_settings(adapter, hooks)
    return TPCDIRuntime(profile, hooks)


def tpcdi_selector(platform: str, mode: str | None = None) -> tuple[str, str]:
    from benchbox.core.platform_manifest import get_all_platform_aliases, get_platform_alias_modes
    from benchbox.core.platform_registry import PlatformRegistry

    name = platform.strip().lower()
    base = name.partition(":")[0]
    if base in DEPLOYMENT_SELECTOR_PLATFORMS:
        name = base
    implied_mode = get_platform_alias_modes("cli").get(name)
    canonical = PlatformRegistry.resolve_platform_name(get_all_platform_aliases().get(name, name))
    requested = mode.lower() if mode else implied_mode or PlatformRegistry.get_default_mode(canonical)
    return canonical, requested


def tpcdi_target(platform: str | None, mode: str | None, benchmark: str | None) -> tuple[str | None, str | None]:
    if platform is None or normalize_tpc_benchmark_id(benchmark) != "tpcdi":
        return platform, mode
    target, only_mode = _SELECTORS.get(platform.strip().lower(), (platform, None))
    if only_mode and mode and mode.lower() != only_mode:
        return platform, mode
    return target, only_mode or mode


def mode_selector(platform: str, execution_mode: str) -> str | None:
    from benchbox.core.platform_manifest import get_all_platform_aliases, get_platform_alias_modes
    from benchbox.core.platform_registry import PlatformRegistry

    aliases = get_all_platform_aliases()
    for name, mode in get_platform_alias_modes("cli").items():
        if mode == execution_mode and aliases[name] == platform:
            return name
    return platform if PlatformRegistry.get_default_mode(platform) == execution_mode else None


def platform_refusal(platform: str, mode: str | None = None) -> str | None:
    key, execution_mode = tpcdi_selector(platform, mode)
    supported = [
        candidate
        for candidate in EXECUTION_MODES
        if (profile := profile_for(key, candidate)) is not None and profile.admitted
    ]
    if execution_mode in supported:
        return None
    if not supported:
        from benchbox.core.tpcdi.scope_table import repeated_engine

        if engine := repeated_engine(key):
            return (
                f"TPC-DI on {key} is not supported: a run would only repeat plain {engine}, because the {key} "
                f"extension does none of the TPC-DI work. {engine} is the supported engine for this workload."
            )
        return TPCDI_PLATFORM_REFUSAL
    selectors = " or ".join(
        f"--platform {mode_selector(key, candidate) or f'{key} --mode {candidate}'}" for candidate in supported
    )
    return (
        f"TPC-DI on {key} is supported in {' and '.join(EXECUTION_MODE_LABELS[item] for item in supported)} mode only "
        f"({selectors}); {EXECUTION_MODE_LABELS.get(execution_mode, execution_mode)} mode is not supported."
    )


def scale_limit_warning(
    benchmark_id: str, scale_factor: float, platform: str | None, mode: str | None = None
) -> str | None:
    if not platform or normalize_tpc_benchmark_id(benchmark_id) != "tpcdi":
        return None
    key, execution_mode = tpcdi_selector(*tpcdi_target(platform, mode, benchmark_id))
    profile = profile_for(key, execution_mode)
    if profile is None or not profile.admitted or profile.largest_scale_passed is None:
        return None
    if scale_factor <= profile.largest_scale_passed:
        return None
    return (
        f"TPC-DI on {key} in {EXECUTION_MODE_LABELS[execution_mode]} mode has passed up to scale factor "
        f"{profile.largest_scale_passed:g}; scale factor {scale_factor:g} is larger and has not passed, "
        "so the run may run out of memory or time."
    )


def tpcdi_refusal(
    *,
    platform: str | None = None,
    phases: str | Iterable[str] | None = None,
    iterations: int | None = None,
    official: bool = False,
    mode: str | None = None,
) -> str | None:
    if platform is not None:
        platform_message = platform_refusal(platform, mode)
        if platform_message is not None:
            return platform_message
    if official:
        return TPCDI_OFFICIAL_REFUSAL
    if any(name not in TPCDI_PHASES for name in _phase_names(phases)):
        return TPCDI_PHASES_REFUSAL
    if iterations is not None and iterations > 1:
        return TPCDI_ITERATIONS_REFUSAL
    return None
