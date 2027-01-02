from __future__ import annotations

import importlib.util
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from benchbox.core.results.tpcdi_audit import TPCDI_AUDIT_ROLE_EXPORT
from benchbox.core.tpcdi.dataframe.common import Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
from benchbox.core.tpcdi.dataframe.export_session import DuckDBExportSession, ExportHooks
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import (
    HISTORICAL_BATCH,
    HISTORICAL_PHASE,
    INCREMENTAL_PHASES,
    INITIALIZATION_BATCH,
    INITIALIZATION_PHASE,
    PhaseRecord,
    complete_phase,
    require_previous_batch,
)
from benchbox.core.tpcdi.platform_power import run_timed_phases
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.core.tpcdi.schema import CORE_TABLES
from benchbox.core.tpcdi.visibility import VisibilityRunner
from benchbox.utils.printing import quiet_console
from benchbox.utils.run_deadline import enter_run_phase

DELTA_DIRECTORY = "delta"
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


class PowerRun:
    def __init__(
        self,
        ctx: FamilyContext,
        staging_dir: Path,
        delta_root: Path,
        environment: Mapping[str, str | int] | None = None,
    ) -> None:
        shutil.rmtree(delta_root, ignore_errors=True)
        delta_root.mkdir(parents=True)
        self.delta_root = delta_root
        self.session: DuckDBExportSession | None = None
        try:
            self.delta = DeltaWarehouse(delta_root)
            tables = {table: empty_table(table) for table in DELTA_TABLES}
            self.delta.initialize(tables)
            self.session = DuckDBExportSession(self.delta, environment)
            self.family = FamilyRun(
                ctx, Warehouse(sink=self.session.append_messages, tables=tables), staging_dir, self.delta.commit
            )
        except BaseException:
            self.close()
            raise

    @property
    def runtime(self) -> TPCDIRuntime:
        return self.session.runtime

    def initialize(self) -> PhaseRecord:
        enter_run_phase(INITIALIZATION_PHASE)
        return complete_phase(self.session.connection, INITIALIZATION_PHASE, INITIALIZATION_BATCH, self.runtime)

    def historical(self) -> PhaseRecord:
        enter_run_phase(HISTORICAL_PHASE)
        steps = tuple(self.family.historical())
        return complete_phase(self.session.connection, HISTORICAL_PHASE, HISTORICAL_BATCH, self.runtime, steps)

    def incremental(self, batch_id: int) -> PhaseRecord:
        name = INCREMENTAL_PHASES[batch_id]
        enter_run_phase(name)
        require_previous_batch(self.session.connection, name, batch_id, self.runtime)
        steps = tuple(self.family.incremental(batch_id))
        return complete_phase(self.session.connection, name, batch_id, self.runtime, steps)

    def close(self) -> None:
        try:
            if self.session is not None:
                self.session.close()
        finally:
            shutil.rmtree(self.delta_root, ignore_errors=True)


def execute_dataframe_power_test(benchmark: Any, adapter: Any, ctx: FamilyContext) -> list[dict[str, Any]]:
    require_dependencies()
    runtime = tpcdi_runtime(adapter)
    try:
        benchmark.begin_dataframe_run(runtime.profile)
        adapter.record_queried_files(benchmark.source_files())
        staging_dir = benchmark.etl_source_dir
        run = PowerRun(
            ctx, staging_dir, Path(benchmark.config.warehouse_dir) / DELTA_DIRECTORY, runtime.hooks.harness_settings()
        )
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
    finally:
        benchmark.release_input_layout()
