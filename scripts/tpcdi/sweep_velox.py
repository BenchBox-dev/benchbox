#!/usr/bin/env python3
from __future__ import annotations

import calendar
import json
import re
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

import sweep_statements
from branch_dialect_utils import union_branch_texts
from pyspark.sql import SparkSession

from benchbox.core.tpcdi import audit
from benchbox.platforms.pyspark.sql_adapter import PySparkSQLAdapter

UI = "http://localhost:4040/api/v1/applications"
NATIVE = re.compile(r"Transformer\b")
PASS_THROUGH = re.compile(r"InputIteratorTransformer|WholeStageCodegenTransformer")
SPARK = re.compile(
    r"^(Project|Filter|HashAggregate|SortAggregate|ObjectHashAggregate|SortMergeJoin|BroadcastHashJoin|"
    r"ShuffledHashJoin|BroadcastNestedLoopJoin|CartesianProduct|Sort|Window|WindowGroupLimit|Expand|Generate|"
    r"Union|TakeOrderedAndProject|Scan (csv|parquet|text|json)\b.*|BatchScan\b.*)$"
)
ENTERED: list[tuple[float, str]] = []


def engine() -> tuple[Any, Any]:
    connection = SparkSession.builder.remote("sc://localhost:50051").create()
    connection.sql("CREATE DATABASE IF NOT EXISTS tpcdi_sweep")
    connection.sql("USE tpcdi_sweep")
    return PySparkSQLAdapter(table_format="delta").tpcdi_hooks(), connection


def audit_statements(profile: Any) -> list[str]:
    (statement,) = audit.load_appendix_sql("audit", profile=profile).statements()
    return union_branch_texts(statement, profile.dialect)


def get(path: str) -> Any:
    with urllib.request.urlopen(f"{UI}{path}", timeout=300) as response:
        return json.load(response)


def executions() -> list[dict[str, Any]]:
    application = get("")[0]["id"]
    found: list[dict[str, Any]] = []
    while True:
        page = get(f"/{application}/sql?details=true&planDescription=true&offset={len(found)}&length=200")
        if not page:
            return found
        found.extend(page)


def unit_at(stamp: float) -> str:
    unit = "setup"
    for entered, name in ENTERED:
        if entered > stamp:
            break
        unit = name
    return unit


def fallback(report: Path) -> None:
    rows = []
    for execution in executions():
        if "_delta_log" in execution.get("planDescription", ""):
            continue
        stamp = calendar.timegm(time.strptime(execution["submissionTime"][:19], "%Y-%m-%dT%H:%M:%S"))
        stamp += int(execution["submissionTime"][20:23]) / 1000
        names = [node["nodeName"].lstrip("^").strip() for node in execution.get("nodes", [])]
        names = [re.sub(r"^\(\d+\)\s*", "", name) for name in names]
        native = [name for name in names if NATIVE.search(name) and not PASS_THROUGH.search(name)]
        spark = [name for name in names if SPARK.match(name)]
        if not native and not spark:
            continue
        rows.append(
            {
                "unit": unit_at(stamp),
                "milliseconds": execution["duration"],
                "native": native,
                "spark": spark,
                "plan": execution.get("planDescription", "")[:20000],
            }
        )
    shares: dict[str, Any] = {}
    for label, prefix in (("all", ""), ("etl", "batch"), ("audit", "audit:")):
        chosen = [row for row in rows if row["unit"].startswith(prefix)]
        kinds = Counter("velox" if not row["spark"] else "spark" if not row["native"] else "mixed" for row in chosen)
        time_by_kind: Counter[str] = Counter()
        for row in chosen:
            kind = "velox" if not row["spark"] else "spark" if not row["native"] else "mixed"
            time_by_kind[kind] += row["milliseconds"]
        native = sum(len(row["native"]) for row in chosen)
        spark = sum(len(row["spark"]) for row in chosen)
        shares[label] = {
            "executions": dict(kinds),
            "milliseconds": dict(time_by_kind),
            "native_operators": native,
            "spark_operators": spark,
            "spark_operator_names": dict(Counter(name for row in chosen for name in row["spark"]).most_common()),
            "native_operator_names": dict(Counter(name for row in chosen for name in row["native"]).most_common()),
        }
    report.write_text(json.dumps({"shares": shares, "executions": rows}, indent=1), encoding="utf-8")
    print(json.dumps(shares, indent=1))


def main(report: str) -> int:
    enter = sweep_statements.Sweep.enter

    def entered(sweep: Any, unit: str) -> None:
        ENTERED.append((time.time(), unit))
        enter(sweep, unit)

    sweep_statements.Sweep.enter = entered
    sweep_statements.AUDIT_STATEMENTS[0] = audit_statements
    sweep_statements.ENGINES["velox"] = engine
    sweep_statements.PROFILES["velox"] = "pyspark"
    try:
        return sweep_statements.main("velox", report)
    finally:
        fallback(Path(report).with_name("fallback.json"))


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
