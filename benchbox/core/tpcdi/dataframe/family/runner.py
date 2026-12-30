from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.dataframe.common import StepIdentity, Warehouse, conform
from benchbox.core.tpcdi.dataframe.family import (
    cash_watches,
    customer,
    finwire,
    prospect,
    staging,
    static,
    steps,
    trade,
)
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, IngestStep, StepResult
from benchbox.core.tpcdi.schema import CORE_TABLES
from benchbox.utils.clock import elapsed_seconds, mono_time

MESSAGES_TABLE = "DImessages"
COMMIT_STEP = StepIdentity("delta_commit", "DeltaLake")
Commit = Callable[[Mapping[str, pa.Table], Mapping[str, "pa.Table | None"]], None]


@dataclass(frozen=True)
class FamilyTransforms:
    historical: Sequence[steps.FamilyStep]
    incremental: Sequence[steps.FamilyStep]
    historical_ingest: Sequence[IngestStep]
    incremental_ingest: Sequence[IngestStep]


FAMILY_TRANSFORMS: dict[str, FamilyTransforms] = {
    "expression": FamilyTransforms(
        historical=(
            *static.HISTORICAL_STEPS,
            steps.FamilyStep(
                "dim_company", "DimCompany", (staging.FINWIRE, "Industry", "StatusType"), finwire.dim_company
            ),
            steps.FamilyStep(
                "dim_security", "DimSecurity", (staging.FINWIRE, "DimCompany", "StatusType"), finwire.dim_security
            ),
            steps.FamilyStep("financial", "Financial", (staging.FINWIRE, "DimCompany"), finwire.financial),
            steps.FamilyStep(
                "dim_customer",
                "DimCustomer",
                (staging.CUSTOMER_MGMT, staging.PROSPECT_RAW, "StatusType", "TaxRate"),
                customer.historical,
            ),
            steps.HISTORICAL_STEPS[0],
            steps.FamilyStep(
                "prospect",
                "Prospect",
                (staging.PROSPECT_RAW, "DimCustomer", "DimDate", "StatusType"),
                prospect.historical,
            ),
            steps.FamilyStep(
                "dim_trade",
                "DimTrade",
                (
                    trade.TRADE_RAW,
                    trade.TRADE_HISTORY_RAW,
                    "DimAccount",
                    "DimDate",
                    "DimTime",
                    "DimSecurity",
                    "StatusType",
                    "TradeType",
                ),
                trade.historical,
            ),
            steps.FamilyStep(
                "fact_cash_balances",
                "FactCashBalances",
                (cash_watches.CASH_RAW, "DimAccount", "DimDate"),
                cash_watches.cash_historical,
            ),
            steps.FamilyStep("fact_holdings", "FactHoldings", (trade.HOLDING_RAW, "DimTrade"), trade.holdings),
            steps.FamilyStep(
                "fact_watches",
                "FactWatches",
                (cash_watches.WATCH_RAW, "DimCustomer", "DimDate", "DimSecurity"),
                cash_watches.watches_historical,
            ),
            steps.HISTORICAL_STEPS[1],
        ),
        incremental=(
            steps.FamilyStep(
                "dim_customer",
                "DimCustomer",
                (staging.CUSTOMER_RAW, staging.PROSPECT_RAW, "Prospect", "StatusType", "TaxRate"),
                customer.incremental,
            ),
            steps.INCREMENTAL_STEPS[0],
            steps.FamilyStep(
                "prospect",
                "Prospect",
                (staging.PROSPECT_RAW, "DimCustomer", "DimDate", "StatusType"),
                prospect.incremental,
            ),
            steps.FamilyStep(
                "dim_trade",
                "DimTrade",
                (trade.TRADE_RAW, "DimAccount", "DimDate", "DimTime", "DimSecurity", "StatusType", "TradeType"),
                trade.incremental,
            ),
            steps.FamilyStep(
                "fact_cash_balances",
                "FactCashBalances",
                (cash_watches.CASH_RAW, "DimAccount", "DimDate"),
                cash_watches.cash_incremental,
            ),
            steps.FamilyStep("fact_holdings", "FactHoldings", (trade.HOLDING_RAW, "DimTrade"), trade.holdings),
            steps.FamilyStep(
                "fact_watches",
                "FactWatches",
                (cash_watches.WATCH_RAW, "DimCustomer", "DimDate", "DimSecurity"),
                cash_watches.watches_incremental,
            ),
            steps.INCREMENTAL_STEPS[1],
        ),
        historical_ingest=INGEST_STEPS,
        incremental_ingest=INCREMENTAL_INGEST_STEPS,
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
        return self._phase(self.transforms.historical, self.transforms.historical_ingest, steps.HISTORICAL_BATCH)

    def incremental(self, batch_id: int) -> list[StepResult]:
        return self._phase(self.transforms.incremental, self.transforms.incremental_ingest, batch_id)

    def _phase(
        self, phase_steps: Sequence[steps.FamilyStep], catalog: Sequence[IngestStep], batch_id: int
    ) -> list[StepResult]:
        batch_dir = self.staging_dir / f"Batch{batch_id}"
        required = {name for step in phase_steps for name in (step.table, *step.reads)}
        view = self.ctx.snapshot()
        for table in sorted(required.intersection(CORE_TABLES)):
            with step_timings.step(table), step_timings.timed("conversion"):
                view.register_table(table, view.from_arrow(self.warehouse.tables[table]).native)
        started = mono_time()
        inputs = steps.PhaseInputs(batch_id, read_batch_date(batch_dir))
        results = [StepResult(StepIdentity("batch_date", "BatchDate"), 1, elapsed_seconds(started))]
        step_timings.add("preparation", results[0].seconds, "batch_date")
        results.extend(self._ingest_results(staging.register_batch(view, batch_dir, batch_id, catalog, required)))
        return results + self._publish(view, phase_steps, inputs)

    @staticmethod
    def _ingest_results(ingested: Iterator[staging.IngestResult]) -> Iterator[StepResult]:
        started = mono_time()
        for name, table, rows in ingested:
            finished = mono_time()
            seconds = elapsed_seconds(started, finished)
            step_timings.add("ingest", seconds, name)
            yield StepResult(StepIdentity(name, table), rows, seconds)
            started = finished

    def _publish(
        self, view: FamilyContext, phase_steps: Sequence[steps.FamilyStep], inputs: steps.PhaseInputs
    ) -> list[StepResult]:
        results: list[StepResult] = []
        staged: list[StagedChange] = []
        sizes = {name: self.warehouse.rows(name) for name in {step.table for step in phase_steps}}
        for step in phase_steps:
            started = mono_time()
            added = 0
            with step_timings.step(step.name), step_timings.timed("execution"):
                for change in step.run(view, inputs):
                    replace = self._arrow(view, change.replace, change.table)
                    append = self._arrow(view, change.append, change.table)
                    messages = self._arrow(view, change.messages, MESSAGES_TABLE)
                    with step_timings.timed("conversion"):
                        self._advance_view(view, change.table, replace, append)
                    staged.append(StagedChange(change.table, replace, append, messages))
                    before = sizes[change.table]
                    after = before if replace is None else replace.num_rows
                    if append is not None:
                        after += append.num_rows
                    sizes[change.table] = after
                    added += after - before
            results.append(StepResult(StepIdentity(step.name, step.table), added, elapsed_seconds(started)))
        started = mono_time()
        self._commit(staged, inputs)
        results.append(StepResult(COMMIT_STEP, 0, elapsed_seconds(started)))
        step_timings.add("publication", results[-1].seconds, COMMIT_STEP.name)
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
        messages = [change.messages for change in staged if change.messages is not None and change.messages.num_rows]
        if messages:
            wh.emit(pa.concat_tables(messages))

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
