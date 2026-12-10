from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any, Final

from benchbox.core.platform_config import adapter_capability

RESOURCE_FIELDS: tuple[str, ...] = ("thread_limit", "memory_limit")
RECORDED_NOT_APPLIED_NOTE = "recorded, not applied by this platform"
EFFECTIVE_VALUE_WRITER_FIRST_RUN_DATE: Final = date(2026, 12, 9)


def _recorded_effective_values(run_timestamp: Any) -> bool:
    if not (isinstance(run_timestamp, str) and len(run_timestamp) >= 10):
        return False
    try:
        return date.fromisoformat(run_timestamp[:10]) >= EFFECTIVE_VALUE_WRITER_FIRST_RUN_DATE
    except ValueError:
        return False


def resource_settings(
    platform_name: str, raw_config: Mapping[str, Any] | None, run_timestamp: Any = None
) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_config, Mapping):
        return {}
    applied_defaults = adapter_capability(platform_name, "applied_system_defaults")
    effective_fields = (
        adapter_capability(platform_name, "effective_config_fields")
        if _recorded_effective_values(run_timestamp)
        else frozenset()
    )
    settings: dict[str, dict[str, Any]] = {}
    for field in RESOURCE_FIELDS:
        value = raw_config.get(field)
        if value is None:
            continue
        is_applied = field in applied_defaults or field in effective_fields
        settings[field] = {
            "value": value,
            "applied": is_applied,
            "note": None if is_applied else RECORDED_NOT_APPLIED_NOTE,
        }
    return settings
