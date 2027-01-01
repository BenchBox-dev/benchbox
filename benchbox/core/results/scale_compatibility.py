from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any


def recorded_scale(data: Mapping[str, Any]) -> float | None:
    benchmark = data.get("benchmark")
    value = benchmark.get("scale_factor") if isinstance(benchmark, Mapping) else None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return value if isinstance(value, float) and math.isfinite(value) else None


def check_scale_compatibility(baseline_data: Mapping[str, Any], current_data: Mapping[str, Any]) -> dict[str, Any]:
    baseline, current = recorded_scale(baseline_data), recorded_scale(current_data)
    warning = None
    if baseline is None or current is None:
        status = "unknown"
    elif baseline == current:
        status = "same"
    else:
        status = "different"
        warning = (
            f"Results used different scale factors (baseline: {baseline}; current: {current}). "
            "Timing differences may reflect the amount of data processed."
        )
    return {"status": status, "warning": warning, "baseline": baseline, "current": current}
