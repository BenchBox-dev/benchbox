from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.results.scale_compatibility import recorded_scale

_OTHER_TABLE_FORMATS = frozenset({"delta", "ducklake", "hudi", "iceberg", "vortex"})


def _section(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    return value if isinstance(value, Mapping) else {}


def _source_identity(data: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    benchmark = _section(data, "benchmark")
    return (
        benchmark.get("id"),
        recorded_scale(data),
        benchmark.get("data_generation_source_hash") or benchmark.get("data_generation_hash"),
    )


def _input_layout(data: Mapping[str, Any]) -> dict[str, Any]:
    config = _section(data, "config")
    recorded = config.get("table_format")
    if _section(data, "benchmark").get("data_generation_source_hash"):
        input_format = "Parquet"
    else:
        input_format = recorded if recorded in _OTHER_TABLE_FORMATS else "text"
    return {
        "input_format": input_format,
        "codec": config.get("table_format_compression"),
        "queried_file_layout": config.get("queried_file_layout"),
    }


def input_layout_difference(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any] | None:
    if _source_identity(baseline) != _source_identity(current):
        return None
    layouts = {"baseline": _input_layout(baseline), "current": _input_layout(current)}
    warning = (
        f"Results used different input file layouts (input {layouts['baseline']['input_format']} against "
        f"{layouts['current']['input_format']}) of the same source data. "
        "Timing deltas include the effect of the format, codec and file layout."
    )
    return {"input_layout": layouts, "warning": warning}
