#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import check_sf3_evidence
import compare_cross_engine

from benchbox.cli.app import main as benchbox_main
from benchbox.platforms.clickhouse_local_tpcdi import ClickHouseLocalTPCDIHooks
from benchbox.utils.clock import mono_time


def resident_kib() -> int:
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return 0


def measured(call, log: Path):
    def recorded(client, sql, bound):
        text = " ".join(str(sql).split())
        if "market_history_staging" not in text:
            return call(client, sql, bound)
        peak = [resident_kib()]
        stop = threading.Event()

        def sample() -> None:
            while not stop.wait(0.05):
                peak[0] = max(peak[0], resident_kib())

        sampler = threading.Thread(target=sample)
        sampler.start()
        started = mono_time()
        try:
            return call(client, sql, bound)
        finally:
            seconds = mono_time() - started
            stop.set()
            sampler.join()
            with log.open("a", encoding="utf-8") as stream:
                stream.write(f"seconds {seconds:.3f} peak_rss_mib {peak[0] / 1024:.0f} {text[:90]}\n")

    return recorded


def run_cell(directory: Path, scale: str, platform: str) -> int:
    os.environ["BENCHBOX_OUTPUT_DIR"] = str(directory.parent / f"run-{scale}")
    os.environ["BENCHBOX_RESULTS_DIR"] = str(directory / platform / "results")
    os.environ["BENCHBOX_TPCDI_WAREHOUSE_EXPORT"] = str(directory / platform / "export")
    (directory / platform).mkdir(parents=True, exist_ok=True)
    option = ["--platform-option", "allow_third_party_extensions=true"] if platform == "duckdb" else []
    sys.argv = ["benchbox", "run", "--platform", platform, "--benchmark", "tpcdi", "--scale", scale]
    sys.argv += ["--phases", "generate,load,power", *option, "--non-interactive", "--timeout", "9000"]
    try:
        benchbox_main()
    except SystemExit as error:
        return int(error.code or 0)
    return 0


def main() -> int:
    evidence = Path(os.environ["EVIDENCE"])
    log = evidence / "market-history.txt"
    ClickHouseLocalTPCDIHooks._run = staticmethod(measured(ClickHouseLocalTPCDIHooks._run, log))
    for scale in ("0.01", "3"):
        directory = evidence / f"sf{scale}"
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"scale {scale}\n")
        for platform in ("duckdb", "clickhouse-local"):
            if run_cell(directory, scale, platform):
                return 1
        check_sf3_evidence.main(str(directory), float(scale), "clickhouse-local")
        exports = [str(directory / platform / "export") for platform in ("duckdb", "clickhouse-local")]
        code = compare_cross_engine.main(exports)
        print(f"SF{scale} comparison exit {code}", flush=True)
        if code:
            return code
    print(log.read_text(encoding="utf-8"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
