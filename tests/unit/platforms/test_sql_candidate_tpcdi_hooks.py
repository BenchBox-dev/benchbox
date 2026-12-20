from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.tpcdi.database_hooks import HookSession
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME
from benchbox.platforms.doris_tpcdi import DorisTPCDIHooks
from benchbox.platforms.lakesail_tpcdi import LakeSailTPCDIHooks
from benchbox.platforms.postgresql_tpcdi import CedarDBTPCDIHooks, PostgreSQLTPCDIHooks, copy_options
from benchbox.platforms.presto_tpcdi import PrestoTPCDIHooks
from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks
from benchbox.platforms.starrocks_tpcdi import StarRocksTPCDIHooks
from benchbox.platforms.trino_tpcdi import TrinoTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

TRADE_SPEC = parse_ingest_spec(STEPS_BY_NAME["trade"].path.read_text(encoding="utf-8"))
AUDIT_SPEC = parse_ingest_spec("SELECT * FROM read_csv($paths, header = true, columns = {'a': 'VARCHAR'})")


class Cursor:
    def __init__(self, log: list[tuple[str, Any]], rows: list[tuple[Any, ...]]):
        self._log = log
        self._rows = rows

    def execute(self, sql: str, parameters: Any = None) -> None:
        self._log.append((sql, parameters))

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class Connection:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None):
        self.log: list[tuple[str, Any]] = []
        self.rows = rows or []

    def cursor(self) -> Cursor:
        return Cursor(self.log, self.rows)

    def execute(self, sql: str, parameters: Any = None) -> str:
        self.log.append(("wire:" + sql, parameters))
        return "wire-cursor"


class SparkSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def sql(self, sql: str, args: dict[str, Any] | None = None) -> Any:
        self.calls.append((sql, args))
        return type("Frame", (), {"collect": staticmethod(lambda: [(3,)])})()


class Adapter:
    def __init__(self) -> None:
        self.streams: list[Connection] = []

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Connection:
        self.streams.append(Connection())
        return self.streams[-1]


def test_copy_options_read_delimiter_quote_null_and_header():
    options = copy_options(None, TRADE_SPEC)

    assert "FORMAT csv" in options and "DELIMITER '|'" in options and "NULL ''" in options
    assert "HEADER" not in options
    assert "QUOTE '\x01'" in options
    assert "HEADER true" in copy_options(None, AUDIT_SPEC) and "QUOTE '\"'" in copy_options(None, AUDIT_SPEC)


def test_postgresql_stages_into_temporary_tables_and_cedardb_differs_only_by_name():
    connection = Connection()
    hooks = PostgreSQLTPCDIHooks(Adapter())

    hooks.create_staging_table(connection, "stage", [("a", "text")])

    assert connection.log[0][0].startswith("CREATE TEMPORARY TABLE stage")
    assert CedarDBTPCDIHooks.platform == "cedardb"
    assert hooks.harness_settings() == {"autocommit": "on"}


def test_postgresql_hands_named_parameters_to_the_driver():
    connection = Connection()

    PostgreSQLTPCDIHooks(Adapter()).execute(connection, "SELECT %(batch_id)s", {"batch_id": 2})

    assert connection.log == [("SELECT %(batch_id)s", {"batch_id": 2})]


def test_postgresql_writer_session_turns_autocommit_on():
    class Psycopg(Connection):
        autocommit = False
        commits = 0

        def commit(self) -> None:
            self.commits += 1

    connection = Psycopg()

    session = PostgreSQLTPCDIHooks(Adapter()).writer_session(connection)

    assert connection.autocommit is True and connection.commits == 1
    assert isinstance(session, HookSession)


@pytest.mark.parametrize(
    ("hooks", "statement"),
    [
        (DorisTPCDIHooks, "ALTER TABLE DimTrade REPLACE WITH TABLE DimTrade__shadow"),
        (StarRocksTPCDIHooks, "ALTER TABLE DimTrade SWAP WITH DimTrade__shadow"),
    ],
)
def test_mysql_wire_engines_publish_with_one_atomic_table_exchange(hooks, statement):
    connection = Connection()

    hooks(Adapter()).publish(connection, {"DimTrade": "DimTrade__shadow"})

    assert [sql for sql, _ in connection.log] == [statement, "DROP TABLE IF EXISTS DimTrade__shadow"]


def test_mysql_wire_staging_tables_carry_a_key_and_distribution():
    connection = Connection()

    StarRocksTPCDIHooks(Adapter()).create_staging_table(connection, "stage", [("a", "BIGINT"), ("b", "VARCHAR")])

    sql = connection.log[0][0]
    assert sql.startswith("CREATE TABLE stage (`a` BIGINT, `b` VARCHAR)")
    assert "DUPLICATE KEY(`a`) DISTRIBUTED BY HASH(`a`) BUCKETS 1" in sql and "replication_num" in sql


def test_mysql_wire_schema_ddl_goes_through_the_wrapper_that_adds_the_key_model():
    connection = Connection()
    hooks = DorisTPCDIHooks(Adapter())

    hooks.execute(connection, "CREATE TABLE IF NOT EXISTS DimDate (a BIGINT)")
    hooks.execute(connection, "CREATE TABLE DimDate__shadow AS SELECT * FROM DimDate")

    assert [sql for sql, _ in connection.log] == [
        "wire:CREATE TABLE IF NOT EXISTS DimDate (a BIGINT)",
        "CREATE TABLE DimDate__shadow AS SELECT * FROM DimDate",
    ]


@pytest.mark.parametrize(
    ("hooks", "skip_header"), [(DorisTPCDIHooks, "skip_lines"), (StarRocksTPCDIHooks, "skip_header")]
)
def test_stream_load_headers_follow_the_parsed_ingest_spec(hooks, skip_header):
    headers = hooks(Adapter()).stream_headers(AUDIT_SPEC, "/data/Audit.csv")

    assert headers["format"] == "csv" and headers["column_separator"] == ","
    assert headers[skip_header] == "1"
    assert headers["enclose"] == '"'
    assert headers["columns"] == "src_a,a=nullif(src_a,'')"


def test_stream_load_tags_the_source_file_when_the_spec_asks_for_it():
    headers = StarRocksTPCDIHooks(Adapter()).stream_headers(TRADE_SPEC, "/data/Batch1/Trade.txt")

    assert headers["columns"].endswith("filename='/data/Batch1/Trade.txt'")


def test_stream_load_sends_the_file_through_the_engine_endpoint(tmp_path):
    class Response:
        status_code = 200

    class DorisAdapter(Adapter):
        use_tls = False
        host = "fe"
        http_port = 8030
        database = "tpcdi"
        sent: list[Any] = []

        def _stream_load_put(self, url: str, data: bytes, headers: dict[str, str]) -> Response:
            self.sent.append((url, data, headers))
            return Response()

        def _handle_stream_load_response(self, response: Response, *, context: str) -> dict[str, Any]:
            return {}

    adapter = DorisAdapter()
    path = tmp_path / "Audit.csv"
    path.write_bytes(b"a\nx\n")
    DorisTPCDIHooks(adapter).copy_file(Connection(), "stage", AUDIT_SPEC, str(path))

    url, data, headers = adapter.sent[0]
    assert url == "http://fe:8030/api/tpcdi/stage/_stream_load" and data == b"a\nx\n" and headers["format"] == "csv"


def test_trino_family_materializes_results_and_shares_one_connection_for_visibility():
    connection = Connection(rows=[(1,), (2,)])
    adapter = Adapter()
    hooks = TrinoTPCDIHooks(adapter)

    cursor = hooks.execute(connection, "SELECT :n", {"n": 1})
    session = hooks.visibility_session(connection)
    session.close()

    assert cursor.fetchone() == (1,) and cursor.fetchall() == [(2,)] and cursor.fetchone() is None
    assert session.connection is connection and adapter.streams == []
    assert PrestoTPCDIHooks.insert_batch_rows < TrinoTPCDIHooks.insert_batch_rows


def test_lakesail_replaces_a_table_from_its_clone_because_it_cannot_rename():
    connection = SparkSession()
    hooks = LakeSailTPCDIHooks(Adapter())

    hooks.publish(connection, {"DimTrade": "DimTrade__shadow"})

    assert [sql for sql, _ in connection.calls] == [
        "CREATE OR REPLACE TABLE DimTrade AS SELECT * FROM DimTrade__shadow",
        "DROP TABLE IF EXISTS DimTrade__shadow",
    ]


def test_spark_hooks_bind_parameters_natively_and_wait_for_the_result():
    session = SparkSession()

    rows = PySparkTPCDIHooks(Adapter()).execute(session, "SELECT :batch_id", {"batch_id": 4})

    assert session.calls == [("SELECT :batch_id", {"batch_id": 4})]
    assert rows.fetchall() == [(3,)]


def test_spark_staging_uses_backticks_and_string_types():
    session = SparkSession()

    PySparkTPCDIHooks(Adapter()).create_staging_table(
        session, "stage", PySparkTPCDIHooks(Adapter()).staging_columns(TRADE_SPEC)
    )

    sql = session.calls[0][0]
    assert sql.startswith("CREATE TABLE stage (`t_id` BIGINT, `t_dts` TIMESTAMP, `t_st_id` STRING")
    assert sql.endswith(", `filename` STRING)")
