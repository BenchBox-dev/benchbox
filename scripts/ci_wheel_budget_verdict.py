#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.datagen_wheel_limits import LINUX, plain_limit

PASS = "pass"
FAIL_WALL = "fail: wall time over budget"
FAIL_MEMORY = "fail: memory over budget"
FAIL_NO_RESULTS = "fail: no results"
FAIL_MISSING_CELL = "fail: expected cell not measured"
FAIL_HARNESS = "fail: harness exited abnormally"
FAIL_INVALID = "fail: measurement not a positive finite number"
FAIL_NO_LIMIT = "fail: no approved limit"
HARNESS_VERDICT_CODES = {"0", "1"}


def load_rows(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("results") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else []


def harness_codes(results_dir: Path) -> dict[str, str]:
    path = results_dir / "status.tsv"
    if not path.is_file():
        return {}
    pairs = (line.split("\t") for line in path.read_text(encoding="utf-8").splitlines() if line)
    return {pair[0]: pair[1].strip() for pair in pairs if len(pair) == 2}


def approved_limit(benchmark: str, row: dict[str, Any]) -> tuple[float, int] | None:
    return plain_limit(benchmark, LINUX, float(row["scale"]), row["format"])


def measured(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def cell_verdict(benchmark: str, row: dict[str, Any]) -> str:
    rss = row["runs_peak_rss_mib"]
    if not rss or not all(map(measured, [*rss, row["median_wall_s"]])):
        return FAIL_INVALID
    limit = approved_limit(benchmark, row)
    if limit is None:
        return FAIL_NO_LIMIT
    wall_limit, rss_limit = limit
    if not max(rss) <= rss_limit:
        return FAIL_MEMORY
    return PASS if float(row["median_wall_s"]) <= wall_limit else FAIL_WALL


def judge(
    results_dir: Path, benchmarks: list[str], expected: set[tuple[float, str]]
) -> tuple[list[tuple[str, dict[str, Any], str]], list[str]]:
    cells: list[tuple[str, dict[str, Any], str]] = []
    problems: list[str] = []
    codes = harness_codes(results_dir)
    for benchmark in benchmarks:
        rows = load_rows(results_dir / f"{benchmark}.json")
        if not rows:
            problems.append(f"{benchmark}: {FAIL_NO_RESULTS}")
            continue
        if codes.get(benchmark) not in HARNESS_VERDICT_CODES:
            problems.append(f"{benchmark}: {FAIL_HARNESS}")
        seen = {(float(row["scale"]), row["format"]) for row in rows}
        problems.extend(f"{benchmark} SF{scale:g} {fmt}: {FAIL_MISSING_CELL}" for scale, fmt in sorted(expected - seen))
        cells.extend((benchmark, row, cell_verdict(benchmark, row)) for row in rows)
    return cells, problems


def render(cells: list[tuple[str, dict[str, Any], str]], problems: list[str]) -> str:
    lines = [
        "| Benchmark | SF | Format | Linux budget wall s | Native median wall s | Verdict |",
        "|---|---|---|---|---|---|",
    ]
    for benchmark, row, verdict in cells:
        limit = approved_limit(benchmark, row)
        lines.append(
            f"| {benchmark} | {float(row['scale']):g} | {row['format']} | {f'{limit[0]:g}' if limit else 'none'} "
            f"| {float(row['median_wall_s']):g} | {verdict} |"
        )
    lines.extend(f"| {problem} | | | | | fail |" for problem in problems)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Judge released-wheel budget cells: memory and Linux wall time are strict."
    )
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--benchmarks", nargs="+", required=True)
    parser.add_argument("--scales", nargs="+", type=float, required=True)
    parser.add_argument("--formats", nargs="+", required=True)
    args = parser.parse_args(argv)
    expected = {(scale, fmt) for scale in args.scales for fmt in args.formats}
    cells, problems = judge(args.results_dir, args.benchmarks, expected)
    sys.stdout.write(render(cells, problems))
    failed = problems or any(verdict.startswith("fail") for _, _, verdict in cells)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
