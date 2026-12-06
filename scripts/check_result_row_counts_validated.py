from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from benchbox.core.results.query_status import has_failed_query_validation, row_counts_checked

UNCHECKED_PREFIX = "reference data differs"


def _is_measurement(query: dict) -> bool:
    return (
        str(query.get("run_type") or "measurement").strip().lower() == "measurement"
        and query.get("test_type") != "maintenance"
    )


def check(result_path: Path) -> list[str]:
    queries = json.loads(result_path.read_text(encoding="utf-8")).get("queries")
    rows = [query for query in queries if isinstance(query, dict)] if isinstance(queries, list) else []
    statuses: Counter[str] = Counter()
    unchecked: Counter[str] = Counter()
    missing = 0
    for query in rows:
        validation = query.get("row_count_validation")
        if not isinstance(validation, dict):
            missing += _is_measurement(query)
            continue
        status = str(validation.get("status") or "").strip().upper()
        statuses[status] += 1
        warning = str(validation.get("warning") or "")
        if status == "SKIPPED" and warning.startswith(UNCHECKED_PREFIX):
            unchecked[warning.split(". Actual rows returned", 1)[0]] += 1

    problems = []
    if not row_counts_checked(queries):
        problems.append(
            f"row counts were not checked against the reference "
            f"(statuses: {dict(statuses) or 'none recorded'}; measurement rows without evidence: {missing})"
        )
    if has_failed_query_validation(queries):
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
