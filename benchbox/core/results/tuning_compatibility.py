from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.tuning.applied_ledger import FAILED, NOOP
from benchbox.core.tuning.modes import NOTUNING

SAME = "same"
DIFFERENT = "different"
UNKNOWN = "unknown"

_NO_STATEMENTS = "no statements"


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
        "database_reused": _block(_block(data, "phases"), "data_loading").get("database_reused"),
    }


def _describe(side: Mapping[str, Any]) -> str:
    if not (side["mode"] or side["requested_config_hash"] or side["applied_ledger_hash"]):
        return "not recorded"
    parts = [str(side["mode"] or "mode not recorded")]
    if side["requested_config_hash"]:
        parts.append(f"config {str(side['requested_config_hash'])[:12]}")
    if side["applied_ledger_hash"]:
        parts.append(f"applied statements {str(side['applied_ledger_hash'])[:12]}")
    elif side["validation_status"] == NOOP:
        parts.append("no applied statements")
    if side["validation_status"] == FAILED:
        parts.append("tuning failed")
    if side["database_reused"]:
        parts.append("reused database")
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
    return DIFFERENT if NOTUNING in modes else UNKNOWN


def _proven_statements(side: Mapping[str, Any]) -> str | None:
    if side["database_reused"] is not False or side["validation_status"] == FAILED:
        return None
    if side["applied_ledger_hash"]:
        return str(side["applied_ledger_hash"])
    return _NO_STATEMENTS if side["validation_status"] == NOOP else None


def _applied_status(baseline: Mapping[str, Any], current: Mapping[str, Any], *, same_engine: bool) -> str:
    statements = (_proven_statements(baseline), _proven_statements(current))
    if None in statements:
        untuned = baseline["mode"] == current["mode"] == NOTUNING
        return SAME if untuned and set(statements) <= {None, _NO_STATEMENTS} else UNKNOWN
    if statements[0] == statements[1]:
        return SAME
    return DIFFERENT if same_engine or _NO_STATEMENTS in statements else SAME


def _tuning_status(baseline: Mapping[str, Any], current: Mapping[str, Any], *, same_engine: bool) -> str:
    requested = _requested_status(baseline, current)
    applied = _applied_status(baseline, current, same_engine=same_engine)
    if DIFFERENT in (requested, applied):
        return DIFFERENT
    return applied if requested == SAME else UNKNOWN


def check_tuning_compatibility(baseline_data: Mapping[str, Any], current_data: Mapping[str, Any]) -> dict[str, Any]:
    baseline, current = recorded_tuning(baseline_data), recorded_tuning(current_data)
    engines = [_block(data, "platform").get("name") for data in (baseline_data, current_data)]
    status = _tuning_status(baseline, current, same_engine=engines[0] == engines[1])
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
