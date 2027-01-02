from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from benchbox import ReadPrimitives
from benchbox.core.connection import DatabaseConnection
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives import benchmark as read_primitives
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.sampling_sql import SAMPLING_QUERIES

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ILIKE_QUERY = "string_ilike_predicate_start"


class RecordingConnection:
    def __init__(self, dialect: str | None = None) -> None:
        self.dialect = dialect
        self.statements: list[str] = []

    def execute(self, sql: str) -> Any:
        self.statements.append(sql)
        return SimpleNamespace(fetchall=lambda: [(1,)])


@pytest.fixture
def primitives(tmp_path) -> ReadPrimitivesBenchmark:
    return ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)


@pytest.fixture
def sqlite_database(primitives):
    connection = sqlite3.connect(":memory:")
    connection.executescript(primitives.get_create_tables_sql(dialect="sqlite"))
    for key, name in enumerate(("Brown box", "brOWN bag", "green box")):
        connection.execute(
            "INSERT INTO part VALUES (?, ?, 'm', 'b', 't', 1, 'c', 1.0, 'x')",
            (key, name),
        )
    yield connection
    connection.close()


def test_ilike_queries_run_on_sqlite_through_the_public_class(primitives, sqlite_database) -> None:
    source = primitives.get_query(ILIKE_QUERY)
    assert "ILIKE" in source.upper()
    with pytest.raises(sqlite3.OperationalError, match="ILIKE"):
        sqlite_database.execute(source)
    facade = ReadPrimitives(scale_factor=0.01, output_dir=primitives.output_dir)

    for query_id, sql in primitives.get_queries().items():
        if "ILIKE" in sql.upper():
            assert isinstance(facade.execute_query(query_id, sqlite_database), list), query_id


def test_every_query_the_catalog_keeps_runs_on_sqlite(primitives, sqlite_database) -> None:
    kept = primitives.get_queries(dialect="sqlite")
    assert len(kept) > 150

    result = primitives.run_benchmark(sqlite_database, queries=list(kept), iterations=1)

    failures = {
        query_id: entry["iterations"][0]["error"]
        for query_id, entry in result["queries"].items()
        if not entry["iterations"][0]["success"]
    }
    assert failures == {}
    assert {query_id: entry["sql_text"] for query_id, entry in result["queries"].items()} == kept


def test_a_query_skipped_on_the_dialect_is_refused_and_recorded(primitives, sqlite_database) -> None:
    skipped = next(iter(set(primitives.get_queries()) - set(primitives.get_queries(dialect="sqlite"))))

    with pytest.raises(QuerySkippedError):
        primitives.execute_query(skipped, sqlite_database)
    iteration = primitives.run_benchmark(sqlite_database, queries=[skipped])["queries"][skipped]["iterations"][0]

    assert iteration["success"] is False
    assert iteration["error"]


@pytest.mark.parametrize("wrap", [lambda connection: connection, DatabaseConnection])
def test_the_driver_names_the_dialect(primitives, sqlite_database, wrap) -> None:
    assert read_primitives._connection_dialect(wrap(sqlite_database)) == "sqlite"
    with duckdb.connect() as connection:
        assert read_primitives._connection_dialect(wrap(connection)) == "duckdb"


def test_a_declared_dialect_selects_the_translation(primitives) -> None:
    connection = RecordingConnection("sqlite")

    primitives.execute_query(ILIKE_QUERY, connection)

    assert connection.statements == [primitives.get_queries(dialect="sqlite")[ILIKE_QUERY]]
    assert "ILIKE" not in connection.statements[0].upper()


@pytest.mark.parametrize(
    ("declared", "expected"),
    [("postgresql", "postgres"), ("SQLite", "sqlite"), ("no_such_dialect", "sqlite"), ("standard", "sqlite")],
)
def test_a_declared_name_is_resolved_or_gives_way_to_the_driver(sqlite_database, declared: str, expected: str) -> None:
    connection = DatabaseConnection(sqlite_database, dialect=declared)

    assert read_primitives._connection_dialect(connection) == expected


def test_an_unknown_connection_gets_the_source_sql_and_no_sampling(primitives) -> None:
    connection = RecordingConnection()

    primitives.execute_query(ILIKE_QUERY, connection)
    with pytest.raises(QuerySkippedError, match="known SQL dialect"):
        primitives.execute_query(next(iter(SAMPLING_QUERIES)), connection)

    assert connection.statements == [primitives.get_query(ILIKE_QUERY)]


def test_translation_is_outside_the_query_timer(primitives, monkeypatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(read_primitives, "mono_time", lambda: clock.now)
    monkeypatch.setattr(read_primitives, "elapsed_seconds", lambda start: clock.now - start)
    translate = primitives.translate_query_text

    def slow_translation(*args: Any, **kwargs: Any) -> str:
        clock.now += 1000
        return translate(*args, **kwargs)

    class TimedConnection(RecordingConnection):
        def execute(self, sql: str) -> Any:
            clock.now += 2
            return super().execute(sql)

    monkeypatch.setattr(primitives, "translate_query_text", slow_translation)

    entry = primitives.run_benchmark(TimedConnection("sqlite"), queries=[ILIKE_QUERY], iterations=2)["queries"][
        ILIKE_QUERY
    ]

    assert clock.now >= 1004
    assert [iteration["time"] for iteration in entry["iterations"]] == [2, 2]
