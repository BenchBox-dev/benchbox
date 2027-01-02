from __future__ import annotations

import io

import pytest

pa = pytest.importorskip("pyarrow")

from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS
from benchbox.core.results.result_digest import compute_result_digest
from benchbox.platforms.base.arrow_result import ArrowRows
from benchbox.platforms.base.result_capture import materialized_result_validation

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TABLE = pa.table({"a": [1, 2, None], "b": ["x", None, "z"], "c": [1.5, 2.5, 3.5]})
ROWS = [(1, "x", 1.5), (2, None, 2.5), (None, "z", 3.5)]
DENSE = pa.table({"a": [1, 2, 3], "b": ["x", "y", "z"], "c": [1.5, 2.5, 3.5]})
DENSE_ROWS = [(1, "x", 1.5), (2, "y", 2.5), (3, "z", 3.5)]


def _arrow_stream_bytes(table: pa.Table) -> bytes:
    sink = io.BytesIO()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue()


class TestDataFusionFetchMode:
    def _adapter(self, tmp_path, mode=None):
        pytest.importorskip("datafusion")
        from benchbox.platforms.datafusion import DataFusionAdapter

        config = {"data_format": "parquet", "output_dir": str(tmp_path)}
        if mode is not None:
            config["fetch_mode"] = mode
        return DataFusionAdapter(**config)

    def test_arrow_is_the_default(self, tmp_path):
        assert self._adapter(tmp_path).fetch_mode == FETCH_MODE_ARROW

    def test_config_switches_back_to_rows(self, tmp_path):
        assert self._adapter(tmp_path, FETCH_MODE_ROWS).fetch_mode == FETCH_MODE_ROWS

    def test_from_config_forwards_the_switch(self, tmp_path):
        pytest.importorskip("datafusion")
        from benchbox.platforms.datafusion import DataFusionAdapter

        adapter = DataFusionAdapter.from_config(
            {"benchmark": "tpch", "scale_factor": 0.01, "output_dir": str(tmp_path), "fetch_mode": "rows"}
        )
        assert adapter.fetch_mode == FETCH_MODE_ROWS

    @pytest.mark.parametrize("mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
    def test_result_records_the_mode_actually_used(self, tmp_path, mode):
        adapter = self._adapter(tmp_path, mode)
        result = adapter.execute_query(adapter.create_connection(), "SELECT 1 AS a", "q", validate_row_count=False)
        assert result["fetch_mode"] == mode
        assert result["rows_returned"] == 1
        assert result["first_row"] == (1,)

    def test_empty_result_keeps_the_schema_in_arrow_mode(self, tmp_path):
        adapter = self._adapter(tmp_path, FETCH_MODE_ARROW)
        result = adapter.execute_query(
            adapter.create_connection(), "SELECT 1 AS a WHERE 1 = 0", "q", validate_row_count=False
        )
        assert result["status"] == "SUCCESS"
        assert result["rows_returned"] == 0
        assert result["first_row"] is None


class StubGizmoCursor:
    def __init__(self, table: pa.Table, description=((("a"),),)):
        self.description = description
        self._table = table

    def execute(self, query: str) -> None:
        pass

    def fetchall(self) -> list[tuple]:
        return list(zip(*(column.to_pylist() for column in self._table.columns)))

    def fetch_arrow_table(self) -> pa.Table:
        return self._table


class TestGizmoSQLFetchMode:
    def _adapter(self, mode=None):
        from benchbox.platforms.gizmosql import GizmoSQLAdapter

        config = {"host": "localhost", "password": "secret", "tls": False, "allow_insecure_connection": True}
        if mode is not None:
            config["fetch_mode"] = mode
        return GizmoSQLAdapter(**config)

    def test_arrow_is_the_default(self):
        assert self._adapter().fetch_mode == FETCH_MODE_ARROW

    def test_config_switches_back_to_rows(self):
        assert self._adapter(FETCH_MODE_ROWS).fetch_mode == FETCH_MODE_ROWS

    @pytest.mark.parametrize("mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
    def test_rows_are_identical_in_both_modes(self, mode, monkeypatch):
        monkeypatch.setenv("BENCHBOX_EMIT_RESULT_DIGEST", "1")
        result = self._adapter(mode).execute_query(StubGizmoCursor(TABLE), "SELECT 1", "q", validate_row_count=False)
        assert result["fetch_mode"] == mode
        assert result["rows_returned"] == 3
        assert result["first_row"] == ROWS[0]
        assert result["result_digest"] == compute_result_digest(ROWS)

    def test_statement_without_a_result_set_returns_no_rows(self):
        cursor = StubGizmoCursor(TABLE, description=None)
        result = self._adapter(FETCH_MODE_ARROW).execute_query(cursor, "SET x = 1", "q", validate_row_count=False)
        assert result["status"] == "SUCCESS"
        assert result["rows_returned"] == 0

    def test_arrow_fetch_of_a_statement_without_a_result_set_is_an_empty_table(self):
        from benchbox.platforms.gizmosql import _fetch_arrow_table

        assert _fetch_arrow_table(StubGizmoCursor(TABLE, description=None)).num_rows == 0


class StubChdbConnection:
    def __init__(self, table: pa.Table):
        self.table = table
        self.formats: list[str] = []

    def query(self, query: str, format: str = "CSV"):
        self.formats.append(format)
        payload = _arrow_stream_bytes(self.table)
        return type("Result", (), {"bytes": lambda self: payload})()


class TestClickHouseLocalFetchMode:
    def _client(self, table):
        from benchbox.platforms.clickhouse.client import ClickHouseLocalClient

        client = object.__new__(ClickHouseLocalClient)
        client._conn = StubChdbConnection(table)
        client._is_persistent = False
        return client

    def test_execute_arrow_returns_the_arrow_table_unchanged(self):
        assert self._client(TABLE).execute_arrow("SELECT 1").equals(TABLE)

    def test_execute_arrow_of_an_empty_payload_is_an_empty_table(self):
        client = self._client(TABLE)
        client._conn.query = lambda query, format="CSV": type("Result", (), {"bytes": lambda self: b""})()
        assert client.execute_arrow("SELECT 1").num_rows == 0

    def test_execute_still_returns_a_dataframe_result(self):
        result = self._client(TABLE).execute("SELECT 1")
        assert len(result) == 3

    def test_local_mode_defaults_to_arrow(self):
        from benchbox.platforms.clickhouse import ClickHouseAdapter

        assert (
            ClickHouseAdapter.default_fetch_mode.fget(self._config_only({"_deployment_selector": "local"}))
            == FETCH_MODE_ARROW
        )
        assert ClickHouseAdapter.default_fetch_mode.fget(self._config_only({})) == FETCH_MODE_ARROW

    @pytest.mark.parametrize(
        "config",
        [{"_deployment_selector": "server"}, {"_deployment_selector": "cloud", "_is_cloud_subclass": True}],
    )
    def test_server_and_cloud_modes_default_to_rows(self, config):
        from benchbox.platforms.clickhouse import ClickHouseAdapter

        assert ClickHouseAdapter.default_fetch_mode.fget(self._config_only(config)) == FETCH_MODE_ROWS

    @staticmethod
    def _config_only(config):
        from types import SimpleNamespace

        return SimpleNamespace(platform_config=config)

    def test_local_mode_rows_keep_null_aggregates_as_none(self):
        table = pa.table({"avg_yearly": pa.array([None], type=pa.float64())})
        rows = self._client(table).execute("SELECT 1").fetchall()
        assert rows == [(None,)]
        assert compute_result_digest(rows) == compute_result_digest(list(ArrowRows(table)))

    def test_local_mode_rows_keep_nulls_in_integer_columns_exact(self):
        rows = self._client(TABLE).execute("SELECT 1").fetchall()
        assert rows == ROWS
        assert type(rows[0][0]) is int

    def test_local_mode_rows_of_an_empty_result_are_empty(self):
        result = self._client(pa.table({})).execute("SELECT 1")
        assert len(result) == 0
        assert result.fetchone() is None

    @pytest.mark.parametrize("mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
    def test_workload_records_the_mode_and_returns_identical_rows(self, mode, monkeypatch):
        from benchbox.platforms.clickhouse import ClickHouseAdapter

        monkeypatch.setenv("BENCHBOX_EMIT_RESULT_DIGEST", "1")
        adapter = object.__new__(ClickHouseAdapter)
        adapter.fetch_mode = mode
        adapter.deployment_mode = "local"
        seen: dict[str, list] = {}
        with materialized_result_validation(lambda query_id, rows: seen.setdefault(query_id, list(rows))):
            result = adapter.execute_query(self._client(DENSE), "SELECT 1", "q", validate_row_count=False)
        assert result["status"] == "SUCCESS"
        assert result["fetch_mode"] == mode
        assert result["rows_returned"] == 3
        assert result["first_row"] == DENSE_ROWS[0]
        assert seen["q"] == DENSE_ROWS


class _ScriptConnection:
    def __init__(self):
        self.executed = []

    def execute(self, sql, **_options):
        self.executed.append(sql)
        if "FROM v" in sql:
            return [] if "WHERE" in sql else [(42,)]
        return [(0, "summary")]

    def execute_arrow(self, sql):
        return pa.table({"a": [row[0] for row in self.execute(sql)]})


@pytest.mark.parametrize("fetch_mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
@pytest.mark.parametrize(
    ("script", "statements", "first_row"),
    [
        ("CREATE VIEW v AS SELECT 42 AS a; SELECT a FROM v; DROP VIEW v", 3, (42,)),
        ("CREATE VIEW v AS SELECT 42 AS a; /* q */ (/* r */ SELECT a FROM v); DROP VIEW v", 3, (42,)),
        ("CREATE VIEW v AS SELECT 42 AS a; SELECT a FROM v WHERE a = 1; DROP VIEW v", 3, None),
        ("CREATE VIEW v AS SELECT 42 AS a; DROP VIEW v", 2, None),
    ],
)
def test_clickhouse_script_returns_the_rows_of_its_query(fetch_mode, script, statements, first_row):
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    adapter = ClickHouseLocalAdapter()
    adapter.fetch_mode = fetch_mode
    connection = _ScriptConnection()

    result = adapter.execute_query(connection, script, "q15")

    assert (result["status"], result["fetch_mode"]) == ("SUCCESS", fetch_mode)
    assert len(connection.executed) == statements
    assert (result["rows_returned"], result["first_row"]) == (int(first_row is not None), first_row)
