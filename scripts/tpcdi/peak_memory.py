from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path


def command(pid: str) -> bytes:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def high_water_kb(pid: str) -> int:
    try:
        lines = Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    return next((int(line.split()[1]) for line in lines if line.startswith("VmHWM")), 0)


def sample(stop: threading.Event, peaks: dict[str, dict[str, int]]) -> None:
    while not stop.wait(0.5):
        for pid in filter(str.isdigit, os.listdir("/proc")):
            argv = command(pid)
            if b"org.apache.spark.deploy.SparkSubmit" in argv and b"org.apache.spark.launcher.Main" not in argv:
                kind = "jvm"
            elif b"benchbox\0run\0" in argv or b"pyspark.daemon" in argv:
                kind = "python_worker" if b"pyspark.daemon" in argv else "python"
            else:
                continue
            peaks[kind][pid] = max(peaks[kind].get(pid, 0), high_water_kb(pid))


def main(arguments: list[str]) -> int:
    stop = threading.Event()
    peaks: dict[str, dict[str, int]] = {"jvm": {}, "python": {}, "python_worker": {}}
    sampler = threading.Thread(target=sample, args=(stop, peaks), daemon=True)
    sampler.start()
    started = os.times().elapsed
    status = subprocess.run(arguments).returncode
    seconds = os.times().elapsed - started
    stop.set()
    sampler.join()
    report = {kind: max(found.values(), default=0) for kind, found in peaks.items()}
    print("PEAK-KB", json.dumps(report), "WALL-SECONDS", round(seconds, 1), "EXIT", status)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
