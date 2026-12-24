from __future__ import annotations

import os
import sys
import time
from typing import Any

from probe_trino_window_offset import OUT, MemorySampler, container, server_evidence


def main() -> None:
    OUT.mkdir(exist_ok=True)
    from benchbox.cli.app import main as cli
    from benchbox.core.tpcdi import platform_power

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
