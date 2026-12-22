from __future__ import annotations

from collections.abc import Callable

from benchbox.core.tpcdi.dataframe.common import OPEN_END, table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.staging import input_table
from benchbox.core.tpcdi.dataframe.family.steps import FamilyStep, PhaseInputs, TableChange, _target
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS
from benchbox.core.tpcdi.schema import CORE_TABLES


def _load(table: str) -> Callable[[FamilyContext, PhaseInputs], list[TableChange]]:
    def run(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
        raw = ctx.get_table(f"{table}Raw")
        rows = raw.select(*[_target(ctx, ctx.col(name.lower()), table, name) for name in table_schema(table).names])
        return [TableChange(table, replace=rows)]

    return run


def dim_broker(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    first_date = ctx.get_table("DimDate").select(col("DateValue").min().alias("first_date"))
    employees = ctx.get_table("DimBrokerRaw").filter(col("employeejobcode") == 314).join(first_date, how="cross")
    values = (
        col("employeeid"),
        col("employeeid"),
        col("managerid"),
        col("employeefirstname"),
        col("employeelastname"),
        col("employeemi"),
        col("employeebranch"),
        col("employeeoffice"),
        col("employeephone"),
        lit(True),
        lit(inputs.batch_id),
        col("first_date"),
        lit(OPEN_END),
    )
    rows = employees.select(
        *[
            _target(ctx, value, "DimBroker", name)
            for name, value in zip(table_schema("DimBroker").names, values, strict=True)
        ]
    )
    return [TableChange("DimBroker", replace=rows)]


HISTORICAL_STEPS = (
    *(
        FamilyStep(step.name, step.table, (input_table(step),), _load(step.table))
        for step in INGEST_STEPS
        if step.table in CORE_TABLES and step.table != "DimBroker"
    ),
    FamilyStep("dim_broker", "DimBroker", ("DimDate", "DimBrokerRaw"), dim_broker),
)
