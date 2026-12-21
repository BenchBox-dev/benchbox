from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from benchbox.core.tpc_spec import refresh_functions_enabled


def redshift_attachment_requested(
    platform: str | None, table_mode: str | None, options: Mapping[str, Any] | None = None
) -> bool:
    if (platform or "").strip().lower() != "redshift" or (table_mode or "").strip().lower() != "external":
        return False
    settings = options or {}
    action = settings.get("external_table_action") or (settings.get("options") or {}).get("external_table_action")
    return action is None or str(action).strip().lower() == "attach"


def validate_redshift_attachment(
    options: Mapping[str, Any],
    *,
    phases: Iterable[str] = (),
    platform_config: Mapping[str, Any] | None = None,
    benchmark: Any = None,
    stats_reset: bool | None = None,
) -> None:
    settings = platform_config or {}
    platform_options = settings.get("options") or options.get("platform_options") or {}
    conflicts = sorted(set(phases) & {"generate", "maintenance", "qualify", "statistics"})
    if options.get("force_regenerate"):
        conflicts.append("force regeneration")
    if options.get("force_upload") or settings.get("force_upload") or platform_options.get("force_upload"):
        conflicts.append("force upload")
    if (
        options.get("gather_statistics")
        or settings.get("gather_statistics")
        or platform_options.get("gather_statistics")
    ):
        conflicts.append("statistics collection")
    if refresh_functions_enabled(options, benchmark):
        conflicts.append("refresh functions")
    if stats_reset or settings.get("stats_reset") or platform_options.get("stats_reset"):
        conflicts.append("statistics reset")
    if options.get("tuning_enabled") or settings.get("tuning_enabled") or platform_options.get("tuning_enabled"):
        conflicts.append("tuning")
    if any(settings.get(key) or platform_options.get(key) for key in ("force", "force_recreate")):
        conflicts.append("force recreation")
    if conflicts:
        raise ValueError(f"Redshift external attachment is read-only; incompatible request: {', '.join(conflicts)}")
