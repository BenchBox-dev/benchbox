#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PASS = "pass"
FAIL_MEMORY = "fail: memory over budget"
FAIL_WALL = "fail: wall time over budget"
FAIL_NO_LEGACY = "fail: wall time over budget, no legacy median"
FAIL_SLOWER = "fail: wall time over budget, not faster than legacy"
PASS_FASTER = "pass: wall time over budget, faster than legacy"
FAIL_NO_RESULTS = "fail: no results"


@dataclass(frozen=True)
class Cell:
    benchmark: str
    scale: float
    fmt: str
    budget_wall_s: float
    native_wall_s: float
    legacy_wall_s: float | None
    memory_met: bool
    verdict: str

    @property
    def passed(self) -> bool:
        return self.verdict.startswith("pass")


def legacy_median(legacy: dict[str, Any] | None, benchmark: str, scale: float) -> float | None:
    if not legacy:
        return None
    generate = legacy.get("results", {}).get(f"sf{scale:g}", {}).get(benchmark, {}).get("generate", {})
    median = generate.get("median_wall_s")
    if generate.get("status") != "ok" or isinstance(median, bool) or not isinstance(median, (int, float)):
        return None
    return float(median)


def verdict_for(memory_met: bool, wall_met: bool, native: float, legacy: float | None) -> str:
    if not memory_met:
        return FAIL_MEMORY
    if wall_met:
        return PASS
    if legacy is None:
        return FAIL_NO_LEGACY
    return PASS_FASTER if native < legacy else FAIL_SLOWER


def judge_cell(benchmark: str, row: dict[str, Any], legacy: dict[str, Any] | None) -> Cell:
    native = float(row["median_wall_s"])
    budget_wall = float(row["budget_wall_s"])
    memory_met = max(row["runs_peak_rss_mib"]) <= float(row["budget_peak_rss_mib"])
    legacy_wall = legacy_median(legacy, benchmark, float(row["scale"]))
    verdict = verdict_for(memory_met, native <= budget_wall, native, legacy_wall)
    return Cell(benchmark, float(row["scale"]), row["format"], budget_wall, native, legacy_wall, memory_met, verdict)


def load_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def judge(results_dir: Path, benchmarks: list[str], legacy: dict[str, Any] | None) -> tuple[list[Cell], list[str]]:
    cells: list[Cell] = []
    missing: list[str] = []
    for benchmark in benchmarks:
        data = load_json(results_dir / f"{benchmark}.json")
        rows = data.get("results") if data else None
        if not rows:
            missing.append(benchmark)
            continue
        cells.extend(judge_cell(benchmark, row, legacy) for row in rows)
    return cells, missing


def fmt_legacy(value: float | None) -> str:
    return "missing" if value is None else f"{value:g}"


def render(cells: list[Cell], missing: list[str]) -> str:
    lines = [
        "| Benchmark | SF | Format | Budget wall s | Native median wall s | Legacy median wall s | Verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in cells:
        lines.append(
            f"| {c.benchmark} | {c.scale:g} | {c.fmt} | {c.budget_wall_s:g} | {c.native_wall_s:g} "
            f"| {fmt_legacy(c.legacy_wall_s)} | {c.verdict} |"
        )
    lines.extend(f"| {name} | | | | | | {FAIL_NO_RESULTS} |" for name in missing)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Judge released-wheel budget cells with the same-runner wall-time rule."
    )
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--benchmarks", nargs="+", required=True)
    args = parser.parse_args(argv)
    cells, missing = judge(args.results_dir, args.benchmarks, load_json(args.legacy))
    sys.stdout.write(render(cells, missing))
    return 0 if not missing and all(c.passed for c in cells) else 1


if __name__ == "__main__":
    raise SystemExit(main())
