from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.tuning.applied_ledger import FAILED, NOOP
from benchbox.core.tuning.modes import NOTUNING

SAME = "same"
DIFFERENT = "different"
UNKNOWN = "unknown"

_NOTHING_APPLIED = frozenset({NOOP, FAILED})


def _block(data: Any, key: str) -> Mapping[str, Any]:
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def recorded_tuning(data: Mapping[str, Any]) -> dict[str, Any]:
    tuning = _block(_block(data, "platform"), "tuning")
    return {
        "mode": _block(data, "execution").get("tuning_mode"),
        "source": tuning.get("tuning_source"),
        "requested_config_hash": tuning.get("requested_config_hash") or tuning.get("hash"),
        "applied_ledger_hash": tuning.get("applied_ledger_hash"),
        "validation_status": tuning.get("validation_status"),
    }


def _describe(side: Mapping[str, Any]) -> str:
    if not (side["mode"] or side["requested_config_hash"] or side["applied_ledger_hash"]):
        return "not recorded"
    parts = [str(side["mode"] or "mode not recorded")]
    if side["requested_config_hash"]:
        parts.append(f"config {str(side['requested_config_hash'])[:12]}")
    if side["applied_ledger_hash"]:
        parts.append(f"applied statements {str(side['applied_ledger_hash'])[:12]}")
    elif side["validation_status"] in _NOTHING_APPLIED:
        parts.append(f"nothing applied ({side['validation_status']})")
    return ", ".join(parts)


def _requested_status(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> str:
    hashes = (baseline["requested_config_hash"], current["requested_config_hash"])
    if all(hashes):
        return SAME if hashes[0] == hashes[1] else DIFFERENT
    modes = (baseline["mode"], current["mode"])
    if not all(modes):
        return UNKNOWN
    if modes[0] == modes[1]:
        return SAME if modes[0] == NOTUNING else UNKNOWN
    return DIFFERENT if NOTUNING in modes or not any(hashes) else UNKNOWN


def _applied_status(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> str:
    hashes = (baseline["applied_ledger_hash"], current["applied_ledger_hash"])
    if all(hashes):
        return SAME if hashes[0] == hashes[1] else DIFFERENT
    if not any(hashes):
        return SAME
    if baseline["mode"] == current["mode"] == NOTUNING:
        return SAME
    silent = current if hashes[0] else baseline
    return DIFFERENT if silent["validation_status"] in _NOTHING_APPLIED else UNKNOWN


def check_tuning_compatibility(baseline_data: Mapping[str, Any], current_data: Mapping[str, Any]) -> dict[str, Any]:
    baseline, current = recorded_tuning(baseline_data), recorded_tuning(current_data)
    statuses = {_requested_status(baseline, current)}
    if _block(baseline_data, "platform").get("name") == _block(current_data, "platform").get("name"):
        statuses.add(_applied_status(baseline, current))
    status = next(candidate for candidate in (DIFFERENT, UNKNOWN, SAME) if candidate in statuses)
    sides = f"(baseline: {_describe(baseline)}; current: {_describe(current)})"
    warnings = {
        SAME: None,
        DIFFERENT: (
            f"Results used different tuning {sides}; changes may come from the tuning rather than "
            "from the engine or release."
        ),
        UNKNOWN: (
            f"The results do not record enough to tell whether they used the same tuning {sides}; "
            "changes may come from the tuning."
        ),
    }
    return {"status": status, "warning": warnings[status], "baseline": baseline, "current": current}
