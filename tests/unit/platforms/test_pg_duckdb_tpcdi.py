from __future__ import annotations

from typing import Any

import pytest

from benchbox.platforms.pg_duckdb_tpcdi import PgDuckDBTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

DUCKDB_PLAN = ["Custom Scan (DuckDBScan)  (cost=0.00..0.00 rows=0 width=0)"]
POSTGRES_PLAN = ["Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)"]


class Connection:
    autocommit = True

    def __init__(self):
        self.statements: list[str] = []
        self.plan: list[str] = []

    def cursor(self) -> Connection:
        return self

    def execute(self, sql: str, parameters: Any = None) -> None:
        self.statements.append(sql)
        self.plan = DUCKDB_PLAN if "DateValue" in sql else POSTGRES_PLAN

    def fetchall(self) -> list[tuple[str]]:
        return [(line,) for line in self.plan]


def test_share_counts_only_the_loading_connection_and_splits_the_audit():
    hooks, loader, reader = PgDuckDBTPCDIHooks(None), Connection(), Connection()
    hooks.prepare_session(loader)

    hooks.execute(loader, "CREATE TEMPORARY TABLE x AS SELECT DateValue FROM DimDate")
    hooks.execute(loader, "INSERT INTO t SELECT 1")
    hooks.execute(loader, "COMMIT")
    hooks.execute(reader, "SELECT DateValue FROM DimDate")
    hooks.audit_starting(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")
    hooks.audit_finished(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")

    engine = hooks.observed_engine({"requested": "default"})

    assert engine["observed"] == "mixed"
    assert engine["observed_native_share"] == {
        "etl": 0.5,
        "etl_duckdb_statements": 1,
        "etl_statements": 2,
        "audit": 1.0,
        "audit_duckdb_statements": 1,
        "audit_statements": 1,
    }
    assert reader.statements == ["SELECT DateValue FROM DimDate"]


def test_a_run_that_never_reached_the_audit_records_no_share():
    hooks, loader = PgDuckDBTPCDIHooks(None), Connection()
    hooks.prepare_session(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")

    assert hooks.observed_engine({"observed": "not_captured"}) == {"observed": "not_captured"}
