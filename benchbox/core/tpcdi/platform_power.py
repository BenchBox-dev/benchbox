from __future__ import annotations

from dataclasses import replace
from typing import Any

from benchbox.core.tpcdi.phases import (
    INCREMENTAL_PHASES,
    POWER_WITHOUT_INITIALIZATION_MESSAGE,
    PhaseOrderError,
    PhaseRecord,
    run_historical_load,
    run_incremental_update,
)
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.core.tpcdi.visibility import VisibilityRunner
from benchbox.utils.clock import elapsed_seconds

TPCDI_BENCHMARK_ID = "tpcdi"
HISTORICAL_ROW = "TDI_HISTORICAL"
INCREMENTAL_ROWS = {2: "TDI_INCREMENTAL_1", 3: "TDI_INCREMENTAL_2"}


def timed_row(
    query_id: str, start: PhaseRecord, end: PhaseRecord, position: int, run_config: dict[str, Any]
) -> dict[str, Any]:
    return {
        "query_id": query_id,
        "execution_time_seconds": elapsed_seconds(start.completed_mono, end.completed_mono),
        "status": "SUCCESS",
        "rows_returned": end.rows,
        "test_type": "power",
        "stream_id": run_config.get("stream_id", 0),
        "position": position,
        "iteration": 1,
        "run_type": "measurement",
        "plan_capture_not_applicable": True,
    }


def execute_tpcdi_power_test(
    adapter: Any, benchmark: Any, connection: Any, run_config: dict[str, Any], *, console: Any
) -> list[dict[str, Any]]:
    initialization = benchmark.take_initialization_record()
    if initialization is None:
        raise PhaseOrderError(POWER_WITHOUT_INITIALIZATION_MESSAGE)
    runtime = tpcdi_runtime(adapter)
    hooks = runtime.hooks
    staging_dir = benchmark.source_staging_dir
    console.print(f"[green]Running the TPC-DI historical load from {staging_dir}[/green]")
    historical = run_historical_load(
        hooks.writer_session(connection),
        staging_dir,
        allow_third_party_extensions=bool(getattr(adapter, "allow_third_party_extensions", False)),
        runtime=runtime,
    )
    runner = VisibilityRunner(hooks.visibility_session(connection), runtime)
    handed_over = False
    try:
        runner.start()
        console.print(
            f"[green]Running {INCREMENTAL_PHASES[2]} and {INCREMENTAL_PHASES[3]} with visibility queries[/green]"
        )
        incremental = replace(runtime, visibility_active=True)
        first = run_incremental_update(hooks.writer_session(connection), staging_dir, 2, runtime=incremental)
        runner.boundary()
        second = run_incremental_update(hooks.writer_session(connection), staging_dir, 3, runtime=incremental)
        runner.stop()
        benchmark.record_measured_phases(initialization, (historical, first, second), runner)
        handed_over = True
    finally:
        if not handed_over:
            runner.stop()
            runner.close()
    return [
        timed_row(HISTORICAL_ROW, initialization, historical, 1, run_config),
        timed_row(INCREMENTAL_ROWS[2], historical, first, 2, run_config),
        timed_row(INCREMENTAL_ROWS[3], first, second, 3, run_config),
    ]
