from __future__ import annotations

from functools import cache

from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, source_relation
from benchbox.core.tpcdi.schema import TABLES
from benchbox.utils.dialect_utils import parse_sql_statements, sql_expressions

FILENAME_COLUMN = "filename"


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


@cache
def temporary_relations() -> list[str]:
    exp = sql_expressions()
    names: list[str] = []
    for step in (*HISTORICAL_STEPS, *INCREMENTAL_STEPS):
        for statement in parse_sql_statements(step.path.read_text(encoding="utf-8"), "duckdb"):
            if isinstance(statement, exp.Create) and statement.find(exp.TemporaryProperty) is not None:
                name = statement.this.name
                if name not in names:
                    names.append(name)
    return names
