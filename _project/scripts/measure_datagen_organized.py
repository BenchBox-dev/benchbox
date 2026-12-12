from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CASES: dict[str, tuple[str, str, list[tuple[str, str]], dict]] = {
    "ssb": (
        "benchbox.core.ssb.benchmark:SSBBenchmark",
        "lineorder",
        [("lo_orderdate", "asc"), ("lo_orderkey", "asc")],
        {},
    ),
    "tpch_skew": (
        "benchbox.core.tpch_skew.benchmark:TPCHSkewBenchmark",
        "orders",
        [("o_orderdate", "asc"), ("o_orderkey", "asc")],
        {},
    ),
    "h2odb": ("benchbox.core.h2odb.benchmark:H2OBenchmark", "trips", [("pickup_datetime", "asc")], {}),
    "vector_search": (
        "benchbox.core.vector_search.benchmark:VectorSearchBenchmark",
        "vectors",
        [("category", "asc"), ("id", "asc")],
        {},
    ),
    "coffeeshop": (
        "benchbox.core.coffeeshop.benchmark:CoffeeShopBenchmark",
        "order_lines",
        [("order_time", "asc"), ("order_id", "asc")],
        {},
    ),
    "clickbench": (
        "benchbox.core.clickbench.benchmark:ClickBenchBenchmark",
        "hits",
        [("CounterID", "asc"), ("WatchID", "asc")],
        {},
    ),
    "joinorder_synthetic": (
        "benchbox.core.joinorder_synthetic.benchmark:JoinOrderSyntheticBenchmark",
        "title",
        [("production_year", "asc"), ("id", "asc")],
        {},
    ),
    "amplab": (
        "benchbox.core.amplab.benchmark:AMPLabBenchmark",
        "uservisits",
        [("visitDate", "asc"), ("sourceIP", "asc")],
        {},
    ),
    "tsbs_devops": (
        "benchbox.core.tsbs_devops.benchmark:TSBSDevOpsBenchmark",
        "cpu",
        [("time", "asc"), ("hostname", "asc")],
        {},
    ),
}

PLAIN_ROWS = {
    "tpch_skew": {1.0: (10.0, 1536), 10.0: (100.0, 2048)},
    "amplab": {1.0: (10.0, 512), 10.0: (100.0, 1024)},
    "joinorder_synthetic": {1.0: (10.0, 512), 10.0: (100.0, 1024)},
}
DEFAULT_PLAIN_ROWS = {1.0: (6.0, 512), 10.0: (60.0, 1024)}
ORGANIZED_FACTOR = 2


def organized_row(case: str, scale: float) -> tuple[float, int]:
    wall, rss = PLAIN_ROWS.get(case, DEFAULT_PLAIN_ROWS)[scale]
    return wall * ORGANIZED_FACTOR, rss * ORGANIZED_FACTOR


CHILD = """
import importlib, json, resource, sys, time
from pathlib import Path
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.utils.native_datagen import PARQUET_ROW_GROUP_ROWS, bind_datagen_backend
import benchbox_datagen
target, table, sort, scale, out = sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), float(sys.argv[4]), sys.argv[5]
module, name = target.split(":")
cls = getattr(importlib.import_module(module), name)
layout = DataOrganizationConfig(
    table_configs={table: [SortColumn(c, SortOrder.ASC if o == "asc" else SortOrder.DESC) for c, o in sort]},
    compression="none",
    row_group_size=PARQUET_ROW_GROUP_ROWS,
)
benchmark = cls(scale_factor=scale, output_dir=out, data_organization=layout)
backend = sys.argv[6]
bind_datagen_backend(benchmark, backend, benchbox_datagen.__version__ if backend == "native" else None)
start = time.monotonic()
benchmark.generate_data()
wall = time.monotonic() - start
peak = max(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
if sys.platform != "darwin":
    peak *= 1024
size = sum(p.stat().st_size for p in Path(out).rglob("*.parquet"))
print(json.dumps({"wall_s": wall, "peak_rss_mib": peak / (1 << 20), "parquet_bytes": size}))
"""


def run_child(case: str, scale: float, workdir: Path, backend: str, timeout: float) -> dict:
    target, table, sort, _ = CASES[case]
    out = Path(tempfile.mkdtemp(prefix="organized-", dir=workdir))
    try:
        try:
            completed = subprocess.run(
                [sys.executable, "-c", CHILD, target, table, json.dumps(sort), str(scale), str(out), backend],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"failed": f"timed out after {timeout:.0f} s"}
        if completed.returncode != 0:
            return {"failed": f"exit {completed.returncode}: {completed.stderr.strip().splitlines()[-1:]}"}
        return json.loads(completed.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(out, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", action="append", choices=sorted(CASES))
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--scales", type=float, nargs="+", default=[1.0])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--backend", choices=["native", "legacy"], default="native")
    parser.add_argument("--timeout", type=float, default=7200.0)
    args = parser.parse_args()
    workdir = Path(args.workdir)
    report: dict = {
        "host": {
            "platform": platform.platform(),
            "cpus": os.cpu_count(),
            "python": sys.version.split()[0],
            "loadavg_start": os.getloadavg(),
        },
        "results": [],
    }
    started = time.monotonic()
    for case in args.case or sorted(CASES):
        for scale in args.scales:
            wall_budget, rss_budget = organized_row(case, scale)
            before = os.getloadavg()
            runs = [run_child(case, scale, workdir, args.backend, args.timeout) for _ in range(args.runs)]
            failures = [run["failed"] for run in runs if "failed" in run]
            result = {
                "case": case,
                "backend": args.backend,
                "sorted_table": CASES[case][1],
                "scale": scale,
                "budget_wall_s": wall_budget,
                "budget_peak_rss_mib": rss_budget,
                "loadavg_before": before,
            }
            if failures:
                result.update(failed=failures, wall_met=False, rss_met=False)
            else:
                wall = statistics.median(run["wall_s"] for run in runs)
                peak = max(run["peak_rss_mib"] for run in runs)
                result.update(
                    runs_wall_s=[round(run["wall_s"], 3) for run in runs],
                    median_wall_s=round(wall, 3),
                    max_peak_rss_mib=round(peak, 1),
                    parquet_bytes=runs[0]["parquet_bytes"],
                    wall_met=wall <= wall_budget,
                    rss_met=peak <= rss_budget,
                )
            result["loadavg_after"] = os.getloadavg()
            report["results"].append(result)
    report["elapsed_s"] = round(time.monotonic() - started, 1)
    report["ok"] = all(r["wall_met"] and r["rss_met"] for r in report["results"])
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
