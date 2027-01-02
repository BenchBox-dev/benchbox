from __future__ import annotations

import io
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

pa = pytest.importorskip("pyarrow")

from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS, ConversionClock
from benchbox.core.results.result_digest import compute_result_digest
from benchbox.platforms.base.arrow_result import ArrowRows
from benchbox.platforms.base.result_capture import materialized_result_validation
from tests.unit.platforms._execution_lifecycle import ManualClock

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TABLE = pa.table({"a": [1, 2, None], "b": ["x", None, "z"], "c": [1.5, 2.5, 3.5]})
ROWS = [(1, "x", 1.5), (2, None, 2.5), (None, "z", 3.5)]
DENSE = pa.table({"a": [1, 2, 3], "b": ["x", "y", "z"], "c": [1.5, 2.5, 3.5]})
DENSE_ROWS = [(1, "x", 1.5), (2, "y", 2.5), (3, "z", 3.5)]

TYPED_SQL = """
SELECT * FROM (VALUES
    (1, TRUE, CAST('1.50' AS DECIMAL(10, 2)), CAST('12345678901234567890123456.789012' AS DECIMAL(38, 6)),
     DATE '1998-09-02', arrow_cast('2024-02-29T01:02:03.000004', 'Timestamp(Microsecond, None)'), CAST(0.25 AS DOUBLE), 'x'),
    (2, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
    (3, FALSE, CAST('-0.10' AS DECIMAL(10, 2)), CAST('0' AS DECIMAL(38, 6)),
     DATE '1970-01-01', arrow_cast('1969-12-31T23:59:59', 'Timestamp(Microsecond, None)'), CAST(-1 AS DOUBLE), '')
) AS t(id, flag, price, total, shipped, seen, ratio, label)
ORDER BY id
"""
TYPED_ROWS = [
    (
        1,
        True,
        Decimal("1.50"),
        Decimal("12345678901234567890123456.789012"),
        date(1998, 9, 2),
        datetime(2024, 2, 29, 1, 2, 3, 4),
        0.25,
        "x",
    ),
    (2, None, None, None, None, None, None, None),
    (3, False, Decimal("-0.10"), Decimal("0.000000"), date(1970, 1, 1), datetime(1969, 12, 31, 23, 59, 59), -1.0, ""),
]
COLLECT_SECONDS = 5.0
CELL_SECONDS = 2.0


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

    @staticmethod
    def _run(adapter, connection, sql):
        delivered = []

        def capture(_query_id, rows):
            delivered.append((type(rows), list(rows)))

        with materialized_result_validation(capture):
            result = adapter.execute_query(connection, sql, "q", validate_row_count=False)
        assert result["status"] == "SUCCESS", result["error"]
        assert len(delivered) == 1
        return result, *delivered[0]

    @pytest.mark.parametrize("mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
    def test_values_and_types_match_literal_expectations(self, tmp_path, mode):
        adapter = self._adapter(tmp_path, mode)
        result, _, rows = self._run(adapter, adapter.create_connection(), TYPED_SQL)
        assert repr(rows) == repr(TYPED_ROWS)
        assert repr(result["first_row"]) == repr(TYPED_ROWS[0])
        assert result["rows_returned"] == len(TYPED_ROWS)

    @pytest.mark.parametrize("batches", [[], [pa.record_batch({"a": pa.array([], type=pa.int64())})]])
    def test_rows_mode_returns_no_rows_for_an_empty_result(self, tmp_path, batches):
        connection = SimpleNamespace(sql=lambda _sql: SimpleNamespace(collect=lambda: batches))
        result, _, rows = self._run(self._adapter(tmp_path, FETCH_MODE_ROWS), connection, "SELECT a FROM t")
        assert rows == []
        assert result["rows_returned"] == 0
        assert result["first_row"] is None
        assert result["result_bytes"] == 0

    @pytest.mark.parametrize(
        ("mode", "other_path", "container"),
        [
            (FETCH_MODE_ROWS, "_datafusion_batches_to_table", list),
            (FETCH_MODE_ARROW, "DataFusionCursorCompat.fetchall", ArrowRows),
        ],
    )
    def test_each_mode_runs_without_the_other_fetch_path(self, tmp_path, monkeypatch, mode, other_path, container):
        adapter = self._adapter(tmp_path, mode)
        connection = adapter.create_connection()

        def refuse(*_args):
            raise AssertionError(f"{mode} mode used {other_path}")

        monkeypatch.setattr(f"benchbox.platforms.datafusion.{other_path}", refuse)
        _, delivered_type, rows = self._run(adapter, connection, "SELECT 1 AS a")
        assert delivered_type is container
        assert rows == [(1,)]

    @pytest.mark.parametrize(
        ("mode", "measured", "excluded"),
        [
            (FETCH_MODE_ROWS, COLLECT_SECONDS + 3 * CELL_SECONDS, 0.0),
            (FETCH_MODE_ARROW, COLLECT_SECONDS, 3 * CELL_SECONDS),
        ],
    )
    def test_only_arrow_mode_keeps_row_conversion_out_of_the_measurement(
        self, tmp_path, monkeypatch, mode, measured, excluded
    ):
        clock = ManualClock()

        class SlowScalar(pa.ExtensionScalar):
            def as_py(self, **_options):
                clock.advance(CELL_SECONDS)
                return self.value.as_py()

        class SlowType(pa.ExtensionType):
            def __init__(self):
                super().__init__(pa.int64(), "benchbox.test.slow")

            def __arrow_ext_serialize__(self):
                return b""

            @classmethod
            def __arrow_ext_deserialize__(cls, _storage_type, _serialized):
                return cls()

            def __arrow_ext_scalar_class__(self):
                return SlowScalar

        batch = pa.record_batch({"a": pa.ExtensionArray.from_storage(SlowType(), pa.array([1, 2, 3]))})

        def collect():
            clock.advance(COLLECT_SECONDS)
            return [batch.slice(0, 2), batch.slice(2)]

        connection = SimpleNamespace(sql=lambda _sql: SimpleNamespace(collect=collect))
        adapter = self._adapter(tmp_path, mode)
        monkeypatch.setattr("benchbox.utils.clock.perf_counter", clock)
        conversion = ConversionClock().start()
        try:
            result, _, rows = self._run(adapter, connection, "SELECT a FROM t")
        finally:
            subtracted = conversion.finish()
        assert rows == [(1,), (2,), (3,)]
        assert result["execution_time_seconds"] == measured
        assert subtracted == excluded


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
