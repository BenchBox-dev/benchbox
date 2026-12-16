import os
import tempfile
from pathlib import Path

import pytest

from benchbox.platforms.paired_layout import observe_layout

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_COLUMNS = "l_quantity DOUBLE PRECISION, l_discount DOUBLE PRECISION, l_tax DOUBLE PRECISION"


@pytest.fixture(scope="module")
def server_uri():
    pgserver = pytest.importorskip("pgserver")
    with tempfile.TemporaryDirectory(dir="/tmp" if os.name == "posix" else None) as directory:
        server = pgserver.get_server(Path(directory), cleanup_mode="stop")
        try:
            yield server.get_uri()
        finally:
            server.cleanup()


@pytest.fixture
def connection(server_uri):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(server_uri) as conn:
        yield conn


def _execute(connection, statement):
    cursor = connection.cursor()
    try:
        cursor.execute(statement)
    finally:
        cursor.close()


def _temp_lineitem(connection, columns=_COLUMNS):
    _execute(connection, "DROP TABLE IF EXISTS pg_temp.lineitem")
    _execute(connection, f"CREATE TEMP TABLE lineitem ({columns})")


def test_nullable_versus_not_null_and_constraints(connection):
    _temp_lineitem(connection)
    nullable = observe_layout("postgres", connection)
    assert nullable["status"] == "observed"
    assert nullable["storage"] == "native_table"
    assert {v["nullable"] for v in nullable["columns"].values()} == {True}
    assert nullable["logical_elimination_hints"] == []
    _temp_lineitem(
        connection,
        "l_quantity DOUBLE PRECISION NOT NULL PRIMARY KEY, l_discount DOUBLE PRECISION NOT NULL, "
        "l_tax DOUBLE PRECISION NOT NULL CHECK (l_tax >= 0)",
    )
    strict = observe_layout("postgres", connection)
    assert {v["nullable"] for v in strict["columns"].values()} == {False}
    assert strict["constraints"]["primary_key"] == 1
    assert strict["constraints"]["check"] == 1
    assert strict["credit"] == "none"


def test_index_versus_no_index(connection):
    _temp_lineitem(connection)
    assert observe_layout("postgres", connection)["indexes"] == {"count": 0, "probe_columns": []}
    _execute(connection, "CREATE INDEX lineitem_quantity_idx ON lineitem (l_quantity)")
    indexed = observe_layout("postgres", connection)
    assert indexed["indexes"] == {"count": 1, "probe_columns": ["l_quantity"]}
    assert "index_on_probe_column" in indexed["scan_pruning_hints"]
    assert indexed["logical_elimination_hints"] == []


def test_view_has_unknown_nullability(connection):
    _execute(connection, "DROP TABLE IF EXISTS pg_temp.lineitem")
    _execute(connection, "DROP VIEW IF EXISTS pg_temp.lineitem")
    _execute(connection, "CREATE TEMP TABLE lineitem_base (l_quantity DOUBLE PRECISION NOT NULL)")
    _execute(connection, "CREATE TEMP VIEW lineitem AS SELECT * FROM lineitem_base")
    layout = observe_layout("postgres", connection)
    assert layout["storage"] == "view"
    assert {v["nullable"] for v in layout["columns"].values()} == {None}
    assert layout["logical_elimination_hints"] == []
