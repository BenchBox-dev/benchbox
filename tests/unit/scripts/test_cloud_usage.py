from __future__ import annotations

import pytest

from scripts.cloud_usage import Capacity, claude_capacity, codex_capacity, select_provider

pytestmark = [pytest.mark.unit, pytest.mark.fast]
NOW = 1700000000


@pytest.mark.parametrize(
    ("claude", "codex", "expected"),
    [
        (19.99, 20, "codex"),
        (20, 19.99, "claude"),
        (20, 20, "claude"),
        (20, 20.01, "codex"),
        (20.01, 20, "claude"),
        (None, 20, "codex"),
        (None, None, "claude"),
        (None, 19.99, "claude"),
        (75, None, "claude"),
    ],
)
def test_auto_uses_best_available_capacity(claude, codex, expected):
    assert select_provider(Capacity(claude), Capacity(codex)) == expected


@pytest.mark.parametrize("other", [None, 0, 19.99])
def test_reserve_or_known_limit_stops_dispatch(other):
    with pytest.raises(ValueError, match="no eligible"):
        select_provider(Capacity(19.99), Capacity(other))
    with pytest.raises(ValueError, match="no eligible"):
        select_provider(Capacity(blocked="unavailable"), Capacity(other))


def _gate(name, fraction):
    return {
        "id": f"anthropic:{name}",
        "scope": {"shared": True},
        "status": "ok",
        "amount": {"remainingFraction": fraction},
        "window": {"resetsAt": NOW * 1000 + 60000},
    }


@pytest.fixture
def report():
    return {"metadata": {}, "fetchedAt": NOW * 1000, "limits": [_gate("5h", 0.4), _gate("7d", 0.76)]}


@pytest.fixture
def data():
    return {
        "ordinaryUsageAllowed": True,
        "rateLimits": {
            "limitId": "codex",
            "credits": {"hasCredits": False, "unlimited": False},
            "primary": {"usedPercent": 20, "resetsAt": NOW + 300, "windowDurationMins": 300},
            "secondary": {"usedPercent": 65, "resetsAt": NOW + 86400, "windowDurationMins": 10080},
        },
    }


def test_multiple_windows_and_explicitly_inactive_gates(report, data):
    report["limits"].append(_gate("7d:fable", 0))
    assert select_provider(claude_capacity(report, NOW * 1000), codex_capacity(data, NOW)) == "claude"
    report["limits"].pop(0)
    assert select_provider(claude_capacity(report, NOW * 1000), codex_capacity(data, NOW)) == "codex"
    report["metadata"]["inactiveSharedGates"] = ["5h"]
    assert claude_capacity(report, NOW * 1000).remaining == 76
    limits = data["rateLimits"]
    limits["primary"] = limits.pop("secondary")
    assert codex_capacity(data, NOW).remaining == 35


@pytest.mark.parametrize("case", ["partial", "expired", "stale", "future", "bad-value", "duplicate"])
def test_unverified_claude_windows_never_outrank_known_capacity(report, case):
    if case == "partial":
        report["limits"].pop()
    elif case == "expired":
        report["limits"][0]["window"]["resetsAt"] = NOW * 1000
    elif case == "stale":
        report["fetchedAt"] -= 900001
    elif case == "future":
        report["fetchedAt"] += 1
    elif case == "duplicate":
        report["limits"].append(_gate("7d", 0.8))
    else:
        report["limits"][0]["amount"]["remainingFraction"] = True
    assert select_provider(claude_capacity(report, NOW * 1000), Capacity(20)) == "codex"


@pytest.mark.parametrize("status", ["throttled", "exhausted", "ok"])
def test_incomplete_claude_usage_cannot_hide_low_headroom(report, status):
    report["limits"] = [_gate("7d", 0.1)]
    report["limits"][0]["status"] = status
    report["fetchedAt"] -= 1000000
    with pytest.raises(ValueError, match="no eligible"):
        select_provider(claude_capacity(report, NOW * 1000), Capacity())


@pytest.mark.parametrize(
    "case",
    [
        "credits",
        "unlimited",
        "absent",
        "restricted",
        "expired",
        "partial",
        "wrong-pool",
        "throttled",
        "NaN",
        "bool",
        "missing-usage",
        "unknown-window",
    ],
)
def test_codex_never_routes_on_unverified_capacity(data, case):
    limits = data["rateLimits"]
    if case == "credits":
        limits["credits"]["hasCredits"] = True
    elif case == "unlimited":
        limits["credits"]["unlimited"] = True
    elif case == "absent":
        del limits["credits"]
    elif case == "restricted":
        data["ordinaryUsageAllowed"] = False
    elif case == "expired":
        limits["secondary"]["resetsAt"] = NOW
    elif case == "partial":
        del limits["secondary"]
    elif case == "wrong-pool":
        limits["limitId"] = "other"
    elif case == "throttled":
        limits["rateLimitReachedType"] = "weekly"
    elif case == "unknown-window":
        limits["primary"]["windowDurationMins"] = 1
    elif case == "missing-usage":
        del data["ordinaryUsageAllowed"]
    else:
        limits["primary"]["usedPercent"] = True if case == "bool" else float("nan")
    assert select_provider(Capacity(20), codex_capacity(data, NOW)) == "claude"
