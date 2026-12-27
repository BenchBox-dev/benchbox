from __future__ import annotations

import pytest

from benchbox.core.tpcdi.etl import staging
from benchbox.core.tpcdi.etl.historical import TransformStep

duckdb = pytest.importorskip("duckdb")

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class CountingConnection:
    def __init__(self) -> None:
        self.database = duckdb.connect()
        self.counted: list[str] = []

    def execute(self, sql, *args):
        if sql.startswith("SELECT count(*) FROM "):
            self.counted.append(sql.rsplit(" ", 1)[1])
        return self.database.execute(sql, *args)


def step(tmp_path, name: str, table: str, sql: str) -> TransformStep:
    (tmp_path / f"{name}.sql").write_text(sql, encoding="utf-8")
    return TransformStep(name, table, tmp_path)


def run(connection, transform, row_counts):
    return staging.run_step(connection, transform, None, {}, table_exists=True, row_counts=row_counts).rows


@pytest.fixture
def connection(tmp_path, monkeypatch):
    monkeypatch.setattr(staging, "source_relation", lambda step: f"tpcdi_src_{step.name}")
    opened = CountingConnection()
    opened.database.execute("CREATE TABLE a (x INTEGER)")
    opened.database.execute("CREATE TABLE b (x INTEGER)")
    return opened


def test_a_known_count_is_reused_until_another_step_writes_the_table(connection, tmp_path):
    add_two = step(tmp_path, "add_two", "a", "INSERT INTO a VALUES (1), (2)")
    add_to_both = step(tmp_path, "add_to_both", "b", "INSERT INTO b VALUES (1); INSERT INTO a VALUES (3)")
    row_counts = {"a": 0, "b": 0}

    assert run(connection, add_two, row_counts) == 2
    assert run(connection, add_two, row_counts) == 2
    assert connection.counted == ["a", "a"]

    assert run(connection, add_to_both, row_counts) == 1
    assert run(connection, add_two, row_counts) == 2
    assert connection.counted == ["a", "a", "b", "a", "a"]


def test_a_failed_step_leaves_no_count_behind(connection, tmp_path):
    fails = step(tmp_path, "fails", "a", "INSERT INTO a VALUES (1); INSERT INTO a SELECT missing FROM a")
    add_two = step(tmp_path, "add_two", "a", "INSERT INTO a VALUES (1), (2)")
    row_counts = {"a": 0}

    with pytest.raises(duckdb.Error):
        run(connection, fails, row_counts)

    assert "a" not in row_counts
    assert run(connection, add_two, row_counts) == 2
