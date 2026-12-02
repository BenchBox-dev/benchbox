from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

UNCHECKED_PREFIX = "reference data differs"


def row_count_statuses(result: dict) -> tuple[Counter[str], Counter[str]]:
    statuses: Counter[str] = Counter()
    unchecked: Counter[str] = Counter()
    for query in result.get("queries") or ():
        validation = query.get("row_count_validation") if isinstance(query, dict) else None
        if not isinstance(validation, dict):
            continue
        status = str(validation.get("status"))
        statuses[status] += 1
        warning = str(validation.get("warning") or "")
        if status == "SKIPPED" and warning.startswith(UNCHECKED_PREFIX):
            unchecked[warning.split(". Actual rows returned", 1)[0]] += 1
    return statuses, unchecked


def check(result_path: Path) -> list[str]:
    statuses, unchecked = row_count_statuses(json.loads(result_path.read_text(encoding="utf-8")))
    problems = []
    if statuses["PASSED"] == 0:
        problems.append(f"no row count was validated as PASSED (statuses: {dict(statuses) or 'none recorded'})")
    if statuses["FAILED"]:
        problems.append(f"{statuses['FAILED']} row counts FAILED")
    for reason, count in unchecked.items():
        problems.append(f"{count} rows were not checked against the reference: {reason}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail unless a result's row counts were checked against the shared reference and passed."
    )
    parser.add_argument("result", type=Path)
    args = parser.parse_args(argv)
    problems = check(args.result)
    for problem in problems:
        print(f"::error::{args.result.name}: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"{args.result.name}: row counts validated against the reference")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
