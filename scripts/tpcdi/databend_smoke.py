#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from benchbox.cli.app import main as benchbox_main

BENCHMARKS = (
    "tpch",
    "ssb",
    "clickbench",
    "amplab",
    "h2odb",
    "coffeeshop",
    "joinorder_synthetic",
    "read_primitives",
    "write_primitives",
    "transaction_primitives",
    "metadata_primitives",
)


def run_one(benchmark: str, directory: Path) -> int:
    os.environ["BENCHBOX_RESULTS_DIR"] = str(directory / benchmark)
    sys.argv = [
        "benchbox",
        "run",
        "--platform",
        "databend",
        "--benchmark",
        benchmark,
        "--scale",
        "0.01",
        "--phases",
        "generate,load,power",
        "--non-interactive",
        "--timeout",
        "900",
        "--platform-option",
        "host=localhost",
        "--platform-option",
        "username=benchbox",
        "--platform-option",
        "password=benchbox",
        "--platform-option",
        "ssl=false",
        "--platform-option",
        f"database=smoke_{benchmark}",
    ]
    try:
        benchbox_main()
    except SystemExit as error:
        return int(error.code or 0)
    except Exception as error:
        print(f"{benchmark}: {type(error).__name__}: {error}")
        return 1
    return 0


def main(output: str) -> int:
    directory = Path(output)
    summary = []
    for benchmark in BENCHMARKS:
        code = run_one(benchmark, directory)
        line = {"benchmark": benchmark, "exit": code}
        for path in sorted((directory / benchmark).rglob("*.json")):
            if "plan" in path.name or "tuning" in path.name:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if "summary" in data:
                line.update(validation=data["summary"].get("validation"), queries=data["summary"].get("queries"))
        print("SMOKE", json.dumps(line), flush=True)
        summary.append(line)
    (directory / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
