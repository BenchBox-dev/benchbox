from __future__ import annotations

import re
import sqlite3
from collections import deque
from collections.abc import Callable
from typing import Any

import pytest

from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection
from benchbox.platforms.redshift import RedshiftAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _DriverlessCursor:
    def __init__(self, session: Any) -> None:
        self._session = session
        self.ps: dict[str, Any] = {"row_desc": []}
        self._cached_rows: deque[list[Any]] = deque()

    @property
    def description(self) -> list[tuple[Any, ...]] | None:
        return [(column["label"].decode(), *[None] * 6) for column in self.ps["row_desc"]] or None

    def execute(self, operation: str, args: Any = None) -> _DriverlessCursor:
        self._session.execute(self, operation, args)
        return self

    def fetchall(self) -> tuple[list[Any], ...]:
        if not self.ps["row_desc"]:
            raise RuntimeError("no result set")
        rows = tuple(self._cached_rows)
        self._cached_rows.clear()
        return rows

    def fetchone(self) -> list[Any] | None:
        if not self.ps["row_desc"]:
            raise RuntimeError("no result set")
        return self._cached_rows.popleft() if self._cached_rows else None

    def close(self) -> None:
        return None


def _driver_cursor(session: Any) -> Any:
    return pytest.importorskip("redshift_connector").Cursor(session, paramstyle="format")


class _SqliteBackedSession:
    autocommit = True
    in_transaction = False
    _client_encoding = "utf8"
    _sock = object()

    def __init__(self, make_cursor: Callable[[Any], Any]) -> None:
        self._make_cursor = make_cursor
        self.db = sqlite3.connect(":memory:")
        self.db.create_function("pg_backend_pid", 0, lambda: 1)

    def cursor(self) -> Any:
        return self._make_cursor(self)

    def execute(self, cursor: Any, operation: str, args: Any) -> None:
        result = self.db.execute(re.sub(r"\bDATE (?=')", "", operation))
        columns = result.description or ()
        cursor.ps = {"row_desc": [{"label": column[0].encode(), "type_oid": 25} for column in columns]}
        cursor._cached_rows = deque(list(row) for row in result.fetchall())


@pytest.fixture(params=[_DriverlessCursor, _driver_cursor], ids=["driverless", "driver"])
def session(request: pytest.FixtureRequest) -> _SqliteBackedSession:
    return _SqliteBackedSession(request.param)


@pytest.fixture()
def adapter(monkeypatch: pytest.MonkeyPatch) -> RedshiftAdapter:
    monkeypatch.setattr("benchbox.platforms.redshift.check_platform_dependencies", lambda *_, **__: (True, []))
    return RedshiftAdapter(host="h", username="u", password="p", database="shop")


def test_statements_without_a_result_set_succeed_and_queries_are_unchanged(adapter, session):
    def run(sql: str) -> dict[str, Any]:
        return adapter.execute_query(session, sql, "q")

    for statement in ("CREATE TABLE t (n INTEGER)", "INSERT INTO t VALUES (1), (2)"):
        result = run(statement)
        assert (result["status"], result["rows_returned"], result["first_row"]) == ("SUCCESS", 0, None), result

    rows = run("SELECT n FROM t ORDER BY n")
    assert (rows["status"], rows["rows_returned"], rows["first_row"]) == ("SUCCESS", 2, [1])
    empty = run("SELECT n FROM t WHERE n > 2")
    assert (empty["status"], empty["rows_returned"], empty["first_row"]) == ("SUCCESS", 0, None)
    failed = run("INSERT INTO missing VALUES (1)")
    assert (failed["status"], failed["error_type"]) == ("FAILED", "OperationalError")
    assert "no such table: missing" in failed["error"]


@pytest.mark.parametrize("benchmark_class", [TransactionPrimitivesBenchmark, WritePrimitivesBenchmark])
def test_primitives_setup_completes_through_the_adapter(adapter, session, benchmark_class):
    session.db.executescript(TPCHBenchmark(scale_factor=0.01).get_create_tables_sql())
    for (table,) in session.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        width = len(session.db.execute(f"PRAGMA table_info({table})").fetchall())
        session.db.execute(f"INSERT INTO {table} VALUES ({', '.join('1' * width)})")
    session.db.execute("INSERT INTO customer SELECT * FROM customer")
    session.db.execute("UPDATE customer SET c_custkey = 21 WHERE rowid = 2")

    result = benchmark_class(scale_factor=0.01).setup(PlatformAdapterConnection(session, adapter), dialect="redshift")

    assert result["success"]
    assert result["tables_created"]
    for table in result["tables_created"]:
        count = session.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert count == result["table_row_counts"][table]
    if benchmark_class is WritePrimitivesBenchmark:
        changes = session.db.execute("SELECT change_type, COUNT(*) FROM scd2_ops_stage_customer GROUP BY 1")
        assert dict(changes.fetchall()) == {"changed": 1, "unchanged": 1, "new": 1}
