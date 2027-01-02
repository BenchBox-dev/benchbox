from __future__ import annotations

import os
from typing import Any, NamedTuple

import psutil

from benchbox.utils.clock import elapsed_seconds, mono_time

_BUSY_FIELDS = ("user", "nice", "system", "irq", "softirq", "steal")


class CpuReading(NamedTuple):
    taken_at: float
    machine_seconds: float
    benchbox_seconds: float


def _machine_seconds() -> float:
    times = psutil.cpu_times()
    return sum(getattr(times, field, 0.0) for field in _BUSY_FIELDS)


def _benchbox_seconds() -> float:
    own = os.times()
    total = own.user + own.system + own.children_user + own.children_system
    for child in psutil.Process().children(recursive=True):
        try:
            times = child.cpu_times()
        except psutil.Error:
            continue
        total += times.user + times.system + times.children_user + times.children_system
    return total


def read_cpu() -> CpuReading | None:
    try:
        return CpuReading(mono_time(), _machine_seconds(), _benchbox_seconds())
    except (psutil.Error, OSError):
        return None


def cpu_use_since(start: CpuReading | None, *, engine_in_process_tree: bool) -> dict[str, Any] | None:
    end = read_cpu()
    if start is None or end is None:
        return None
    return {
        "duration_seconds": elapsed_seconds(start.taken_at, end.taken_at),
        "machine_cpu_seconds": max(end.machine_seconds - start.machine_seconds, 0.0),
        "benchbox_cpu_seconds": max(end.benchbox_seconds - start.benchbox_seconds, 0.0),
        "engine_in_process_tree": engine_in_process_tree,
    }
