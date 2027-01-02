from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

RESERVE = 20
MAX_AGE_SECONDS = 900


@dataclass(frozen=True)
class Capacity:
    remaining: float | None = None
    blocked: str = ""
    reset: str = ""

    def eligible(self) -> bool:
        return not self.blocked and self.remaining is not None and self.remaining >= RESERVE

    def summary(self) -> str:
        if self.blocked:
            return self.blocked
        return "unknown" if self.remaining is None else f"{self.remaining:g}% remaining"


def select_provider(claude: Capacity, codex: Capacity) -> str:
    if codex.eligible() and (not claude.eligible() or (codex.remaining or 0) > (claude.remaining or 0)):
        return "codex"
    if claude.eligible() or (claude.remaining is None and not claude.blocked):
        return "claude"
    raise ValueError("no eligible subscription capacity; check limits and CLI authentication before retrying")


def _number(value: object) -> bool:
    return type(value) in (int, float)


def claude_capacity(report: dict, now_ms: float) -> Capacity:
    fetched = report.get("fetchedAt")
    fresh = _number(fetched) and 0 <= now_ms - fetched <= MAX_AGE_SECONDS * 1000
    inactive = report.get("metadata", {}).get("inactiveSharedGates", [])
    gates = {window: 100.0 for window in ("5h", "7d") if isinstance(inactive, list) and window in inactive}
    limits = report.get("limits")
    if not isinstance(limits, list):
        return Capacity()
    resets = []
    complete = fresh
    limited = False
    extra = False
    for limit in limits:
        if not isinstance(limit, dict):
            complete = False
            continue
        key = limit.get("id")
        if key == "anthropic:extra":
            extra = True
            continue
        scope = limit.get("scope")
        if (
            key not in ("anthropic:5h", "anthropic:7d")
            or not isinstance(scope, dict)
            or scope.get("shared") is not True
        ):
            continue
        name = key.split(":")[1]
        window, amount = limit.get("window"), limit.get("amount")
        reset = window.get("resetsAt") if isinstance(window, dict) else None
        fraction = amount.get("remainingFraction") if isinstance(amount, dict) else None
        status = limit.get("status")
        if _number(reset) and reset <= now_ms:
            complete = False
            continue
        valid_reset = _number(reset) and now_ms < reset <= now_ms + 7 * 86400000
        if status in ("exhausted", "throttled", "rate_limited"):
            limited = True
            if fresh and valid_reset and fraction == 0:
                resets.append(reset)
        if name in gates or not valid_reset or status not in ("ok", "warning", "exhausted"):
            complete = False
        if _number(fraction) and 0 <= fraction <= 1:
            gates[name] = min(gates.get(name, 100.0), fraction * 100)
        else:
            complete = False
    if limited:
        reset_at = datetime.fromtimestamp(max(resets) / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC") if resets else ""
        return Capacity(0, "shared usage exhausted", reset_at)
    if extra:
        return Capacity(blocked="extra usage enabled")
    remaining = min(gates.values(), default=100.0)
    if remaining < RESERVE or (complete and len(gates) == 2):
        return Capacity(remaining)
    return Capacity()


def codex_capacity(data: dict, now: float) -> Capacity:
    limits = data.get("rateLimits")
    if not isinstance(limits, dict) or limits.get("limitId") != "codex":
        return Capacity()
    credits = limits.get("credits")
    if not isinstance(credits, dict) or credits.get("hasCredits") is not False or credits.get("unlimited") is not False:
        return Capacity(blocked="credit-free usage unverified")
    if (
        data.get("ordinaryUsageAllowed") is not True
        or limits.get("rateLimitReachedType")
        or limits.get("spendControlReached")
    ):
        return Capacity(blocked="included usage unavailable")
    windows = [limits.get("primary")]
    if limits.get("secondary") is not None:
        windows.append(limits["secondary"])
    remaining = {}
    for window in windows:
        if not isinstance(window, dict):
            return Capacity()
        minutes = window.get("windowDurationMins")
        used = window.get("usedPercent")
        reset = window.get("resetsAt")
        if (
            minutes not in (300, 10080)
            or minutes in remaining
            or not _number(used)
            or not 0 <= used <= 100
            or not _number(reset)
            or not now < reset <= now + minutes * 60 + 60
        ):
            return Capacity()
        remaining[minutes] = 100 - used
    if 10080 not in remaining:
        return Capacity()
    return Capacity(min(remaining.values()))


def _request(proc: subprocess.Popen[bytes], index: int, method: str, params: dict) -> dict:
    assert proc.stdin and proc.stdout
    proc.stdin.write(json.dumps({"id": index, "method": method, "params": params}).encode() + b"\n")
    proc.stdin.flush()
    for line in proc.stdout:
        message = json.loads(line)
        if not isinstance(message, dict) or "error" in message:
            raise ValueError
        if "id" not in message:
            continue
        if message["id"] != index or not isinstance(message.get("result"), dict):
            raise ValueError
        return message["result"]
    raise ValueError


def codex_usage(deadline: float) -> Capacity:
    from benchbox.utils.process_group import kill_process_group

    if monotonic() >= deadline:
        return Capacity()
    with subprocess.Popen(
        ["codex", "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        timer = threading.Timer(max(0, deadline - monotonic()), kill_process_group, args=(proc,))
        timer.start()
        try:
            _request(proc, 1, "initialize", {"clientInfo": {"name": "benchbox", "version": "1"}})
            assert proc.stdin
            proc.stdin.write(b'{"method":"initialized"}\n')
            account = _request(proc, 2, "account/read", {"refreshToken": False})
            if (account.get("account") or {}).get("type") != "chatgpt":
                return Capacity(blocked="ChatGPT subscription required")
            result = _request(proc, 3, "account/rateLimits/read", {"excludeResetCreditDetails": True})
            if monotonic() >= deadline:
                return Capacity()
            return codex_capacity(result, datetime.now(UTC).timestamp())
        finally:
            timer.cancel()
            timer.join()
            if proc.poll() is None:
                kill_process_group(proc)
