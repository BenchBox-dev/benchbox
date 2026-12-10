from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for

OUTPUTS_ENV = "BENCHBOX_TPCDI_STAGING_OUTPUTS"


def staging_outputs() -> dict[int, Path]:
    outputs = {}
    for item in filter(None, (part.strip() for part in os.environ.get(OUTPUTS_ENV, "").split(","))):
        scale, _, path = item.partition("=")
        outputs[int(scale)] = Path(path)
    return outputs


def duckdb_runtime() -> TPCDIRuntime:
    from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks

    profile = profile_for("duckdb")
    assert profile is not None
    return TPCDIRuntime(profile, DuckDBTPCDIHooks(None))


def run_power(adapter_factory: Callable[[Path], Any], scale: int, staging: Path, database: Path) -> Any:
    benchmark = TPCDIBenchmark(scale_factor=scale, output_dir=database.parent / "tpcdi-output")
    benchmark.digen_staging_dir = staging
    adapter = adapter_factory(database)
    return adapter.run_benchmark(benchmark, benchmark_name="tpcdi", test_execution_type="power")
