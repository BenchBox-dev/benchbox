# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import gzip
import logging
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


project_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(project_root))

from tests.utilities.optional_engines import require_chdb

require_chdb()

from benchbox.platforms.base.data_loading import ClickHouseNativeHandler, DataLoadingError
from benchbox.platforms.clickhouse import ClickHouseAdapter, ClickHouseLocalClient


class TestClickHouseEmbeddedMode:
    def test_local_mode_initialization(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        assert adapter.deployment_mode == "local"
        assert adapter.platform_name == "ClickHouse (Local)"
        assert adapter.host is None
        assert adapter.port is None
        assert adapter.database is None

    def test_server_mode_initialization(self):
        try:
            adapter = ClickHouseAdapter(_deployment_selector="server", host="test.com", port=9999)
            assert adapter.deployment_mode == "server"
            assert adapter.deployment_mode == "server"
            assert adapter.platform_name == "ClickHouse (Server)"
            assert adapter.host == "test.com"
            assert adapter.port == 9999
        except ImportError:
            pytest.skip("ClickHouse driver not installed - skipping server mode test")

    def test_invalid_mode_error(self):
        with pytest.raises(ValueError) as exc_info:
            ClickHouseAdapter(_deployment_selector="invalid")

        assert "Invalid ClickHouse deployment mode 'invalid'" in str(exc_info.value)
        assert "local" in str(exc_info.value)
        assert "server" in str(exc_info.value)

    def test_local_mode_configuration(self):
        adapter = ClickHouseAdapter(
            _deployment_selector="local",
            data_path="/tmp/test",
            max_memory_usage="2GB",
            max_threads=2,
        )

        assert adapter.deployment_mode == "local"
        assert adapter.data_path == "/tmp/test"
        assert adapter.max_memory_usage == "2GB"
        assert adapter.max_threads == 2
        assert adapter.username is None
        assert adapter.password is None
        assert adapter.secure is None


class TestClickHouseLocalClient:
    @pytest.fixture
    def client(self):
        local_client = ClickHouseLocalClient()
        yield local_client
        local_client.close()

    @pytest.mark.parametrize("extension", ["tbl", "parquet.gz"])
    @pytest.mark.parametrize("same_directory", [True, False])
    def test_native_bulk_load_reads_only_selected_shards(self, client, tmp_path, extension, same_directory):
        other_dir = tmp_path if same_directory else tmp_path / "other"
        other_dir.mkdir(exist_ok=True)
        name = "lineitem" if same_directory else "lineitem's\\shard"
        first = tmp_path / f"{name}.1.{extension}"
        second = other_dir / f"{name}.2.{extension}"
        stale = tmp_path / f"{name}.3.{extension}"
        for shard, ids in ((first, [1, 2]), (second, [3]), (stale, [99])):
            if extension == "tbl":
                shard.write_text("id|label\n" + "".join(f"{key}|row {key}\n" for key in ids), encoding="utf-8")
            else:
                table = pa.table({"id": ids, "label": [f"row {key}" for key in ids]})
                buffer = pa.BufferOutputStream()
                pq.write_table(table, buffer)
                shard.write_bytes(gzip.compress(buffer.getvalue()))

        benchmark = object()
        adapter = ClickHouseAdapter(_deployment_selector="local")
        handler = ClickHouseNativeHandler("|", adapter, benchmark, has_header=True)
        client.execute("CREATE TABLE lineitem (id Int64, label String) ENGINE=Memory")
        client.execute("INSERT INTO lineitem VALUES (0, 'existing')")

        loaded = handler.load_table_bulk("lineitem", [second, first], client, benchmark, logging.getLogger(__name__))

        assert loaded == 3
        assert list(client.execute("SELECT * FROM lineitem ORDER BY id")) == [
            (0, "existing"),
            (1, "row 1"),
            (2, "row 2"),
            (3, "row 3"),
        ]

    def test_local_shards_allow_empty_parts_and_literal_colons(self, client, tmp_path):
        directory = tmp_path / "bench::data"
        directory.mkdir()
        first, second = (directory / f"orders.tbl.{n}" for n in (1, 2))
        first.write_bytes(b"1|row\n")
        second.touch()
        client.execute("CREATE TABLE orders (id Int64, label String) ENGINE=Memory")
        benchmark = object()
        handler = ClickHouseNativeHandler("|", ClickHouseAdapter(_deployment_selector="local"), benchmark)
        assert handler.load_table_bulk("orders", [first, second], client, benchmark, logging.getLogger(__name__)) == 1
        assert list(client.execute("SELECT * FROM orders")) == [(1, "row")]

    def test_native_bulk_load_rejects_paths_that_clickhouse_would_expand(self, client, tmp_path):
        literal = tmp_path / "orders.tbl.1"
        ambiguous = tmp_path / "orders.tbl.*"
        literal.write_text("1\n", encoding="utf-8")
        ambiguous.write_text("2\n", encoding="utf-8")
        client.execute("CREATE TABLE orders (id Int64) ENGINE=Memory")
        benchmark = object()
        handler = ClickHouseNativeHandler("|", ClickHouseAdapter(_deployment_selector="local"), benchmark)

        with pytest.raises(DataLoadingError, match="literal filename"):
            handler.load_table_bulk("orders", [literal, ambiguous], client, benchmark, logging.getLogger(__name__))

        assert list(client.execute("SELECT id FROM orders")) == []

    def test_client_initialization(self, client):
        assert client._initialized is True

    def test_simple_query_execution(self, client):
        result = client.execute("SELECT 1")
        assert len(result) == 1
        assert result[0] == (1,)

    def test_empty_query_result(self, client):
        result = client.execute("SELECT * FROM (SELECT 1 WHERE 0)")
        assert result == []

    def test_query_result_is_a_materialized_sequence(self, client):
        result = client.execute("SELECT 1")

        assert isinstance(result, Sequence)
        assert result[0] == (1,)

    def test_multi_column_query_result(self, client):
        result = client.execute("SELECT 1, 'hello', 3.14")

        assert len(result) == 1
        assert result[0][0] == 1
        assert result[0][1] == "hello"
        assert abs(result[0][2] - 3.14) < 0.01

    def test_csv_parsing_with_quotes(self, client):

        line = '"John Doe",30,"Software Engineer"'
        result = client._parse_csv_line(line)

        assert result == ("John Doe", 30, "Software Engineer")

    def test_csv_parsing_with_nulls(self, client):

        line = "John,,Engineer"
        result = client._parse_csv_line(line)

        assert result == ("John", None, "Engineer")

    def test_type_conversion(self, client):

        assert client._is_float("123") is True
        assert client._is_float("123.45") is True
        assert client._is_float("abc") is False

        line = "123,123.45,true,hello"
        result = client._parse_csv_line(line)

        assert result[0] == 123
        assert result[1] == 123.45
        assert result[2] == "true"
        assert result[3] == "hello"

    def test_disconnect(self):
        client = ClickHouseLocalClient()
        client.disconnect()

    def test_disconnect_closes_underlying_connection(self):
        client = ClickHouseLocalClient.__new__(ClickHouseLocalClient)
        connection = Mock()
        client._conn = connection
        client.disconnect()
        connection.close.assert_called_once_with()
        assert client._conn is None


class TestClickHouseEmbeddedConnection:
    def test_create_local_connection(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=None):

            class _FakeClient:
                def __init__(self, db_path=None):
                    pass

                def execute(self, q, params=None):
                    return [(1,)]

                def close(self):
                    pass

            with patch("benchbox.platforms.clickhouse.setup.ClickHouseLocalClient", _FakeClient):
                connection = adapter.create_connection()

        assert hasattr(connection, "execute")

    def test_database_operations_local_mode(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")

        tmpdir = tempfile.mkdtemp()
        db_path = str(Path(tmpdir) / "clickhouse_local.chdb")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=db_path):
            assert adapter.check_server_database_exists() is False
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            Path(db_path).touch()
            assert adapter.check_server_database_exists() is True
            adapter.drop_database()

    def test_local_metadata_collection(self):
        adapter = ClickHouseAdapter(_deployment_selector="local", data_path="/tmp/test")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=None):

            class _FakeClient:
                def __init__(self, db_path=None):
                    pass

                def execute(self, q, params=None):
                    return [(1,)]

                def close(self):
                    pass

            with patch("benchbox.platforms.clickhouse.setup.ClickHouseLocalClient", _FakeClient):
                connection = adapter.create_connection()

        metadata = adapter._get_platform_metadata(connection)

        assert metadata["platform"] == "ClickHouse (Local)"
        assert metadata["mode"] == "local"
        assert metadata["data_path"] == "/tmp/test"
        assert "host" not in metadata
        assert "port" not in metadata
        assert "database" not in metadata


class TestClickHouseEmbeddedIntegration:
    def test_query_execution_integration(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=None):

            class _FakeClient:
                def __init__(self, db_path=None):
                    pass

                def execute(self, q, params=None):
                    if q.strip().upper().startswith("SELECT"):
                        return [(42, "result")]
                    return []

                def close(self):
                    pass

            with patch("benchbox.platforms.clickhouse.setup.ClickHouseLocalClient", _FakeClient):
                connection = adapter.create_connection()

        result = adapter.execute_query(connection, "SELECT 42, 'result'", "test_query")

        assert result["status"] == "SUCCESS"
        assert result["query_id"] == "test_query"
        assert result["rows_returned"] == 1
        assert result["execution_time_seconds"] > 0

    def test_query_execution_error_handling(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=None):

            class _FakeClient:
                def __init__(self, db_path=None):
                    pass

                def execute(self, q, params=None):
                    if q.strip().upper().startswith("SELECT 1"):
                        return [(1,)]
                    raise RuntimeError("parse error")

                def close(self):
                    pass

            with patch("benchbox.platforms.clickhouse.setup.ClickHouseLocalClient", _FakeClient):
                connection = adapter.create_connection()

        result = adapter.execute_query(connection, "SELECT * FROM missing_table", "test_query")

        assert result["status"] == "FAILED"
        assert result["query_id"] == "test_query"
        assert result["rows_returned"] == 0
        assert "error" in result
        assert result["error_type"] == "RuntimeError"

    def test_unparseable_query_fails_before_reaching_the_engine(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        connection = Mock()

        result = adapter.execute_query(connection, "INVALID SQL QUERY HERE", "test_query")

        assert result["status"] == "FAILED"
        assert result["error_type"] == "ParseError"
        connection.execute.assert_not_called()
