from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from benchbox.cli.main import main
from benchbox.core.tpcdi.etl import historical, incremental, staging
from benchbox.utils.clock import mono_time

steps: list[list] = []
counts: list[list] = []
count = staging._count
run_step = staging.run_step


def timed_count(connection, table):
    started = mono_time()
    found = count(connection, table)
    counts.append([table, found, mono_time() - started])
    return found


def recorded_step(connection, step, *args, **kwargs):
    result = run_step(connection, step, *args, **kwargs)
    steps.append([step.name, step.table, result.rows])
    return result


def report(directory: Path) -> None:
    found = json.loads((directory / "probe.json").read_text(encoding="utf-8"))
    for path in directory.glob("results/**/*.json"):
        block = json.loads(path.read_text(encoding="utf-8")).get("benchmark", {}).get("tpcdi")
        if block:
            times = block["timing"]["monotonic_seconds"]
            audit = block["audit"]
            print(
                "TIMING",
                directory.parent.name,
                json.dumps(times),
                "total",
                round(sum(times.values()), 1),
                "audit",
                f"{audit['tests_ok']}/{audit['tests_total']}",
                "counts",
                len(found["counts"]),
                "count_seconds",
                round(sum(seconds for _, _, seconds in found["counts"]), 1),
                "steps",
                len(found["steps"]),
            )


def compare(directories: list[Path]) -> None:
    runs = {
        path.parent.name: json.loads((path / "probe.json").read_text(encoding="utf-8"))["steps"] for path in directories
    }
    first = next(iter(runs.values()))
    for name, found in runs.items():
        different = [(a, b) for a, b in zip(first, found) if a != b]
        print("STEPS", name, "rows", len(found), "zero_rows", sum(row[2] == 0 for row in found), "differs", different)
    if any(found != first for found in runs.values()):
        raise SystemExit("per-step counts differ between runs")


if __name__ == "__main__":
    if sys.argv[1] == "report":
        report(Path(sys.argv[2]))
    elif sys.argv[1] == "compare":
        compare([Path(argument) for argument in sys.argv[2:]])
    else:
        staging._count = timed_count
        staging.run_step = historical.run_step = incremental.run_step = recorded_step
        target = Path(os.environ["PROBE_OUT"])
        sys.argv = ["benchbox", *sys.argv[1:]]
        try:
            main()
        finally:
            target.write_text(json.dumps({"steps": steps, "counts": counts}), encoding="utf-8")
