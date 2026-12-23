from __future__ import annotations

from collections.abc import Callable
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
    profile = runtime.profile
    if profile.shadow_swap and not profile.atomic_table_replacement:
        raise ValueError(
            f"{profile.platform} has no atomic table replacement, so TPC-DI visibility queries could read "
            "a missing table (clause 4.3.5.8)"
        )
    hooks = runtime.hooks
    staging_dir = benchmark.source_staging_dir
    concurrent = replace(runtime, visibility_active=True)
    console.print(f"[green]Running the TPC-DI historical load from {staging_dir}[/green]")
    return run_timed_phases(
        benchmark,
        initialization,
        run_config,
        console=console,
        historical=lambda: run_historical_load(
            hooks.writer_session(connection),
            staging_dir,
            allow_third_party_extensions=bool(getattr(adapter, "allow_third_party_extensions", False)),
            runtime=runtime,
        ),
        incremental=lambda batch_id: run_incremental_update(
            hooks.writer_session(connection), staging_dir, batch_id, runtime=concurrent
        ),
        visibility=lambda: VisibilityRunner(hooks.visibility_session(connection), runtime),
    )


def run_timed_phases(
    benchmark: Any,
    initialization: PhaseRecord,
    run_config: dict[str, Any],
    *,
    console: Any,
    historical: Callable[[], PhaseRecord],
    incremental: Callable[[int], PhaseRecord],
    visibility: Callable[[], VisibilityRunner],
) -> list[dict[str, Any]]:
    historical_record = historical()
    runner = visibility()
    handed_over = False
    try:
        runner.start()
        console.print(
            f"[green]Running {INCREMENTAL_PHASES[2]} and {INCREMENTAL_PHASES[3]} with visibility queries[/green]"
        )
        first = incremental(2)
        runner.boundary()
        second = incremental(3)
        runner.stop()
        benchmark.record_measured_phases(initialization, (historical_record, first, second), runner)
        handed_over = True
    finally:
        if not handed_over:
            runner.stop()
            runner.close()
    return [
        timed_row(HISTORICAL_ROW, initialization, historical_record, 1, run_config),
        timed_row(INCREMENTAL_ROWS[2], historical_record, first, 2, run_config),
        timed_row(INCREMENTAL_ROWS[3], first, second, 3, run_config),
    ]
