#!/usr/bin/env python3
from __future__ import annotations

import calendar
import json
import os
import re
import sys
import time
import urllib.request
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchbox.cli.app import main as benchbox_main
from benchbox.core.tpcdi import benchmark, platform_power

UI = "http://localhost:4040/api/v1/applications"
NATIVE = re.compile(r"Transformer\b")
PASS_THROUGH = re.compile(r"InputIteratorTransformer|WholeStageCodegenTransformer")
SPARK = re.compile(
    r"^(Filter|Project|HashAggregate|ObjectHashAggregate|SortAggregate|Sort|SortMergeJoin|BroadcastHashJoin|"
    r"ShuffledHashJoin|BroadcastNestedLoopJoin|CartesianProduct|Window|WindowGroupLimit|Expand|Generate|Limit|"
    r"Union|TakeOrderedAndProject|Scan (csv|parquet|text|json)\b.*|BatchScan\b.*)$"
)
WINDOWS: dict[str, tuple[float, float]] = {}


def windowed(label: str, call: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.time()
        try:
            return call(*args, **kwargs)
        finally:
            WINDOWS[label] = (started, time.time())

    return wrapper


def get(path: str) -> Any:
    with urllib.request.urlopen(f"{UI}{path}", timeout=300) as response:
        return json.load(response)


def executions() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for application in get(""):
        offset = 0
        while batch := get(f"/{application['id']}/sql?details=true&planDescription=true&offset={offset}&length=200"):
            found.extend(batch)
            offset += len(batch)
    return found


def label_at(stamp: float) -> str | None:
    for label in ("audit", "power"):
        started, ended = WINDOWS.get(label, (0.0, 0.0))
        if int(started) <= stamp <= ended:
            return "audit" if label == "audit" else "etl"
    return None


def report(path: Path) -> None:
    rows = []
    for execution in executions():
        if "_delta_log" in execution.get("planDescription", ""):
            continue
        stamp = calendar.timegm(time.strptime(execution["submissionTime"][:19], "%Y-%m-%dT%H:%M:%S"))
        native: list[str] = []
        spark: list[str] = []
        for node in execution.get("nodes", []):
            name = re.sub(r"^\^\s*|\s*\(\d+\)$", "", node["nodeName"]).strip()
            if NATIVE.search(name) and not PASS_THROUGH.search(name):
                native.append(name)
            elif SPARK.match(name):
                spark.append(name)
        label = label_at(stamp)
        if label and (native or spark):
            rows.append({"part": label, "native": native, "spark": spark, "milliseconds": execution["duration"]})
    shares: dict[str, Any] = {}
    for label in ("etl", "audit"):
        chosen = [row for row in rows if row["part"] == label]
        native_count = sum(len(row["native"]) for row in chosen)
        spark_count = sum(len(row["spark"]) for row in chosen)
        shares[label] = {
            "executions": dict(
                Counter("velox" if not r["spark"] else "spark" if not r["native"] else "mixed" for r in chosen)
            ),
            "native_operators": native_count,
            "spark_operators": spark_count,
            "native_share": native_count / max(native_count + spark_count, 1),
            "spark_operator_names": dict(Counter(n for r in chosen for n in r["spark"]).most_common()),
        }
    path.write_text(json.dumps({"windows": WINDOWS, "shares": shares}, indent=1), encoding="utf-8")
    print(json.dumps(shares, indent=1))


def main(*argv: str) -> int:
    platform_power.execute_tpcdi_power_test = windowed("power", platform_power.execute_tpcdi_power_test)
    benchmark.run_audit = windowed("audit", benchmark.run_audit)
    try:
        sys.argv = ["benchbox", *argv]
        benchbox_main()
    except SystemExit as exc:
        return int(exc.code or 0)
    finally:
        report(Path(os.environ["EVIDENCE"]) / "native-share.json")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
