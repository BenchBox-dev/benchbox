from __future__ import annotations

import os
import sys
import time
from typing import Any

import trino
from probe_trino_window_offset import OUT, STAGING, MemorySampler, container, native_statement, server_evidence


def trace_statements() -> None:
    original = trino.dbapi.Cursor.execute

    def execute(cursor: Any, operation: str, params: Any = None) -> Any:
        head = operation.lstrip()
        if head.upper().startswith("CREATE") and STAGING.upper() in head.upper().split(" AS", 1)[0] and "__w0" in head:
            operation = native_statement(operation)
            head = operation.lstrip()
        label = " ".join(head[:200].split())
        began = time.monotonic()
        print(f"SQL start {time.strftime('%H:%M:%S')} {label}", flush=True)
        outcome = "ok"
        try:
            return original(cursor, operation, params)
        except BaseException as error:
            outcome = type(error).__name__
            raise
        finally:
            print(f"SQL end {time.monotonic() - began:.1f}s {outcome}", flush=True)

    trino.dbapi.Cursor.execute = execute


def main() -> None:
    OUT.mkdir(exist_ok=True)
    from benchbox.cli.app import main as cli
    from benchbox.core.tpcdi import platform_power

    trace_statements()
    original = platform_power.run_historical_load
    started = time.time()
    sampler = MemorySampler(container())

    def timed(*args: Any, **kwargs: Any) -> Any:
        began = time.monotonic()
        outcome = "ok"
        try:
            with sampler:
                original(*args, **kwargs)
        except BaseException as error:
            outcome = f"ERROR {type(error).__name__}: {str(error)[:600]}"
        print(f"LOAD historical: {outcome} seconds={time.monotonic() - began:.1f} peak_bytes={sampler.peak}")
        server_evidence("load", started)
        sys.stdout.flush()
        os._exit(0 if outcome == "ok" else 1)

    platform_power.run_historical_load = timed
    sys.argv = [
        "benchbox",
        "run",
        "--platform",
        "trino",
        "--benchmark",
        "tpcdi",
        "--scale",
        "3",
        "--phases",
        "generate,load,power",
        "--platform-option",
        "port=18080",
        "--platform-option",
        "catalog=iceberg",
        "--platform-option",
        "source_catalog=hive",
        "--non-interactive",
        "--timeout",
        "7200",
    ]
    cli()
    raise SystemExit("the run ended without reaching the historical load")


if __name__ == "__main__":
    main()
