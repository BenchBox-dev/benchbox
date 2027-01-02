from __future__ import annotations

from datetime import UTC, datetime, time
from typing import Any

import pyarrow as pa
import pytest

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks
from benchbox.core.tpcdi.dataframe.common import table_schema
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.schema import arrow_type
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

    def copy_file(self, connection: Any, relation: str, spec: Any, path: str) -> None:
        connection.execute(f"COPY {relation} FROM {path}")


def test_load_files_stages_typed_columns_then_copies_each_file():
    connection = Connection()

    Hooks(None).load_files(connection, "stage", SPEC, ["a", "b"])

    create, *copies = connection.statements
    assert create == 'CREATE TABLE stage ("id" INTEGER, "name" VARCHAR, "flag" BOOLEAN, "at" TIME, "filename" VARCHAR)'
    assert copies == ["COPY stage FROM a", "COPY stage FROM b"]
    with pytest.raises(FileNotFoundError):
        Hooks(None).load_files(connection, "stage", SPEC, [])


def test_export_gives_times_flags_and_naive_timestamps():
    times = Hooks(None).export_arrow(Connection([(1, "1:02:03", 1, "h", 2, "m", 3, "s", 1, 0)]), "DimTime")
    stamp = datetime(2020, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    messages = Hooks(None).export_arrow(Connection([(stamp, 2, "src", "text", "type", None)]), "DImessages")

    assert times.column("TimeValue").to_pylist() == [time(1, 2, 3)]
    assert times.column("MarketHoursFlag").to_pylist() == [True]
    assert messages.column("MessageDateAndTime").to_pylist() == [stamp.replace(tzinfo=None)]


def test_hooks_and_dataframe_arrow_types_keep_their_time_and_string_widths():
    times = Hooks(None).export_arrow(Connection([(1, "1:02:03", 1, "h", 2, "m", 3, "s", 1, 0)]), "DimTime")
    staged = table_schema("DimTime")

    assert times.schema.field("TimeValue").type == pa.time64("us")
    assert times.schema.field("HourDesc").type == pa.string()
    assert staged.field("TimeValue").type == pa.time64("ns")
    assert staged.field("HourDesc").type == pa.large_string()
    with pytest.raises(ValueError, match="BLOB"):
        arrow_type("BLOB")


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
