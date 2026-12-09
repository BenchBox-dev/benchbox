from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.platform_config import applied_system_defaults

RESOURCE_FIELDS: tuple[str, ...] = ("thread_limit", "memory_limit")
RECORDED_NOT_APPLIED_NOTE = "recorded, not applied by this platform"


def resource_settings(platform_name: str, raw_config: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_config, Mapping):
        return {}
    applied = applied_system_defaults(platform_name)
    settings: dict[str, dict[str, Any]] = {}
    for field in RESOURCE_FIELDS:
        value = raw_config.get(field)
        if value is None:
            continue
        is_applied = field in applied
        settings[field] = {
            "value": value,
            "applied": is_applied,
            "note": None if is_applied else RECORDED_NOT_APPLIED_NOTE,
        }
    return settings
