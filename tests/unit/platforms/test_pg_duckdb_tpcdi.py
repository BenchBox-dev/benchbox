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


class Adapter:
    def __init__(self, reader: Connection):
        self.reader = reader

    def new_stream_connection(self, connection: Any, benchmark_type: str) -> Connection:
        return self.reader


def test_share_skips_the_visibility_reader_and_splits_the_audit():
    reader, loader, writer = Connection(), Connection(), Connection()
    hooks = PgDuckDBTPCDIHooks(Adapter(reader))
    hooks.prepare_session(loader)
    session = hooks.visibility_session(loader)

    hooks.execute(writer, "CREATE TEMPORARY TABLE x AS SELECT DateValue FROM DimDate")
    hooks.execute(loader, "INSERT INTO t SELECT 1")
    hooks.execute(loader, "COMMIT")
    hooks.execute(session, "SELECT DateValue FROM DimDate")
    hooks.audit_starting(loader)
    hooks.execute(loader, "SELECT 1 FROM tpcdi_src_audit_dvalues")
    assert "EXPLAIN SELECT 1 FROM tpcdi_src_audit_dvalues" in loader.statements
    hooks.execute(loader, "SELECT DateValue FROM DimDate")
    hooks.audit_finished(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")

    assert "EXPLAIN SELECT DateValue FROM DimDate" not in loader.statements
    engine = hooks.observed_engine({"requested": "default"}, loader)
    assert hooks.observed_engine({"requested": "default"}, None) == engine

    assert engine["observed"] == "mixed"
    assert engine["observed_native_share"] == {
        "etl": 0.5,
        "etl_duckdb_statements": 1,
        "etl_statements": 2,
        "audit": 0.5,
        "audit_duckdb_statements": 1,
        "audit_statements": 2,
    }
    assert reader.statements == ["SELECT DateValue FROM DimDate"]


def test_a_run_that_never_reached_the_audit_records_no_share():
    hooks, loader = PgDuckDBTPCDIHooks(None), Connection()
    hooks.prepare_session(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")

    assert hooks.observed_engine({"observed": "not_captured"}, loader) == {"observed": "not_captured"}


def test_a_failed_audit_plan_records_why_no_share_was_captured():
    hooks, loader = PgDuckDBTPCDIHooks(None), Connection()
    hooks.prepare_session(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")
    hooks.audit_starting(loader)
    hooks.execute(loader, "SELECT DateValue FROM DimDate")
    hooks.audit_finished(loader)
    broken = Connection()
    broken.execute = None

    for connection in (broken, loader):
        engine = hooks.observed_engine({"observed": "not_captured"}, connection)
        assert engine["observed_reason"].startswith("EXPLAIN of the audit failed")
        assert "observed_native_share" not in engine


def test_an_unrecognised_plan_is_reported_instead_of_counted_as_postgresql():
    hooks, loader = PgDuckDBTPCDIHooks(None), Connection()
    hooks.prepare_session(loader)
    loader.fetchall = lambda: [("Unknown node",)]
    hooks.execute(loader, "SELECT DateValue FROM DimDate")
    hooks.audit_starting(loader)
    hooks.audit_finished(loader)

    engine = hooks.observed_engine({"observed": "not_captured"}, loader)

    assert engine["observed"] == "not_captured"
    assert "unrecognised plan: ['Unknown node']" in engine["observed_reason"]
    assert "observed_native_share" not in engine
