from __future__ import annotations

from functools import cache

from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, source_relation
from benchbox.core.tpcdi.schema import TABLES

FILENAME_COLUMN = "filename"
MARKET_DATE_COLUMNS = {"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}


@cache
def table_column_types() -> dict[str, dict[str, str]]:
    return {
        table: {column["name"]: str(column["type"]) for column in spec["columns"]} for table, spec in TABLES.items()
    }


@cache
def staged_columns() -> dict[str, list[str]]:
    staged: dict[str, list[str]] = {}
    for step in (*INGEST_STEPS, *INCREMENTAL_INGEST_STEPS):
        spec = parse_ingest_spec(step.path.read_text(encoding="utf-8"))
        if spec is not None:
            names = [name.lower() for name, _ in spec.columns]
            staged[source_relation(step)] = [*names, FILENAME_COLUMN] if spec.filename else names
    return staged
