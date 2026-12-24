#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import traceback
from dataclasses import asdict
from pathlib import Path

from benchbox.cli.app import main as benchbox_main
from benchbox.core.tpcdi import benchmark as tpcdi_benchmark
from benchbox.core.tpcdi.export import export_directory
from benchbox.core.tpcdi.schema import CORE_TABLES

AUDIT_ROWS_VARIABLE = "BENCHBOX_TPCDI_AUDIT_ROWS"
FAULTS: list[str] = []


def fault(step: str) -> None:
    FAULTS.append(step)
    print(f"EVIDENCE FAULT in {step}", flush=True)
    traceback.print_exc(file=sys.stdout)
    sys.stdout.flush()


def keep_audit_rows(run_audit):
    def recorded(*args, **kwargs):
        outcome = run_audit(*args, **kwargs)
        rows = [asdict(result) for result in outcome.results]
        Path(os.environ[AUDIT_ROWS_VARIABLE]).write_text(json.dumps(rows, indent=1, default=str), encoding="utf-8")
        ok = sum(row["result"] == "OK" for row in rows)
        print(f"audit rows: {len(rows)}, OK: {ok}", flush=True)
        return outcome

    return recorded


def export_every_table(export_warehouse):
    def recorded(runtime, connection, directory=None):
        try:
            return export_warehouse(runtime, connection, directory)
        except Exception:
            fault("export_warehouse")
        import pyarrow.parquet as parquet

        target = directory or export_directory()
        for table in CORE_TABLES.values():
            name = table["name"]
            try:
                parquet.write_table(runtime.hooks.export_arrow(connection, name), target / f"{name}.parquet")
            except Exception:
                fault(f"export of {name}")
        return None

    return recorded


def report_power_faults(finish_power_test):
    def recorded(*args, **kwargs):
        try:
            return finish_power_test(*args, **kwargs)
        except Exception:
            fault("finish_power_test")
            raise

    return recorded


def main() -> int:
    tpcdi_benchmark.run_audit = keep_audit_rows(tpcdi_benchmark.run_audit)
    tpcdi_benchmark.export_warehouse = export_every_table(tpcdi_benchmark.export_warehouse)
    tpcdi_benchmark.TPCDIBenchmark.finish_power_test = report_power_faults(
        tpcdi_benchmark.TPCDIBenchmark.finish_power_test
    )
    code = 0
    try:
        benchbox_main()
    except SystemExit as exit_request:
        code = exit_request.code if isinstance(exit_request.code, int) else int(exit_request.code is not None)
    except BaseException:
        fault("benchbox run")
        code = 1
    return code or int(bool(FAULTS))


if __name__ == "__main__":
    sys.exit(main())
