#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "reader_tests", Path(__file__).parents[2] / "tests/integration/core/test_tpcdi_concurrent_reader_visibility.py"
)

FORMS = {
    "databend": (
        "SELECT DATE '2000-01-01' < DATE '2001-01-01' - INTERVAL '100 YEAR' OR FALSE",
        "SELECT DATE '2000-01-01' < DATE '2001-01-01' - (INTERVAL '100 YEAR') OR FALSE",
        "SELECT DATE '2000-01-01' < DATE '2001-01-01' - TO_INTERVAL('100 year') OR FALSE",
        "SELECT CONCAT('a', COALESCE(CAST(NULL AS INT), ''))",
        "SELECT CONCAT('a', COALESCE(CAST(CAST(NULL AS INT) AS VARCHAR), ''))",
    ),
    "firebolt": (
        "SELECT REGEXP_EXTRACT('/Batch2/a.txt', 'Batch([0-9]+)', 1)",
        "SELECT REGEXP_EXTRACT('/Batch2/a.txt', 'Batch([0-9]+)', '', 1)",
        "SELECT CAST('1' AS SMALLINT)",
        "SELECT CAST('1' AS INTEGER)",
        "SELECT CAST(1.5 AS DECIMAL(8, 2)) > CAST(1.25 AS DECIMAL(8, 2)) * 2",
        "SELECT CAST(1.5 AS DECIMAL(38, 4)) > CAST(CAST(1.25 AS DECIMAL(8, 2)) * 2 AS DECIMAL(38, 4))",
        "SELECT ROUND(CAST(10 AS DECIMAL(15, 2)) / CAST(3 AS DECIMAL(12, 0)), 2) - CAST(1.5 AS DECIMAL(10, 2))",
        "SELECT CAST(ROUND(CAST(10 AS DECIMAL(15, 2)) / CAST(3 AS DECIMAL(12, 0)), 2) AS DECIMAL(38, 4))"
        " - CAST(CAST(1.5 AS DECIMAL(10, 2)) AS DECIMAL(38, 4))",
    ),
}


def main(platform: str, report: str) -> int:
    tests = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = tests
    SPEC.loader.exec_module(tests)
    hooks, connection = getattr(tests, f"{platform}_engine")()
    results = []
    for sql in FORMS[platform]:
        try:
            outcome = str(hooks.execute(connection, sql).fetchall())
        except Exception as error:
            outcome = f"{type(error).__name__}: {' '.join(str(error).split())[:300]}"
        results.append({"sql": sql, "outcome": outcome})
        print(sql, "->", outcome, flush=True)
    Path(report).write_text(json.dumps(results, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
