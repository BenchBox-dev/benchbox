import gzip
import logging
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.platforms.base.data_loading import ClickHouseNativeHandler, DataLoadingError
from benchbox.platforms.clickhouse import ClickHouseAdapter, ClickHouseLocalClient
from tests.utilities.optional_engines import require_chdb

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestClickHouseLocalShards:
    @pytest.fixture
    def client(self):
        require_chdb()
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


class TestClickHouseEmbeddedIntegration:
    def test_basic_table_operations(self):
        adapter = ClickHouseAdapter(_deployment_selector="local")
        with patch.object(ClickHouseAdapter, "get_database_path", return_value=None):

            class _FakeClient:
                def __init__(self, db_path=None):
                    self.tables = set()

                def execute(self, q, params=None):
                    uq = q.strip().upper()
                    if uq.startswith("CREATE TABLE"):
                        self.tables.add("TEST_TABLE")
                        return []
                    if uq.startswith("INSERT"):
                        return []
                    if uq.startswith("SELECT"):
                        return [(1, "Alice"), (2, "Bob")]
                    if uq.startswith("DROP TABLE"):
                        self.tables.discard("TEST_TABLE")
                        return []
                    return []

                def close(self):
                    pass

            with patch("benchbox.platforms.clickhouse.setup.ClickHouseLocalClient", _FakeClient):
                connection = adapter.create_connection()

        create_result = adapter.execute_query(
            connection,
            "CREATE TABLE IF NOT EXISTS test_table (id Int32, name String) ENGINE = Memory",
            "create_test",
        )
        assert create_result["status"] == "SUCCESS"

        insert_result = adapter.execute_query(
            connection,
            "INSERT INTO test_table VALUES (1, 'Alice'), (2, 'Bob')",
            "insert_test",
        )
        assert insert_result["status"] == "SUCCESS"

        select_result = adapter.execute_query(connection, "SELECT * FROM test_table ORDER BY id", "select_test")
        assert select_result["status"] == "SUCCESS"
        assert select_result["rows_returned"] == 2

        drop_result = adapter.execute_query(connection, "DROP TABLE IF EXISTS test_table", "drop_test")
        assert drop_result["status"] == "SUCCESS"
