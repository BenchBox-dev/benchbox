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
FAIL_MISSING_CELL = "fail: expected cell not measured"
FAIL_HARNESS = "fail: harness exited abnormally"
FAIL_HARNESS_DISAGREES = "fail: harness exit disagrees with its cells"
FAIL_RUNNER_CLASS = "fail: legacy baseline ran on a different runner class"
RUNNER_KEYS = ("host_class", "cpu", "cpus")
HARNESS_VERDICT_CODES = {"0", "1"}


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
    wall_met = native <= budget_wall
    verdict = verdict_for(memory_met, wall_met, native, legacy_wall)
    if memory_met and wall_met and not row["met"]:
        verdict = FAIL_HARNESS_DISAGREES
    return Cell(benchmark, float(row["scale"]), row["format"], budget_wall, native, legacy_wall, memory_met, verdict)


def load_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def runner_class(path: Path) -> tuple[str, ...] | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    values = {key: value.strip() for key, _, value in (line.partition(": ") for line in lines)}
    found = tuple(values.get(key, "") for key in RUNNER_KEYS)
    return found if all(found) else None


def same_runner_class(native_host: Path, legacy_host: Path) -> bool:
    native = runner_class(native_host)
    return native is not None and native == runner_class(legacy_host)


def harness_codes(results_dir: Path) -> dict[str, str]:
    path = results_dir / "status.tsv"
    if not path.is_file():
        return {}
    pairs = (line.split("\t") for line in path.read_text(encoding="utf-8").splitlines() if line)
    return {pair[0]: pair[1].strip() for pair in pairs if len(pair) == 2}


def judge(
    results_dir: Path,
    benchmarks: list[str],
    legacy: dict[str, Any] | None,
    expected: set[tuple[float, str]],
) -> tuple[list[Cell], list[str]]:
    cells: list[Cell] = []
    problems: list[str] = []
    codes = harness_codes(results_dir)
    for benchmark in benchmarks:
        data = load_json(results_dir / f"{benchmark}.json")
        rows = data.get("results") if data else None
        if not rows:
            problems.append(f"{benchmark}: {FAIL_NO_RESULTS}")
            continue
        code = codes.get(benchmark)
        if code not in HARNESS_VERDICT_CODES:
            problems.append(f"{benchmark}: {FAIL_HARNESS}")
        elif (code == "0") != all(row["met"] for row in rows):
            problems.append(f"{benchmark}: {FAIL_HARNESS_DISAGREES}")
        seen = {(float(row["scale"]), row["format"]) for row in rows}
        problems.extend(f"{benchmark} SF{scale:g} {fmt}: {FAIL_MISSING_CELL}" for scale, fmt in sorted(expected - seen))
        cells.extend(judge_cell(benchmark, row, legacy) for row in rows)
    return cells, problems


def fmt_legacy(value: float | None) -> str:
    return "missing" if value is None else f"{value:g}"


def render(cells: list[Cell], problems: list[str]) -> str:
    lines = [
        "| Benchmark | SF | Format | Budget wall s | Native median wall s | Legacy median wall s | Verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in cells:
        lines.append(
            f"| {c.benchmark} | {c.scale:g} | {c.fmt} | {c.budget_wall_s:g} | {c.native_wall_s:g} "
            f"| {fmt_legacy(c.legacy_wall_s)} | {c.verdict} |"
        )
    lines.extend(f"| {problem} | | | | | | fail |" for problem in problems)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Judge released-wheel budget cells with the same-runner wall-time rule."
    )
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--benchmarks", nargs="+", required=True)
    parser.add_argument("--scales", nargs="+", type=float, required=True)
    parser.add_argument("--formats", nargs="+", required=True)
    args = parser.parse_args(argv)
    expected = {(scale, fmt) for scale in args.scales for fmt in args.formats}
    legacy = load_json(args.legacy)
    if legacy is not None and not same_runner_class(args.results_dir / "host.txt", args.legacy.parent / "host.txt"):
        legacy = None
    cells, problems = judge(args.results_dir, args.benchmarks, legacy, expected)
    sys.stdout.write(render(cells, problems))
    return 0 if not problems and all(c.passed for c in cells) else 1


if __name__ == "__main__":
    raise SystemExit(main())
