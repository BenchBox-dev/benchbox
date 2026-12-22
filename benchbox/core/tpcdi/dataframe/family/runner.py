from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

from benchbox.core.tpcdi.dataframe.common import StepIdentity, Warehouse, conform
from benchbox.core.tpcdi.dataframe.family import staging, steps
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.etl.staging import StepResult
from benchbox.utils.clock import elapsed_seconds, mono_time

MESSAGES_TABLE = "DImessages"
Commit = Callable[[Mapping[str, pa.Table], Mapping[str, "pa.Table | None"]], None]


@dataclass(frozen=True)
class FamilyTransforms:
    historical: Sequence[steps.FamilyStep]
    incremental: Sequence[steps.FamilyStep]
    register_historical: Callable[..., list[staging.IngestResult]]
    register_incremental: Callable[..., list[staging.IngestResult]]


FAMILY_TRANSFORMS: dict[str, FamilyTransforms] = {
    "expression": FamilyTransforms(
        historical=steps.HISTORICAL_STEPS,
        incremental=steps.INCREMENTAL_STEPS,
        register_historical=staging.register_historical,
        register_incremental=staging.register_incremental,
    )
}


FAMILY_TRANSFORMS["pandas"] = FAMILY_TRANSFORMS["expression"]


def family_transforms(ctx: FamilyContext) -> FamilyTransforms:
    try:
        return FAMILY_TRANSFORMS[ctx.family]
    except KeyError:
        raise ValueError(f"TPC-DI has no DataFrame transform set for the {ctx.family} family") from None


def read_batch_date(batch_dir: Path) -> date:
    text = pacsv.read_csv(
        batch_dir / "BatchDate.txt",
        read_options=pacsv.ReadOptions(column_names=["batchdate"]),
        convert_options=pacsv.ConvertOptions(column_types={"batchdate": pa.date32()}),
    )
    return text["batchdate"][0].as_py()


@dataclass
class StagedChange:
    table: str
    replace: pa.Table | None
    append: pa.Table | None
    messages: pa.Table | None = None


class FamilyRun:
    def __init__(self, ctx: FamilyContext, warehouse: Warehouse, staging_dir: Path, commit: Commit) -> None:
        self.ctx = ctx
        self.warehouse = warehouse
        self.staging_dir = staging_dir
        self.commit = commit
        self.transforms = family_transforms(ctx)

    def historical(self) -> list[StepResult]:
        batch_dir = self.staging_dir / f"Batch{steps.HISTORICAL_BATCH}"
        view = self._view(self.transforms.historical)
        started = mono_time()
        ingested = self.transforms.register_historical(view, batch_dir, steps.HISTORICAL_BATCH)
        results = self._ingest_results(ingested, started)
        batch_date = read_batch_date(batch_dir)
        inputs = steps.PhaseInputs(steps.HISTORICAL_BATCH, batch_date)
        return results + self._publish(view, self.transforms.historical, inputs)

    def incremental(self, batch_id: int) -> list[StepResult]:
        batch_dir = self.staging_dir / f"Batch{batch_id}"
        view = self._view(self.transforms.incremental)
        started = mono_time()
        ingested = self.transforms.register_incremental(view, batch_dir, batch_id)
        results = self._ingest_results(ingested, started)
        inputs = steps.PhaseInputs(batch_id, read_batch_date(batch_dir))
        return results + self._publish(view, self.transforms.incremental, inputs)

    def _view(self, phase_steps: Sequence[steps.FamilyStep]) -> FamilyContext:
        view = self.ctx.snapshot()
        for table in {name for step in phase_steps for name in (step.table, *step.reads)}:
            view.register_table(table, view.from_arrow(self.warehouse.tables[table]).native)
        return view

    @staticmethod
    def _ingest_results(ingested: list[staging.IngestResult], started: float) -> list[StepResult]:
        finished = mono_time()
        return [
            StepResult(StepIdentity(name, table), rows, elapsed_seconds(started, finished))
            for name, table, rows in ingested
        ]

    def _publish(
        self, view: FamilyContext, phase_steps: Sequence[steps.FamilyStep], inputs: steps.PhaseInputs
    ) -> list[StepResult]:
        results: list[StepResult] = []
        staged: list[StagedChange] = []
        for step in phase_steps:
            started = mono_time()
            appended = 0
            for change in step.run(view, inputs):
                replace = self._arrow(view, change.replace, change.table)
                append = self._arrow(view, change.append, change.table)
                messages = self._arrow(view, change.messages, MESSAGES_TABLE)
                self._advance_view(view, change.table, replace, append)
                staged.append(StagedChange(change.table, replace, append, messages))
                appended += append.num_rows if append is not None else 0
            results.append(StepResult(StepIdentity(step.name, step.table), appended, elapsed_seconds(started)))
        self._commit(staged, inputs)
        return results

    @staticmethod
    def _arrow(view: FamilyContext, frame: object | None, table: str) -> pa.Table | None:
        return None if frame is None else conform(view.to_arrow(frame), table)

    @staticmethod
    def _advance_view(view: FamilyContext, table: str, replace: pa.Table | None, append: pa.Table | None) -> None:
        if replace is not None:
            view.register_table(table, view.from_arrow(replace).native)
        if append is not None:
            view.register_table(table, view.concat([view.get_table(table), view.from_arrow(append)]).native)

    def _commit(self, staged: list[StagedChange], inputs: steps.PhaseInputs) -> None:
        wh = self.warehouse
        for change in staged:
            if change.replace is not None:
                wh.replace(change.table, change.replace)
            if change.append is not None:
                wh.append(change.table, change.append)
        wh.batch_dates = self._with_batch_date(inputs)
        self.commit(wh.tables, wh.take_pending())
        for change in staged:
            if change.messages is not None:
                wh.emit(change.messages)

    def _with_batch_date(self, inputs: steps.PhaseInputs) -> pa.Table:
        recorded = self.warehouse.batch_dates
        if pc.any(pc.equal(recorded["batchid"], inputs.batch_id)).as_py() is True:
            return recorded
        row = pa.table(
            {
                "batchdate": pa.array([inputs.batch_date], recorded.schema.field("batchdate").type),
                "batchid": pa.array([inputs.batch_id], recorded.schema.field("batchid").type),
            }
        )
        return pa.concat_tables([recorded, row])
