from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import (
    EXECUTION_DATAFRAME,
    EXECUTION_SQL,
    TPCDIPlatformProfile,
    profile_for,
)

TPCDI_PHASES = ("generate", "load", "power")
TPCDI_SESSION_SCOPE = "tpcdi session"
HARNESS_REQUIRED_MECHANISM = "harness_required"

EXECUTION_MODE_LABELS = {EXECUTION_SQL: "SQL", EXECUTION_DATAFRAME: "DataFrame"}

TPCDI_CANDIDATE_ENV = "BENCHBOX_TPCDI_CANDIDATE"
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


def _selectable(profile: TPCDIPlatformProfile) -> bool:
    return profile.admitted or os.environ.get(TPCDI_CANDIDATE_ENV) == profile.platform


def tpcdi_runtime(adapter: Any) -> TPCDIRuntime:
    from benchbox.core.run_service import RunRefusedError

    factory = getattr(adapter, "tpcdi_hooks", None)
    hooks = factory() if callable(factory) else None
    profile = profile_for(hooks.platform) if hooks is not None else None
    if profile is None or not _selectable(profile):
        raise RunRefusedError(TPCDI_PLATFORM_REFUSAL)
    _record_harness_settings(adapter, hooks)
    return TPCDIRuntime(profile, hooks)


def tpcdi_selector(platform: str, mode: str | None = None) -> tuple[str, str]:
    from benchbox.core.platform_manifest import get_all_platform_aliases, get_platform_alias_modes
    from benchbox.core.platform_registry import PlatformRegistry

    name = platform.strip().lower()
    implied_mode = get_platform_alias_modes("cli").get(name)
    canonical = PlatformRegistry.resolve_platform_name(get_all_platform_aliases().get(name, name))
    return canonical, mode or implied_mode or EXECUTION_SQL


def _supported_selector(key: str, execution_mode: str) -> str:
    from benchbox.core.platform_manifest import get_all_platform_aliases, get_platform_alias_modes

    if execution_mode == EXECUTION_SQL:
        return key
    implied = get_platform_alias_modes("cli")
    aliases = get_all_platform_aliases()
    return next((name for name, mode in implied.items() if mode == execution_mode and aliases[name] == key), key)


def platform_refusal(platform: str, mode: str | None = None) -> str | None:
    key, execution_mode = tpcdi_selector(platform, mode)
    profile = profile_for(key)
    if profile is None or not _selectable(profile):
        return TPCDI_PLATFORM_REFUSAL
    if profile.execution_mode != execution_mode:
        return (
            f"TPC-DI on {key} is supported in {EXECUTION_MODE_LABELS[profile.execution_mode]} mode only "
            f"(--platform {_supported_selector(key, profile.execution_mode)}); "
            f"{EXECUTION_MODE_LABELS.get(execution_mode, execution_mode)} mode is not supported."
        )
    return None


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
