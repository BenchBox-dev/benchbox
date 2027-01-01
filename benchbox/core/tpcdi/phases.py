from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.etl.historical import TransformStep, load_historical
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS, load_incremental
from benchbox.core.tpcdi.etl.render import execute_sql
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, IngestStep, StepResult, load_batch
from benchbox.core.tpcdi.hooks import TPCDIRuntime, default_runtime
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.core.tpcdi.sources.staging import StagingError, verify_staging
from benchbox.utils.clock import mono_time
from benchbox.utils.run_deadline import enter_run_phase

logger = logging.getLogger(__name__)

SLOWEST_STEPS_LOGGED = 5
INITIALIZATION_PHASE = "initialization"
HISTORICAL_PHASE = "historical_load"
INITIALIZATION_BATCH = 0
HISTORICAL_BATCH = 1
INCREMENTAL_PHASES = {2: "incremental_update_1", 3: "incremental_update_2"}

POWER_WITHOUT_INITIALIZATION_MESSAGE = (
    "TPC-DI times the historical load from the end of initialization. Run the load and power phases in one command."
)

LATEST_BATCH_SQL = "SELECT coalesce(max(BatchID), 0) FROM DImessages"
BATCH_STATE_SQL = (
    "SELECT coalesce(max(BatchID), 0), coalesce(max(CASE WHEN MessageType = 'PCR' THEN BatchID END), 0) FROM DImessages"
)
COMPLETION_RECORD_SQL = (
    "SELECT max(MessageDateAndTime) FROM DImessages WHERE MessageType = 'PCR' AND BatchID = $batch_id"
)


class PhaseOrderError(RuntimeError):
    pass


class StagingScaleError(RuntimeError):
    pass


@dataclass(frozen=True)
class PhaseRecord:
    name: str
    batch_id: int
    completed_at: datetime
    completed_mono: float
    steps: tuple[StepResult, ...] = ()

    @property
    def rows(self) -> int:
        return sum(result.rows for result in self.steps)


def latest_batch(connection: Any, runtime: TPCDIRuntime | None = None) -> int:
    return int(execute_sql(connection, LATEST_BATCH_SQL, runtime).fetchone()[0])


def require_previous_batch(connection: Any, name: str, batch_id: int, runtime: TPCDIRuntime | None = None) -> None:
    previous = batch_id - 1
    latest, completed = execute_sql(connection, BATCH_STATE_SQL, runtime).fetchone()
    if latest != previous or completed != previous:
        raise PhaseOrderError(
            f"The {name} phase needs the completion record of BatchID {previous} as the latest in DImessages; "
            f"the latest is {latest} and the latest completed is {completed}"
        )


def complete_phase(
    connection: Any,
    name: str,
    batch_id: int,
    runtime: TPCDIRuntime | None = None,
    steps: tuple[StepResult, ...] = (),
) -> PhaseRecord:
    runtime = runtime or default_runtime()
    if batch_id == INITIALIZATION_BATCH:
        step_timings.reset()
    latest = latest_batch(connection, runtime)
    if latest != batch_id:
        raise PhaseOrderError(
            f"The {name} phase must leave BatchID {batch_id} as the latest in DImessages before Appendix B runs; "
            f"the latest is {latest}"
        )
    statements = load_appendix_sql("validation", profile=runtime.profile).statements()
    with step_timings.step("appendix_b"), step_timings.timed("validation"):
        for statement in statements:
            runtime.hooks.execute(connection, statement)
    completed_mono = mono_time()
    completed_at = execute_sql(connection, COMPLETION_RECORD_SQL, runtime, {"batch_id": batch_id}).fetchone()[0]
    if completed_at is None:
        raise PhaseOrderError(f"Appendix B wrote no phase completion record for BatchID {batch_id}")
    if steps:
        slowest = sorted(steps, key=lambda result: result.seconds, reverse=True)[:SLOWEST_STEPS_LOGGED]
        logger.info(
            "TPC-DI %s slowest steps: %s",
            name,
            ", ".join(f"{result.step.name} ({result.step.table}) {result.seconds:.3f}s" for result in slowest),
        )
    step_timings.close_phase(name)
    return PhaseRecord(name, batch_id, completed_at, completed_mono, steps)


def check_staging(staging_dir: Path | str, *, scale_factor: float) -> dict[str, Any]:
    manifest = verify_staging(staging_dir)
    staged_scale = manifest["scale_factor"]
    if float(staged_scale) != float(scale_factor):
        raise StagingScaleError(
            f"The TPC-DI staging in {staging_dir} is scale factor {staged_scale}; this run is scale factor {scale_factor}"
        )
    return manifest


def staging_is_unchanged(staging_dir: Path, manifest: dict[str, Any]) -> bool:
    try:
        return verify_staging(staging_dir) == manifest
    except (OSError, ValueError, KeyError, StagingError):
        return False


def run_initialization(connection: Any, *, runtime: TPCDIRuntime | None = None) -> PhaseRecord:
    runtime = runtime or default_runtime()
    enter_run_phase(INITIALIZATION_PHASE)
    runtime.hooks.prepare_session(connection)
    for step in (*INGEST_STEPS, *INCREMENTAL_INGEST_STEPS):
        if not step.loads_into_existing_table:
            execute_sql(connection, f"DROP TABLE IF EXISTS {step.table}", runtime)
    schema = TPCDISchemaManager()
    execute = partial(runtime.hooks.execute, connection)
    schema.drop_schema(connection, execute=execute)
    schema.create_schema(connection, runtime.dialect, profile=runtime.profile, execute=execute)
    return complete_phase(connection, INITIALIZATION_PHASE, INITIALIZATION_BATCH, runtime)


def run_historical_load(
    connection: Any,
    staging_dir: Path | str,
    *,
    runtime: TPCDIRuntime | None = None,
) -> PhaseRecord:
    runtime = runtime or default_runtime()
    enter_run_phase(HISTORICAL_PHASE)
    steps = (
        *load_batch(
            connection,
            staging_dir,
            HISTORICAL_BATCH,
            steps=INGEST_STEPS,
            runtime=runtime,
        ),
        *load_historical(connection, runtime=runtime),
    )
    return complete_phase(connection, HISTORICAL_PHASE, HISTORICAL_BATCH, runtime, steps)


def run_incremental_update(
    connection: Any,
    staging_dir: Path | str,
    batch_id: int,
    *,
    runtime: TPCDIRuntime | None = None,
    ingest_steps: Sequence[IngestStep] = INCREMENTAL_INGEST_STEPS,
    steps: Sequence[TransformStep] = INCREMENTAL_STEPS,
) -> PhaseRecord:
    runtime = runtime or default_runtime()
    name = INCREMENTAL_PHASES[batch_id]
    enter_run_phase(name)
    require_previous_batch(connection, name, batch_id, runtime)
    results = (
        *load_batch(
            connection,
            staging_dir,
            batch_id,
            steps=ingest_steps,
            runtime=runtime,
        ),
        *load_incremental(connection, batch_id, runtime=runtime, steps=steps),
    )
    return complete_phase(connection, name, batch_id, runtime, results)
