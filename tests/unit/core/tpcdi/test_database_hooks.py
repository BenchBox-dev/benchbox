from __future__ import annotations

from datetime import UTC, datetime, time
from typing import Any

import pytest

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks, bind_named_parameters, read_csv_rows
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.platforms.postgresql_tpcdi import PostgreSQLTPCDIHooks, copy_options

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

SPEC = parse_ingest_spec(
    "SELECT * FROM read_csv($path, delim = '|', header = true, filename = true, nullstr = '', "
    "columns = {'Id': 'INTEGER', 'Name': 'VARCHAR', 'Flag': 'BOOLEAN', 'At': 'TIME'})"
)


class Connection:
    autocommit = False

    def __init__(self, rows: list[tuple[Any, ...]] | None = None):
        self.statements: list[str] = []
        self.rows = rows or []

    def cursor(self) -> Connection:
        return self

    def execute(self, sql: str, parameters: Any = None) -> None:
        self.statements.append(sql)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows

    def commit(self) -> None:
        self.statements.append("COMMIT")


class Hooks(DatabaseAPIHooks):
    platform = "fake"
    insert_batch_rows = 2


def write_csv(tmp_path, text: str) -> str:
    path = tmp_path / "source.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_named_parameters_bind_outside_string_literals_and_casts():
    bound = bind_named_parameters("SELECT ':n', :n, x::int, :text", {"n": 3, "text": "a'b"})

    assert bound == "SELECT ':n', 3, x::int, 'a''b'"


def test_load_files_stages_typed_columns_and_inserts_in_bounded_batches(tmp_path):
    path = write_csv(tmp_path, 'Id|Name|Flag|At\n1|"a|b"|1|01:02:03\n2||0|\n3|it\'s|true|04:05:06\n')
    connection = Connection()

    Hooks(None).load_files(connection, "stage", SPEC, [path])

    create, first, second = connection.statements
    assert create == 'CREATE TABLE stage ("id" INTEGER, "name" VARCHAR, "flag" BOOLEAN, "at" TIME, "filename" VARCHAR)'
    assert f"(1, 'a|b', TRUE, CAST('01:02:03' AS TIME), '{path}'), (2, NULL, FALSE, NULL, " in first
    assert "'it''s'" in second


def test_a_row_with_the_wrong_number_of_fields_is_an_error(tmp_path):
    path = write_csv(tmp_path, "Id|Name|Flag|At\n1|a\n")

    with pytest.raises(ValueError, match="2 fields where 4"):
        list(read_csv_rows(path, SPEC))


def test_export_gives_times_flags_and_naive_timestamps():
    times = Hooks(None).export_arrow(Connection([(1, "1:02:03", 1, "h", 2, "m", 3, "s", 1, 0)]), "DimTime")
    stamp = datetime(2020, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    messages = Hooks(None).export_arrow(Connection([(stamp, 2, "src", "text", "type", None)]), "DImessages")

    assert times.column("TimeValue").to_pylist() == [time(1, 2, 3)]
    assert times.column("MarketHoursFlag").to_pylist() == [True]
    assert messages.column("MessageDateAndTime").to_pylist() == [stamp.replace(tzinfo=None)]


def test_postgresql_copy_options_follow_the_ingest_spec():
    options = copy_options(None, SPEC)

    assert "DELIMITER '|'" in options and "NULL ''" in options and "HEADER true" in options


def test_postgresql_copies_arrow_rows_into_text_columns():
    import pyarrow as pa

    connection = Connection()
    copied: list[Any] = []

    class Copy:
        def __enter__(self) -> Copy:
            return self

        def __exit__(self, *error: object) -> None:
            return None

        def write_row(self, row: Any) -> None:
            copied.append(row)

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *error: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            connection.statements.append(sql)

        def copy(self, sql: str) -> Copy:
            connection.statements.append(sql)
            return Copy()

    connection.cursor = Cursor

    PostgreSQLTPCDIHooks(None).load_arrow(connection, "stage", pa.table({"A": ["x", None]}))

    assert connection.statements[-1] == 'COPY stage ("a") FROM STDIN'
    assert copied == [("x",), (None,)]


def test_postgresql_writer_session_turns_autocommit_on():
    connection = Connection()

    PostgreSQLTPCDIHooks(None).writer_session(connection)

    assert connection.autocommit is True and connection.statements == ["COMMIT"]
