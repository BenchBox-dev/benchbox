from __future__ import annotations

import threading
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

import pytest

from benchbox.core.tpcdi.database_hooks import (
    DatabaseAPIHooks,
    HookSession,
    bind_named_parameters,
    read_csv_rows,
)
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

SPEC_SQL = (
    "SELECT * FROM read_csv($path, delim = '|', header = true, filename = true, nullstr = '', "
    "columns = {'Id': 'INTEGER', 'Name': 'VARCHAR', 'Flag': 'BOOLEAN', 'Day': 'DATE', "
    "'At': 'TIMESTAMP', 'Price': 'DECIMAL(8,2)'})"
)


class Cursor:
    def __init__(self, connection: Connection):
        self._connection = connection

    def execute(self, sql: str, parameters: Any = None) -> None:
        self._connection.executed.append((sql, parameters))
        if (hook := self._connection.on_execute) is not None:
            hook(sql)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._connection.rows

    def close(self) -> None:
        return None


class Connection:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None):
        self.executed: list[tuple[str, Any]] = []
        self.rows = rows or []
        self.on_execute = None
        self.closed = False

    def cursor(self) -> Cursor:
        return Cursor(self)

    def close(self) -> None:
        self.closed = True

    @property
    def statements(self) -> list[str]:
        return [sql for sql, _ in self.executed]


class Adapter:
    def __init__(self) -> None:
        self.streams: list[Connection] = []

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Connection:
        self.streams.append(Connection())
        return self.streams[-1]


class Hooks(DatabaseAPIHooks):
    platform = "fake"
    insert_batch_rows = 2


class IrreversibleHooks(Hooks):
    reversible_swap = False


def hooks_for(kind: type[Hooks] = Hooks) -> Hooks:
    return kind(Adapter())


def write_csv(tmp_path, text: str) -> str:
    path = tmp_path / "source.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_named_parameters_bind_outside_string_literals_and_casts():
    bound = bind_named_parameters("SELECT ':batch_id', :batch_id, x::int, 'it''s :batch_id'", {"batch_id": 3})

    assert bound == "SELECT ':batch_id', 3, x::int, 'it''s :batch_id'"


def test_string_parameters_are_quoted_and_backslashes_follow_the_engine():
    assert bind_named_parameters("SELECT :p", {"p": "a'b\\c"}) == "SELECT 'a''b\\c'"
    assert bind_named_parameters("SELECT :p", {"p": "a'b\\c"}, backslash_escapes=True) == "SELECT 'a\\'b\\\\c'"


def test_execute_binds_named_parameters_and_hands_back_the_cursor():
    connection = Connection()

    cursor = hooks_for().execute(connection, "SELECT :n", {"n": 7})

    assert connection.executed == [("SELECT 7", None)]
    assert isinstance(cursor, Cursor)


def test_native_parameters_are_left_to_the_driver():
    class Native(Hooks):
        native_parameters = True

    connection = Connection()
    Native(Adapter()).execute(connection, "SELECT %(n)s", {"n": 7})

    assert connection.executed == [("SELECT %(n)s", {"n": 7})]


def test_csv_reader_follows_the_spec_for_header_nulls_and_quoted_delimiters(tmp_path):
    spec = parse_ingest_spec(SPEC_SQL)
    path = write_csv(tmp_path, 'Id|Name|Flag|Day|At|Price\n1|"a|b"|1|2020-01-02|2020-01-02 03:04:05|3.50\n2||0|||\n')

    rows = list(read_csv_rows(path, spec))

    assert rows == [
        ["1", "a|b", "1", "2020-01-02", "2020-01-02 03:04:05", "3.50"],
        ["2", None, "0", None, None, None],
    ]


def test_load_files_stages_typed_columns_and_inserts_in_bounded_batches(tmp_path):
    spec = parse_ingest_spec(SPEC_SQL)
    path = write_csv(
        tmp_path,
        "Id|Name|Flag|Day|At|Price\n"
        "1|it's|true|2020-01-02|2020-01-02T03:04:05|3.50\n"
        "2||0|||\n"
        "3|c|1|2021-03-04|2021-03-04 05:06:07|0.10\n",
    )
    connection = Connection()

    hooks_for().load_files(connection, "stage", spec, [path])

    create, *inserts = connection.statements
    assert create == (
        'CREATE TABLE stage ("id" INTEGER, "name" VARCHAR, "flag" BOOLEAN, "day" DATE, "at" TIMESTAMP, '
        '"price" DECIMAL(8,2), "filename" VARCHAR)'
    )
    assert len(inserts) == 2
    assert inserts[0].count("), (") == 1 and inserts[1].count("), (") == 0
    assert "'it''s', TRUE, CAST('2020-01-02' AS DATE), CAST('2020-01-02 03:04:05' AS TIMESTAMP), 3.50" in inserts[0]
    assert "(2, NULL, FALSE, NULL, NULL, NULL" in inserts[0]
    assert inserts[0].count(f"'{path}'") == 2 and inserts[1].count(f"'{path}'") == 1


def test_load_files_without_input_is_an_error():
    spec = parse_ingest_spec(SPEC_SQL)

    with pytest.raises(FileNotFoundError):
        hooks_for().load_files(Connection(), "stage", spec, [])


def test_arrow_staging_holds_every_value_as_text():
    import pyarrow as pa

    connection = Connection()
    hooks_for().load_arrow(connection, "xml_stage", pa.table({"A": ["x", None], "B": [1, 2], "C": ["p", "q"]}))

    create, insert = connection.statements
    assert create == 'CREATE TABLE xml_stage ("a" VARCHAR, "b" VARCHAR, "c" VARCHAR)'
    assert insert == "INSERT INTO xml_stage (\"a\", \"b\", \"c\") VALUES ('x', '1', 'p'), (NULL, '2', 'q')"


def test_clone_copies_rows_except_for_the_shared_append_table():
    connection = Connection()
    hooks = hooks_for()

    hooks.clone_table(connection, "DimTrade", "DimTrade__shadow")
    hooks.clone_table(connection, "DImessages", "DImessages__shadow")

    assert connection.statements == [
        "DROP TABLE IF EXISTS DimTrade__shadow",
        "CREATE TABLE DimTrade__shadow AS SELECT * FROM DimTrade",
        "DROP TABLE IF EXISTS DImessages__shadow",
        "CREATE TABLE DImessages__shadow AS SELECT * FROM DImessages WHERE 1 = 0",
    ]


def test_publish_renames_each_table_in_turn_and_drops_the_clones():
    connection = Connection()

    hooks_for().publish(connection, {"DimTrade": "DimTrade__shadow", "DimCustomer": "DimCustomer__shadow"})

    assert connection.statements == [
        "ALTER TABLE DimTrade RENAME TO DimTrade__retired",
        "ALTER TABLE DimTrade__shadow RENAME TO DimTrade",
        "ALTER TABLE DimTrade__retired RENAME TO DimTrade__shadow",
        "ALTER TABLE DimCustomer RENAME TO DimCustomer__retired",
        "ALTER TABLE DimCustomer__shadow RENAME TO DimCustomer",
        "ALTER TABLE DimCustomer__retired RENAME TO DimCustomer__shadow",
        "DROP TABLE IF EXISTS DimTrade__shadow",
        "DROP TABLE IF EXISTS DimCustomer__shadow",
    ]


def test_publish_folds_the_shared_append_rows_into_the_clone_before_the_swap():
    connection = Connection()

    hooks_for().publish(connection, {"DImessages": "DImessages__shadow"})

    assert connection.statements[0] == "INSERT INTO DImessages__shadow SELECT * FROM DImessages"


def test_a_failed_publish_swaps_back_every_table_it_had_swapped():
    connection = Connection()
    hooks = hooks_for()

    def fail_second_table(sql: str) -> None:
        if sql.startswith("ALTER TABLE B__shadow RENAME TO B"):
            raise RuntimeError("engine refused")

    connection.on_execute = fail_second_table

    with pytest.raises(RuntimeError, match="engine refused"):
        hooks.publish(connection, {"A": "A__shadow", "B": "B__shadow"})

    swapped_back = [sql for sql in connection.statements if sql.startswith("ALTER TABLE A")]
    assert swapped_back[:3] == [
        "ALTER TABLE A RENAME TO A__retired",
        "ALTER TABLE A__shadow RENAME TO A",
        "ALTER TABLE A__retired RENAME TO A__shadow",
    ]
    assert swapped_back[3:] == swapped_back[:3]
    assert not any(sql.startswith("DROP TABLE") for sql in connection.statements)


def test_an_engine_that_cannot_exchange_tables_does_not_pretend_to_roll_back():
    connection = Connection()
    hooks = hooks_for(IrreversibleHooks)

    def fail_second_table(sql: str) -> None:
        if "B__shadow" in sql and sql.startswith("ALTER"):
            raise RuntimeError("engine refused")

    connection.on_execute = fail_second_table

    with pytest.raises(RuntimeError):
        hooks.publish(connection, {"A": "A__shadow", "B": "B__shadow"})

    assert sum("ALTER TABLE A RENAME TO" in sql for sql in connection.statements) == 1


def test_visibility_statements_wait_for_a_publication_in_progress():
    connection = Connection()
    hooks = hooks_for()
    inside_publish = threading.Event()
    release = threading.Event()
    answered = threading.Event()

    def pause(sql: str) -> None:
        if sql.startswith("ALTER TABLE T RENAME TO T__retired"):
            inside_publish.set()
            assert release.wait(5)

    connection.on_execute = pause
    visibility = hooks.visibility_session(connection)
    reader = threading.Thread(target=lambda: (hooks.execute(visibility, "SELECT 1"), answered.set()))
    publisher = threading.Thread(target=hooks.publish, args=(connection, {"T": "T__shadow"}))
    publisher.start()
    assert inside_publish.wait(5)
    reader.start()

    assert not answered.wait(0.2)
    release.set()
    publisher.join(5)
    reader.join(5)

    assert answered.is_set()


def test_a_visibility_session_closes_only_a_connection_it_opened():
    adapter = Adapter()
    hooks = Hooks(adapter)
    base = Connection()

    session = hooks.visibility_session(base)
    session.close()

    assert adapter.streams[0].closed and not base.closed

    class Shared(Hooks):
        def open_visibility_connection(self, connection: Any) -> Any:
            return self.shared_visibility_connection(connection)

    shared = Shared(adapter).visibility_session(base)
    shared.close()
    assert not base.closed


def test_a_writer_session_executes_through_the_hooks_and_unwraps_itself():
    connection = Connection(rows=[(5,)])
    hooks = hooks_for()
    session = hooks.writer_session(connection)

    assert isinstance(session, HookSession)
    assert session.execute("SELECT count(*) FROM t").fetchall() == [(5,)]
    assert hooks.writer_session(session).connection is connection


def test_export_gives_times_as_text_and_flags_as_booleans():
    row = (1, time(1, 2, 3), 1, "h", 2, "m", 3, "s", 1, 0)

    table = hooks_for().export_arrow(Connection(rows=[row]), "DimTime")

    assert table.column("TimeValue").to_pylist() == ["01:02:03"]
    assert table.column("MarketHoursFlag").to_pylist() == [True]
    assert table.column("OfficeHoursFlag").to_pylist() == [False]
    assert str(table.schema.field("HourID").type) == "int16"


def test_export_strips_time_zones_and_keeps_timestamps_exact():
    stamp = datetime(2020, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    row = (stamp, 2, "src", "text", "type", None)

    table = hooks_for().export_arrow(Connection(rows=[row]), "DImessages")

    assert table.column("MessageDateAndTime").to_pylist() == [datetime(2020, 1, 2, 3, 4, 5, 123456)]
    assert table.column("MessageData").to_pylist() == [None]


def test_export_turns_dates_and_decimals_from_text_into_values():
    from benchbox.core.tpcdi.schema import CORE_TABLES

    spec = next(table for table in CORE_TABLES.values() if table["name"] == "FactCashBalances")
    row = tuple(
        {"DATE": "2020-01-02", "BIGINT": 4, "INTEGER": 5}.get(str(column["type"]).upper(), "12.50")
        for column in spec["columns"]
    )

    table = hooks_for().export_arrow(Connection(rows=[row]), "FactCashBalances")

    dates = [name for name, column in zip(table.column_names, spec["columns"], strict=True) if column["type"] == "DATE"]
    cash = next(column["name"] for column in spec["columns"] if str(column["type"]).startswith("DECIMAL"))
    assert [table.column(name).to_pylist() for name in dates] == [[date(2020, 1, 2)]] * len(dates)
    assert table.column(cash).to_pylist() == [Decimal("12.50")]


def test_a_row_with_the_wrong_number_of_fields_is_an_error_not_a_silent_fix(tmp_path):
    spec = parse_ingest_spec(SPEC_SQL)
    path = write_csv(tmp_path, "Id|Name|Flag|Day|At|Price\n1|a|1\n")

    with pytest.raises(ValueError, match="3 fields where 6"):
        list(read_csv_rows(path, spec))


def test_a_swap_that_fails_midway_renames_back_what_it_renamed():
    connection = Connection()

    def fail_second_rename(sql: str) -> None:
        if sql == "ALTER TABLE T__shadow RENAME TO T":
            raise RuntimeError("engine refused")

    connection.on_execute = fail_second_rename

    with pytest.raises(RuntimeError):
        hooks_for().swap(connection, "T", "T__shadow")

    assert connection.statements[-1] == "ALTER TABLE T__retired RENAME TO T"


def test_time_values_are_cast_when_the_engine_stages_a_time_type():
    assert hooks_for().value_literal("01:02:03", "TIME") == "CAST('01:02:03' AS TIME)"

    class TimeAsText(Hooks):
        column_types = {"TIME": "VARCHAR(16)"}

    assert TimeAsText(Adapter()).value_literal("01:02:03", "TIME") == "'01:02:03'"
