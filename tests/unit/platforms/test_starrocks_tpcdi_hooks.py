from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.platforms.starrocks_tpcdi import StarRocksTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

SPEC = parse_ingest_spec(
    "SELECT * FROM read_csv($path, delim = ',', header = true, quote = '\"', filename = true, nullstr = '', "
    "columns = {'Id': 'INTEGER', 'Name': 'VARCHAR', 'At': 'TIME', 'Seen': 'TIMESTAMP'})"
)


class Connection:
    def __init__(self, fail_on: str | None = None) -> None:
        self.statements: list[str] = []
        self.wrapped: list[str] = []
        self.fail_on = fail_on
        self.closed = False

    def cursor(self) -> Connection:
        return self

    def fetchall(self) -> list[tuple[str]]:
        return [("Id",), ("Name",)]

    def execute(self, sql: str) -> Connection:
        if sql.startswith("CREATE TABLE IF NOT EXISTS"):
            self.wrapped.append(sql)
        else:
            self.statements.append(sql)
        if self.fail_on and sql.startswith(self.fail_on):
            raise RuntimeError("injected")
        return self

    def close(self) -> None:
        self.closed = True


class Adapter:
    def __init__(self) -> None:
        self.opened = Connection()

    def open_session(self) -> Connection:
        return self.opened


SWAPS = {"DImessages": "DImessages__shadow", "DimCustomer": "DimCustomer__shadow"}


def overwrite(source: str) -> str:
    return f"INSERT OVERWRITE DimCustomer (`Id`, `Name`) SELECT `Id`, `Name` FROM {source}"


def writes(connection: Connection) -> list[str]:
    return [sql for sql in connection.statements if sql.startswith("INSERT")]


def test_publish_overwrites_each_table_then_appends_the_messages():
    connection = Connection()

    StarRocksTPCDIHooks(Adapter()).publish(connection, SWAPS)

    assert writes(connection) == [
        overwrite("DimCustomer__shadow"),
        "INSERT INTO DImessages SELECT * FROM DImessages__shadow",
    ]
    assert connection.statements[-3:] == [
        "DROP TABLE IF EXISTS DImessages__shadow",
        "DROP TABLE IF EXISTS DimCustomer__shadow",
        "DROP TABLE IF EXISTS DimCustomer__previous",
    ]


def test_publish_restores_the_saved_tables_when_the_message_append_fails():
    connection = Connection(fail_on="INSERT INTO DImessages ")

    with pytest.raises(RuntimeError, match="injected"):
        StarRocksTPCDIHooks(Adapter()).publish(connection, SWAPS)

    assert writes(connection) == [
        overwrite("DimCustomer__shadow"),
        "INSERT INTO DImessages SELECT * FROM DImessages__shadow",
        overwrite("DimCustomer__previous"),
    ]
    assert connection.statements[-1] == "DROP TABLE IF EXISTS DimCustomer__previous"


def test_publish_keeps_the_saved_table_when_restoring_it_fails():
    connection = Connection(fail_on="INSERT OVERWRITE DimCustomer ")

    with pytest.raises(RuntimeError, match="injected"):
        StarRocksTPCDIHooks(Adapter()).publish(connection, SWAPS)

    assert "DROP TABLE IF EXISTS DimCustomer__previous" not in connection.statements[-2:]
    assert connection.statements[-1] == overwrite("DimCustomer__previous")


@pytest.mark.parametrize(
    ("drop_error", "raised_error"), [(OSError, RuntimeError), (KeyboardInterrupt, KeyboardInterrupt)]
)
def test_publish_drops_every_copy_when_saving_one_fails(drop_error, raised_error):
    class FailingCopy(Connection):
        def execute(self, sql: str) -> Connection:
            super().execute(sql)
            if sql.startswith("CREATE TABLE DimAccount__previous"):
                raise RuntimeError("copy failed")
            if sql == "DROP TABLE IF EXISTS DimCustomer__previous" and self.statements.count(sql) > 1:
                raise drop_error("busy")
            return self

    connection = FailingCopy()
    swaps = {**SWAPS, "DimAccount": "DimAccount__shadow"}

    with pytest.raises(raised_error):
        StarRocksTPCDIHooks(Adapter()).publish(connection, swaps)

    assert connection.statements[-2:] == [
        "DROP TABLE IF EXISTS DimCustomer__previous",
        "DROP TABLE IF EXISTS DimAccount__previous",
    ]
    assert writes(connection) == []


def test_only_the_appended_table_is_cloned_empty():
    connection = Connection()
    hooks = StarRocksTPCDIHooks(Adapter())

    hooks.clone_table(connection, "DImessages", "DImessages__shadow")
    hooks.clone_table(connection, "DimTrade", "DimTrade__shadow")

    assert [sql for sql in connection.statements if sql.startswith("CREATE")] == [
        "CREATE TABLE DImessages__shadow AS SELECT * FROM DImessages WHERE 1 = 0",
        "CREATE TABLE DimTrade__shadow AS SELECT * FROM DimTrade",
    ]


def test_staging_tables_take_starrocks_types_a_key_and_a_distribution():
    connection = Connection()
    hooks = StarRocksTPCDIHooks(Adapter())

    hooks.create_staging_table(connection, "stage", hooks.staging_columns(SPEC))

    assert connection.statements == [
        "CREATE TABLE stage (`id` INTEGER, `name` VARCHAR(65533), `at` VARCHAR(16), `seen` DATETIME, "
        "`filename` VARCHAR(65533)) DUPLICATE KEY(`id`) DISTRIBUTED BY HASH(`id`) BUCKETS 1 "
        'PROPERTIES("replication_num" = "1")'
    ]


def test_stream_load_headers_follow_the_ingest_spec_and_reject_bad_rows():
    headers = StarRocksTPCDIHooks(Adapter()).stream_headers(SPEC, "/data/o'brien.csv")

    assert headers["column_separator"] == ","
    assert headers["enclose"] == '"'
    assert headers["skip_header"] == "1"
    assert headers["strict_mode"] == "true" and headers["max_filter_ratio"] == "0"
    assert (
        "id=if(assert_true(nullif(src_id,'') IS NULL OR CAST(nullif(src_id,'') AS INTEGER) IS NOT NULL, "
        "'malformed value for column id in o\\'brien.csv'), nullif(src_id,''), NULL)"
    ) in headers["columns"]
    assert "CAST(nullif(src_seen,'') AS DATETIME)" in headers["columns"]
    assert "name=nullif(src_name,'')" in headers["columns"]
    assert "at=nullif(src_at,'')" in headers["columns"]
    assert headers["columns"].endswith("filename='/data/o\\'brien.csv'")


def test_bound_parameters_are_quoted_outside_string_literals_only():
    connection = Connection()

    StarRocksTPCDIHooks(Adapter()).execute(
        connection, "SELECT ':batch_id', :batch_id, :name", {"batch_id": 2, "name": "a\\'b"}
    )

    assert connection.statements == ["SELECT ':batch_id', 2, 'a\\\\\\'b'"]


def test_schema_ddl_runs_through_the_wrapper_that_adds_the_table_layout():
    connection = Connection()

    StarRocksTPCDIHooks(Adapter()).execute(connection, "CREATE TABLE IF NOT EXISTS DimDate (id INT)")

    assert connection.wrapped == ["CREATE TABLE IF NOT EXISTS DimDate (id INT)"]
    assert connection.statements == []


def test_visibility_queries_use_their_own_server_session():
    adapter = Adapter()
    writer = Connection()

    session = StarRocksTPCDIHooks(adapter).visibility_session(writer)
    session.execute("SELECT 1")
    session.close()

    assert adapter.opened.statements == ["SELECT 1"] and adapter.opened.closed
    assert writer.statements == [] and not writer.closed


@pytest.mark.parametrize(("content", "loads"), [("Id,Name,At,Seen\n", 0), ("Id,Name,At,Seen\n1,a,,\n", 1)])
def test_a_file_with_only_a_header_is_not_sent_to_stream_load(tmp_path, monkeypatch, content, loads):
    path = tmp_path / "audit.csv"
    path.write_text(content, encoding="utf-8")
    hooks = StarRocksTPCDIHooks(Adapter())
    sent: list[str] = []
    monkeypatch.setattr(hooks, "stream_load", lambda relation, headers, source: sent.append(source))

    hooks.copy_file(Connection(), "stage", SPEC, str(path))

    assert len(sent) == loads
