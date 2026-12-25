#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import compare_cross_engine
import compare_warehouses
import show_audit


def run(log: Path, command: Callable[[list[str]], int], *arguments: str) -> int:
    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        try:
            code = command(list(arguments))
        except SystemExit as error:
            code = int(error.code or 0)
    log.write_text(output.getvalue(), encoding="utf-8")
    print(output.getvalue()[-6000:], flush=True)
    print(f"{log.name} exit {code}", flush=True)
    return code


def matrix(evidence: Path) -> int:
    export = evidence / "sf0.01/duckdb/export"
    return run(
        evidence / "matrix.log",
        compare_warehouses.main,
        str(export),
        "--audit-only",
        "--broken-matrix",
        "--audit-platform",
        "databend",
        "--json",
        str(evidence / "matrix.json"),
    )


def compare(evidence: Path, scale: str) -> int:
    directory = evidence / f"sf{scale}"
    run(directory / "audit.log", show_audit.main, str(directory / "duckdb"), str(directory / "databend"))
    comparison = run(
        directory / "comparison.log",
        compare_cross_engine.main,
        str(directory / "duckdb/export"),
        str(directory / "databend/export"),
    )
    rows = json.loads((directory / "databend/audit-rows.json").read_text(encoding="utf-8"))
    wrong = [row for row in rows if row["result"] != "OK"]
    exited = (directory / "databend/exit.txt").read_text(encoding="utf-8").strip() == "exit 0"
    print(f"SF{scale}: audit rows {len(rows)}, not OK {len(wrong)}, comparison exit {comparison}, run clean {exited}")
    return 0 if exited and rows and not wrong and comparison == 0 else 1


def attempt(evidence: Path, scale: str) -> int:
    sf = evidence / f"sf{scale}"
    container = subprocess.check_output(
        ["docker", "compose", "-f", os.environ["COMPOSE"], "ps", "-q"], text=True
    ).strip()
    memory = subprocess.check_output(
        [
            "docker",
            "exec",
            container,
            "sh",
            "-c",
            "cat /sys/fs/cgroup/memory.peak; grep -E '^(anon|file) ' /sys/fs/cgroup/memory.stat",
        ],
        text=True,
    )
    (sf / "server-memory.txt").write_text(f"server cgroup memory.peak bytes {memory}", encoding="utf-8")
    print(memory, flush=True)
    for path in sorted([*sf.glob("*/client-memory.txt"), *sf.glob("*/time.txt")]):
        lines = path.read_text(encoding="utf-8").splitlines()
        print(path, [line.strip() for line in lines if "peak" in line or "Maximum" in line])
    proof = run(
        sf / "audit-proof.log",
        compare_warehouses.main,
        str(sf / "duckdb/export"),
        "--audit-only",
        "--audit-platform",
        "databend",
        "--json",
        str(sf / "audit-proof.json"),
    )
    return compare(evidence, scale) or proof


def main(argv: list[str]) -> int:
    evidence = Path(os.environ["EVIDENCE"])
    if argv[0] == "matrix":
        return matrix(evidence)
    if argv[0] == "compare":
        return compare(evidence, argv[1])
    return attempt(evidence, argv[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
