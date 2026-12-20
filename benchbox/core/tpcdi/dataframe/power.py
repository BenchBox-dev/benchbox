from __future__ import annotations

import importlib.util
import os
import shutil
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import polars as pl

from benchbox.core.results.tpcdi_audit import TPCDI_AUDIT_ROLE_EXPORT
from benchbox.core.tpcdi.dataframe.common import StepIdentity, TransformStep, Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
from benchbox.core.tpcdi.dataframe.export_session import DuckDBExportSession, ExportHooks
from benchbox.core.tpcdi.dataframe.historical import HISTORICAL_STEPS
from benchbox.core.tpcdi.dataframe.incremental import INCREMENTAL_STEPS
from benchbox.core.tpcdi.dataframe.ingest import IngestResult, batch_directory, historical_ingest, incremental_ingest
from benchbox.core.tpcdi.etl.staging import StepResult
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import (
    HISTORICAL_BATCH,
    HISTORICAL_PHASE,
    INCREMENTAL_PHASES,
    INITIALIZATION_BATCH,
    INITIALIZATION_PHASE,
    PhaseOrderError,
    PhaseRecord,
    complete_phase,
    latest_batch,
)
from benchbox.core.tpcdi.platform_power import run_timed_phases
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.core.tpcdi.schema import CORE_TABLES
from benchbox.core.tpcdi.visibility import VisibilityRunner
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.printing import quiet_console
from benchbox.utils.run_deadline import enter_run_phase

DELTA_DIRECTORY = "delta"
COMMIT_STEP = StepIdentity("delta_commit", "DeltaLake")
REQUIRED_MODULES = ("deltalake", "duckdb")
MISSING_MODULES_MESSAGE = (
    "TPC-DI on Polars writes the warehouse to Delta Lake and audits it in DuckDB; install the missing "
    "package(s): {packages}."
)


def missing_dependencies() -> list[str]:
    return [module for module in REQUIRED_MODULES if importlib.util.find_spec(module) is None]


def require_dependencies() -> None:
    missing = missing_dependencies()
    if missing:
        from benchbox.core.run_service import RunRefusedError

        raise RunRefusedError(MISSING_MODULES_MESSAGE.format(packages=", ".join(missing)))


def _timed_ingest(steps: Iterator[IngestResult]) -> list[StepResult]:
    results: list[StepResult] = []
    started = mono_time()
    for name, table, rows in steps:
        finished = mono_time()
        results.append(StepResult(StepIdentity(name, table), rows, elapsed_seconds(started, finished)))
        started = finished
    return results


def _timed_transforms(
    wh: Warehouse, raw: dict[str, pl.DataFrame], steps: Iterable[TransformStep], *arguments: Any
) -> list[StepResult]:
    results: list[StepResult] = []
    for step in steps:
        before = wh.tables[step.table].height
        started = mono_time()
        step.run(wh, raw, *arguments)
        results.append(StepResult(step, wh.tables[step.table].height - before, elapsed_seconds(started)))
    return results


@contextmanager
def scoped_environment(settings: Mapping[str, str | int]) -> Iterator[None]:
    previous = {name: os.environ.get(name) for name in settings}
    os.environ.update({name: str(value) for name, value in settings.items()})
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class PowerRun:
    def __init__(self, staging_dir: Path, delta_root: Path) -> None:
        self.staging_dir = staging_dir
        shutil.rmtree(delta_root, ignore_errors=True)
        delta_root.mkdir(parents=True)
        self.delta_root = delta_root
        self.delta = DeltaWarehouse(delta_root)
        tables = {table: empty_table(table) for table in DELTA_TABLES}
        self.delta.initialize(tables)
        self.session = DuckDBExportSession(self.delta)
        self.warehouse = Warehouse(sink=self.session.append_messages, tables=tables)

    @property
    def runtime(self) -> TPCDIRuntime:
        return self.session.runtime

    def initialize(self) -> PhaseRecord:
        enter_run_phase(INITIALIZATION_PHASE)
        return complete_phase(self.session.connection, INITIALIZATION_PHASE, INITIALIZATION_BATCH, self.runtime)

    def historical(self) -> PhaseRecord:
        enter_run_phase(HISTORICAL_PHASE)
        wh = self.warehouse
        raw: dict[str, pl.DataFrame] = {}
        steps = _timed_ingest(historical_ingest(wh, raw, batch_directory(self.staging_dir, HISTORICAL_BATCH)))
        steps += _timed_transforms(wh, raw, HISTORICAL_STEPS)
        started = mono_time()
        self.delta.commit_all(wh.tables)
        wh.take_pending()
        steps.append(StepResult(COMMIT_STEP, 0, elapsed_seconds(started)))
        return complete_phase(self.session.connection, HISTORICAL_PHASE, HISTORICAL_BATCH, self.runtime, tuple(steps))

    def incremental(self, batch_id: int) -> PhaseRecord:
        name = INCREMENTAL_PHASES[batch_id]
        enter_run_phase(name)
        latest = latest_batch(self.session.connection, self.runtime)
        if latest != batch_id - 1:
            raise PhaseOrderError(
                f"The {name} phase needs the completion record of BatchID {batch_id - 1} as the latest in DImessages; "
                f"the latest is {latest}"
            )
        wh = self.warehouse
        raw: dict[str, pl.DataFrame] = {}
        steps = _timed_ingest(incremental_ingest(wh, raw, batch_directory(self.staging_dir, batch_id), batch_id))
        steps += _timed_transforms(wh, raw, INCREMENTAL_STEPS, batch_id)
        started = mono_time()
        self.delta.commit(wh.tables, wh.take_pending())
        steps.append(StepResult(COMMIT_STEP, 0, elapsed_seconds(started)))
        return complete_phase(self.session.connection, name, batch_id, self.runtime, tuple(steps))

    def close(self) -> None:
        self.session.close()
        shutil.rmtree(self.delta_root, ignore_errors=True)


def execute_dataframe_power_test(benchmark: Any, adapter: Any) -> list[dict[str, Any]]:
    require_dependencies()
    runtime = tpcdi_runtime(adapter)
    benchmark.begin_dataframe_run(runtime.profile)
    staging_dir = benchmark.source_staging_dir
    with scoped_environment(runtime.hooks.harness_settings()):
        run = PowerRun(staging_dir, Path(benchmark.config.warehouse_dir) / DELTA_DIRECTORY)
        try:
            initialization = run.initialize()
            rows = run_timed_phases(
                benchmark,
                initialization,
                {},
                console=quiet_console,
                historical=run.historical,
                incremental=run.incremental,
                visibility=lambda: VisibilityRunner(run.session.visibility_session(), run.runtime),
            )
            benchmark.finish_power_test(
                run.session.connection,
                audit_runtime=run.runtime,
                export_runtime=TPCDIRuntime(runtime.profile, ExportHooks(runtime.profile.platform, run.session)),
                audit_engine=TPCDI_AUDIT_ROLE_EXPORT,
                row_count=run.session.row_count,
                tables=tuple(CORE_TABLES),
            )
            return rows
        finally:
            run.close()
