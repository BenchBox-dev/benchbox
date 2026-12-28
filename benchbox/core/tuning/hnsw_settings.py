from __future__ import annotations

import difflib
from collections.abc import Mapping
from typing import Any

HNSW_SETTING_NAMES = ("ef_construction", "ef_search", "m")
HNSW_SETTINGS_MECHANISM = "hnsw_settings"
HNSW_BENCHMARK_ID = "vector_search"
HNSW_SETTING_RANGES: dict[str, dict[str, tuple[int, int]]] = {
    "duckdb": {"ef_construction": (1, 10_000), "ef_search": (1, 10_000), "m": (2, 100)},
    "postgresql": {"ef_construction": (4, 1000), "ef_search": (1, 1000), "m": (2, 100)},
}
_PGVECTOR_DEFAULTS = {"ef_construction": 64, "m": 16}


def canonicalize_hnsw_settings(raw: Any) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("Invalid 'hnsw_settings' map: expected a mapping of HNSW setting name to integer")
    for name, value in raw.items():
        if name not in HNSW_SETTING_NAMES:
            suggestions = difflib.get_close_matches(str(name).lower(), HNSW_SETTING_NAMES, n=1)
            hint = f"; did you mean '{suggestions[0]}'?" if suggestions else ""
            raise ValueError(
                f"Invalid 'hnsw_settings' map: '{name}' is not one of {', '.join(HNSW_SETTING_NAMES)}{hint}"
            )
        if type(value) is not int or value < 1:
            raise ValueError(f"Invalid 'hnsw_settings' map: '{name}' must be a positive integer, not {value!r}")
    return dict(sorted(raw.items()))


def hnsw_settings_errors(settings: Mapping[str, int], platform_key: str, benchmark_id: str | None) -> list[str]:
    if not settings:
        return []
    if benchmark_id not in (None, HNSW_BENCHMARK_ID):
        return [f"'hnsw_settings' apply only to Vector Search Q5, not to benchmark '{benchmark_id}'"]
    ranges = HNSW_SETTING_RANGES.get(platform_key)
    if ranges is None:
        return [
            f"'hnsw_settings' cannot be applied on platform '{platform_key}': only "
            f"{' and '.join(HNSW_SETTING_RANGES)} have a verified Vector Search Q5 index"
        ]
    errors = []
    for name, value in settings.items():
        lower, upper = ranges[name]
        reason = ""
        if platform_key == "postgresql" and name == "ef_search":
            from benchbox.core.vector_search.workload import QUERIES

            lower = QUERIES["Q5"].k
            reason = f"; Q5 needs {lower} neighbors"
        if not lower <= value <= upper:
            errors.append(
                f"'hnsw_settings' {name}={value} is outside the {platform_key} range {lower} to {upper}{reason}"
            )
    if platform_key == "postgresql" and not errors:
        build = {**_PGVECTOR_DEFAULTS, **settings}
        if build["ef_construction"] < 2 * build["m"]:
            errors.append(
                f"'hnsw_settings' ef_construction={build['ef_construction']} must be at least twice "
                f"m={build['m']} on postgresql"
            )
    return errors
