from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

RESERVE = 20
MAX_AGE = 300


def select_provider(claude: float | None, codex: float | None) -> str:
    if codex is not None and codex >= RESERVE and (claude is None or codex > claude):
        return "codex"
    if claude is None or claude >= RESERVE:
        return "claude"
    raise ValueError("no provider has sufficient known subscription capacity")


def remaining(windows: list, used: str, reset: str, now: float) -> float | None:
    available = []
    for window in windows:
        if not isinstance(window, dict):
            return None
        percentage = window.get(used)
        expires = window.get(reset)
        if type(percentage) not in (int, float) or not 0 <= percentage <= 100:
            return None
        if type(expires) not in (int, float) or not expires > now:
            return None
        available.append(100 - percentage)
    return min(available, default=None)


def claude_remaining() -> float | None:
    path = os.environ.get("BENCHBOX_CLAUDE_USAGE_FILE")
    if not path:
        return None
    try:
        source = Path(path)
        now = time.time()
        age = now - source.stat().st_mtime
        data = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        windows = [data.get("five_hour"), data.get("seven_day")]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for window in windows:
        headroom = remaining([window], "used_percentage", "resets_at", now)
        if headroom is not None and headroom < RESERVE:
            return headroom
    if not 0 <= age <= MAX_AGE:
        return None
    return remaining(windows, "used_percentage", "resets_at", now)


async def codex_remaining() -> float | None:
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        "--stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdin and proc.stdout
    try:
        init = {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "benchbox", "version": "1"}}}
        proc.stdin.write(json.dumps(init).encode() + b"\n")
        async for line in proc.stdout:
            event = json.loads(line)
            if not isinstance(event, dict) or "error" in event:
                return None
            if event.get("id") == 1:
                proc.stdin.write(b'{"method":"initialized"}\n')
                proc.stdin.write(
                    b'{"id":2,"method":"account/rateLimits/read","params":{"excludeResetCreditDetails":true}}\n'
                )
            elif event.get("id") == 2:
                return codex_capacity(event["result"], time.time())
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


def codex_capacity(data: dict, now: float) -> float | None:
    if not isinstance(data, dict) or data.get("ordinaryUsageAllowed") is not True:
        return None
    limits = data.get("rateLimits")
    if not isinstance(limits, dict) or limits.get("limitId") != "codex" or limits.get("spendControlReached"):
        return None
    if limits.get("rateLimitReachedType"):
        return None
    windows = [limits.get("primary")]
    if limits.get("secondary") is not None:
        windows.append(limits["secondary"])
    return remaining(windows, "usedPercent", "resetsAt", now)


async def automatic_provider() -> str:
    try:
        codex = await asyncio.wait_for(codex_remaining(), timeout=8)
    except (OSError, TimeoutError, ValueError, KeyError):
        codex = None
    return select_provider(claude_remaining(), codex)
