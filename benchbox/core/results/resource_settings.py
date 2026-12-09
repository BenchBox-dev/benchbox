from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.platform_config import adapter_capability

RESOURCE_FIELDS: tuple[str, ...] = ("thread_limit", "memory_limit")
RECORDED_NOT_APPLIED_NOTE = "recorded, not applied by this platform"


def _written_by_applied_only_writer(raw_config: Mapping[str, Any], honored: frozenset[str]) -> bool:
    return all(raw_config.get(field) is None or field in honored for field in RESOURCE_FIELDS)


def resource_settings(platform_name: str, raw_config: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_config, Mapping):
        return {}
    applied_defaults = adapter_capability(platform_name, "applied_system_defaults")
    effective_fields = adapter_capability(platform_name, "effective_config_fields")
    honored = applied_defaults | effective_fields
    reports_effective_values = _written_by_applied_only_writer(raw_config, honored)
    settings: dict[str, dict[str, Any]] = {}
    for field in RESOURCE_FIELDS:
        value = raw_config.get(field)
        if value is None:
            continue
        is_applied = field in applied_defaults or (field in effective_fields and reports_effective_values)
        settings[field] = {
            "value": value,
            "applied": is_applied,
            "note": None if is_applied else RECORDED_NOT_APPLIED_NOTE,
        }
    return settings
