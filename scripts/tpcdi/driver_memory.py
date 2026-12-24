#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

PAUSE = re.compile(r"GC\(\d+\) Pause (\w+).*? (\d+)M->(\d+)M\((\d+)M\)")


def command_line(pid: str) -> bytes:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def status(pid: str) -> dict[str, str]:
    try:
        lines = Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    return dict(line.split(":", 1) for line in lines if ":" in line)


def sample(stop: threading.Event, drivers: dict[str, int]) -> None:
    while not stop.wait(1):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            command = command_line(entry)
            if b"org.apache.spark.deploy.SparkSubmit" not in command or b"org.apache.spark.launcher.Main" in command:
                continue
            found = status(entry)
            parent = found.get("PPid", "").strip()
            if "VmHWM" not in found or b"org.apache.spark.deploy.SparkSubmit" in command_line(parent):
                continue
            drivers[entry] = max(drivers.get(entry, 0), int(found["VmHWM"].split()[0]))


def heap(log: Path) -> dict[str, object]:
    pauses = PAUSE.findall(log.read_text(encoding="utf-8", errors="replace"))
    full = [int(after) for kind, _, after, _ in pauses if kind == "Full"]
    return {
        "pauses": len(pauses),
        "full_collections": len(full),
        "peak_used_mb": max((int(before) for _, before, _, _ in pauses), default=0),
        "peak_after_collection_mb": max((int(after) for _, _, after, _ in pauses), default=0),
        "peak_after_full_collection_mb": max(full, default=0),
        "peak_committed_mb": max((int(size) for *_, size in pauses), default=0),
        "max_capacity": re.findall(r"Heap Max Capacity: (\S+)", log.read_text(encoding="utf-8", errors="replace"))[:1],
    }


def main(out: Path, command: list[str]) -> int:
    logs = out.with_suffix(".gc")
    logs.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ, SPARK_SUBMIT_OPTS=f"-Xlog:gc*=info:file={logs}/gc-%p.log")
    stop = threading.Event()
    drivers: dict[str, int] = {}
    sampler = threading.Thread(target=sample, args=(stop, drivers), daemon=True)
    sampler.start()
    status_code = subprocess.run(command, env=environment).returncode
    stop.set()
    sampler.join()
    report = {
        "exit": status_code,
        "driver_peak_resident_kb": drivers,
        "driver_heap": {log.stem.removeprefix("gc-"): heap(log) for log in sorted(logs.glob("gc-*.log"))},
    }
    out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print("DRIVER-MEMORY", json.dumps(report))
    return status_code


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve(), sys.argv[3:]))
