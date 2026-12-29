from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from benchbox.utils.clock import elapsed_seconds, mono_time

TIMINGS_FILE = "step-timings.json"

_entries: list[dict[str, Any]] = []
_nested: list[float] = []
_step: list[str] = []


def reset() -> None:
    _entries.clear()
    _nested.clear()
    _step.clear()


@contextmanager
def step(name: str) -> Iterator[None]:
    _step.append(name)
    try:
        yield
    finally:
        _step.pop()


def add(part: str, seconds: float, name: str | None = None) -> dict[str, Any]:
    entry = {"phase": None, "step": name or (_step[-1] if _step else ""), "part": part, "seconds": seconds}
    _entries.append(entry)
    return entry


@contextmanager
def timed(part: str) -> Iterator[dict[str, Any]]:
    entry = add(part, 0.0)
    _nested.append(0.0)
    started = mono_time()
    try:
        yield entry
    finally:
        total = elapsed_seconds(started)
        entry["seconds"] = total - _nested.pop()
        if _nested:
            _nested[-1] += total


def close_phase(phase: str) -> None:
    for entry in _entries:
        if entry["phase"] is None:
            entry["phase"] = phase


def write(directory: Path) -> None:
    close_phase("export")
    (directory / TIMINGS_FILE).write_text(json.dumps(_entries, indent=1) + "\n", encoding="utf-8")
