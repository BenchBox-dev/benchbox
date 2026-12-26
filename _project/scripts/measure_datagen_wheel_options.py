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

GIB = 1 << 30
MIB = 1 << 20
PROBE_SCALE = 0.01

SKEW_PRESETS = ("none", "light", "moderate", "heavy", "extreme", "realistic")
VECTOR_DIMENSIONS = (1, 2, 7, 128, 1536)
TSBS_OPTION_SETS = {
    "hosts10": {"num_hosts": 10},
    "days3_interval1800": {"duration_days": 3, "interval_seconds": 1800},
    "days2_interval10": {"duration_days": 2, "interval_seconds": 10},
    "hosts3_days1_interval60": {"num_hosts": 3, "duration_days": 1, "interval_seconds": 60},
    "days7": {"duration_days": 7},
    "interval60": {"interval_seconds": 60},
    "start_time": {"start_time": "2024-06-15T06:00:00"},
}
TABLE_SUBSETS = {
    "ssb_lineorder": ("ssb", ["lineorder"]),
    "ssb_dimensions": ("ssb", ["date", "customer", "supplier", "part"]),
    "coffeeshop_order_lines": ("coffeeshop", ["order_lines"]),
    "amplab_uservisits": ("amplab", ["uservisits"]),
    "vector_search_queries": ("vector_search", ["vector_queries"]),
}

SKEW_BUDGETS = {
    (1.0, "tbl"): (8.0, 1536),
    (1.0, "parquet"): (10.0, 1536),
    (10.0, "tbl"): (80.0, 2048),
    (10.0, "parquet"): (100.0, 2048),
}
SYNTHETIC_BUDGETS = {
    (1.0, "tbl"): (5.0, 512),
    (1.0, "parquet"): (6.0, 512),
    (10.0, "tbl"): (50.0, 1024),
    (10.0, "parquet"): (60.0, 1024),
}

TABLES_KEY = "__tables__"

GROUPS: dict[str, list[tuple[str, str, dict | None]]] = {
    "nyctaxi": [("nyctaxi", "nyctaxi", None)],
    "flightdata": [("flightdata", "flightdata", None)],
    "tpch_skew": [(f"tpch_skew:{name}", "tpch_skew", {"preset": name}) for name in SKEW_PRESETS],
    "vector_search": [(f"vector_search:dimensions={d}", "vector_search", {"dimensions": d}) for d in VECTOR_DIMENSIONS],
    "tsbs_devops": [(f"tsbs_devops:{name}", "tsbs_devops", dict(opts)) for name, opts in TSBS_OPTION_SETS.items()],
    "table_subsets": [
        (f"{name}", benchmark, {TABLES_KEY: tables}) for name, (benchmark, tables) in TABLE_SUBSETS.items()
    ],
}
FLIGHTDATA_BUDGETS = {
    **SYNTHETIC_BUDGETS,
    (1.0, "tbl"): (45.0, 768),
    (1.0, "parquet"): (60.0, 768),
    (10.0, "tbl"): (450.0, 1024),
    (10.0, "parquet"): (600.0, 1024),
}
VECTOR_SEARCH_BUDGETS = {**SYNTHETIC_BUDGETS, (1.0, "parquet"): (6.0, 768)}
VECTOR_SEARCH_LINUX_BUDGETS = {
    (1.0, "tbl"): (10.0, 512),
    (1.0, "parquet"): (8.0, 768),
    (10.0, "tbl"): (95.0, 1024),
    (10.0, "parquet"): (80.0, 1024),
}
TABLE_BY_GROUP = {"tpch_skew": SKEW_BUDGETS, "flightdata": FLIGHTDATA_BUDGETS, "vector_search": VECTOR_SEARCH_BUDGETS}


def budget_table(benchmark: str, system: str = sys.platform) -> dict[tuple[float, str], tuple[float, int]]:
    if benchmark == "vector_search" and system.startswith("linux"):
        return VECTOR_SEARCH_LINUX_BUDGETS
    return TABLE_BY_GROUP.get(benchmark, SYNTHETIC_BUDGETS)


CHILD = """
import json, resource, sys, time
import benchbox_datagen
benchmark, scale, fmt, out, threads, options = sys.argv[1], float(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5], json.loads(sys.argv[6])
tables = (options or {}).pop("__tables__", None)
start = time.monotonic()
stats = benchbox_datagen.write_tables(benchmark, scale, out, format=fmt, threads=None if threads == "default" else int(threads), options=options or None, tables=tables)
wall = time.monotonic() - start
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
if sys.platform != "darwin":
    peak *= 1024
print(json.dumps({"wall_s": wall, "peak_rss_mib": peak / (1 << 20), "rows": sum(s.rows for s in stats), "bytes": sum(s.bytes for s in stats)}))
"""

ROWS = """
import json, sys
import benchbox_datagen
options = json.loads(sys.argv[3]) or {}
tables = options.pop("__tables__", None)
counts = benchbox_datagen.row_counts(sys.argv[1], float(sys.argv[2]), options=options or None)
print(sum(rows for table, rows in counts.items() if tables is None or table in tables))
"""


def run_child(benchmark: str, scale: float, fmt: str, threads: str, options: dict | None, workdir: Path) -> dict:
    out = Path(tempfile.mkdtemp(prefix="bench-", dir=workdir))
    try:
        completed = subprocess.run(
            [sys.executable, "-c", CHILD, benchmark, str(scale), fmt, str(out), threads, json.dumps(options)],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(completed.stdout)
    finally:
        shutil.rmtree(out, ignore_errors=True)


def row_total(benchmark: str, scale: float, options: dict | None) -> int:
    completed = subprocess.run(
        [sys.executable, "-c", ROWS, benchmark, str(scale), json.dumps(options)],
        check=True,
        capture_output=True,
        text=True,
    )
    return int(completed.stdout)


def estimate_bytes(benchmark: str, scale: float, fmt: str, options: dict | None, workdir: Path) -> int:
    probe = run_child(benchmark, PROBE_SCALE, fmt, "default", options, workdir)
    per_row = probe["bytes"] / max(1, probe["rows"])
    return int(per_row * row_total(benchmark, scale, options))


def host_record() -> dict:
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
        "loadavg_start": os.getloadavg(),
        "python": sys.version.split()[0],
    }


def measure_cell(
    label: str, benchmark: str, options: dict | None, scale: float, fmt: str, args: argparse.Namespace
) -> dict:
    wall_budget, rss_budget = budget_table(benchmark)[(scale, fmt)]
    workdir = Path(args.workdir)
    cell = {
        "case": label,
        "benchmark": benchmark,
        "options": options,
        "scale": scale,
        "format": fmt,
        "budget_wall_s": wall_budget,
        "budget_peak_rss_mib": rss_budget,
        "loadavg_before": os.getloadavg(),
    }
    free = shutil.disk_usage(workdir).free
    estimate = estimate_bytes(benchmark, scale, fmt, options, workdir)
    cell["estimated_output_bytes"] = estimate
    if estimate > free - args.disk_floor_gib * GIB:
        cell.update(
            skipped=f"estimated output {estimate / GIB:.1f} GiB exceeds free disk {free / GIB:.1f} GiB less the {args.disk_floor_gib} GiB floor"
        )
        cell["loadavg_after"] = os.getloadavg()
        return cell
    runs = [run_child(benchmark, scale, fmt, args.threads, options, workdir) for _ in range(args.runs)]
    wall = statistics.median(run["wall_s"] for run in runs)
    rss = statistics.median(run["peak_rss_mib"] for run in runs)
    cell.update(
        runs_wall_s=[round(run["wall_s"], 3) for run in runs],
        runs_peak_rss_mib=[round(run["peak_rss_mib"], 1) for run in runs],
        median_wall_s=round(wall, 3),
        median_peak_rss_mib=round(rss, 1),
        max_peak_rss_mib=round(max(run["peak_rss_mib"] for run in runs), 1),
        output_bytes=runs[0]["bytes"],
        rows=runs[0]["rows"],
        wall_met=wall <= wall_budget,
        rss_met=max(run["peak_rss_mib"] for run in runs) <= rss_budget,
        loadavg_after=os.getloadavg(),
    )
    return cell


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", choices=sorted(GROUPS), required=True)
    parser.add_argument("--case", action="append")
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--scales", type=float, nargs="+", default=[1.0, 10.0])
    parser.add_argument("--formats", nargs="+", default=["tbl", "parquet"])
    parser.add_argument("--threads", default="default")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--disk-floor-gib", type=float, default=50.0)
    args = parser.parse_args()
    cases = [case for case in GROUPS[args.group] if not args.case or case[0] in args.case]
    if not cases:
        raise SystemExit(f"no case of {args.group} matches {args.case}")
    started = time.monotonic()
    report: dict = {"host": host_record(), "group": args.group, "threads": args.threads, "results": []}
    for label, benchmark, options in cases:
        for scale in args.scales:
            for fmt in args.formats:
                report["results"].append(measure_cell(label, benchmark, options, scale, fmt, args))
    report["loadavg_end"] = os.getloadavg()
    report["elapsed_s"] = round(time.monotonic() - started, 1)
    report["ok"] = all(r.get("wall_met") and r.get("rss_met") for r in report["results"])
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
