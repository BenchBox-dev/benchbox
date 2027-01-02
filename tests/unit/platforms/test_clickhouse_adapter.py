# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import gzip
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from benchbox.platforms.clickhouse import ClickHouseAdapter
from benchbox.platforms.clickhouse.merge_settle import MergeSettleResult
from tests.utilities.optional_engines import chdb_skip_reason, chdb_usable

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


CHDB_AVAILABLE = chdb_usable()
CHDB_SKIP_REASON = chdb_skip_reason() or "chDB is usable"


@pytest.fixture(autouse=True)
def clickhouse_dependencies():

    with patch("benchbox.platforms.clickhouse.adapter.check_platform_dependencies", return_value=(True, [])):
        yield


class TestClickHouseAdapter:
    def test_tpcds_q35_is_removed_from_local_memory_incompatibilities(self):
        assert 35 not in ClickHouseAdapter.KNOWN_INCOMPATIBLE_QUERIES["tpcds"]

    def test_initialization_success(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            adapter = ClickHouseAdapter(
                _deployment_selector="server",
                host="localhost",
                port=9000,
                database="test",
                username="test",
                password="test",
            )
            assert adapter.platform_name == "ClickHouse (Server)"
            assert adapter.dialect == "clickhouse"
            assert adapter.host == "localhost"
            assert adapter.port == 9000
            assert adapter.deployment_mode == "server"
            assert adapter.insert_block_size == 65536

    def test_server_insert_block_size_rejects_legacy_batch_size(self):
        with (
            patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"),
            pytest.raises(ValueError, match="other than 1000"),
        ):
            ClickHouseAdapter(_deployment_selector="server", insert_block_size=1000)

    def test_initialization_missing_driver(self):
        with (
            patch(
                "benchbox.platforms.clickhouse.adapter.check_platform_dependencies",
                return_value=(False, ["clickhouse-driver"]),
            ),
            pytest.raises(ImportError) as excinfo,
        ):
            ClickHouseAdapter(_deployment_selector="server")

        assert "Missing dependencies for clickhouse platform" in str(excinfo.value)

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_create_connection_success(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client
        mock_client.execute.side_effect = [
            [],
            None,
            None,
        ]

        adapter = ClickHouseAdapter(_deployment_selector="server", host="localhost", port=9000)
        connection = adapter.create_connection()

        assert connection._client is mock_client
        assert mock_client_class.call_count == 3
        assert mock_client.execute.call_count == 3
        assert mock_client_class.call_args_list[2].kwargs["send_receive_timeout"] == 300
        assert mock_client_class.call_args_list[2].kwargs["sync_request_timeout"] == 300

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_create_connection_uses_configured_server_timeout(self, mock_client_class):
        mock_client_class.return_value = Mock()
        mock_client_class.return_value.execute.side_effect = [[], None, None]

        adapter = ClickHouseAdapter(_deployment_selector="server", send_receive_timeout=900)
        adapter.create_connection()

        assert mock_client_class.call_args_list[2].kwargs["send_receive_timeout"] == 900
        assert mock_client_class.call_args_list[2].kwargs["sync_request_timeout"] == 900

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_create_connection_bootstraps_database_before_scoped_client(self, mock_client_class):
        check_client = Mock()
        create_client = Mock()
        main_client = Mock()
        check_client.execute.return_value = []
        mock_client_class.side_effect = [check_client, create_client, main_client]

        adapter = ClickHouseAdapter(
            _deployment_selector="server",
            host="localhost",
            port=9000,
            database="benchbox_run",
            username="default",
            password="benchbox",
        )

        assert adapter.create_connection()._client is main_client

        create_client.execute.assert_called_once_with("CREATE DATABASE IF NOT EXISTS `benchbox_run`")
        assert "database" not in mock_client_class.call_args_list[1].kwargs
        assert mock_client_class.call_args_list[2].kwargs["database"] == "benchbox_run"

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_create_connection_rejects_unsafe_database_identifier(self, mock_client_class):
        check_client = Mock()
        check_client.execute.return_value = []
        mock_client_class.return_value = check_client

        adapter = ClickHouseAdapter(_deployment_selector="server", database="bad-name")

        with pytest.raises(ValueError, match="Invalid database identifier"):
            adapter.create_connection()

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_create_connection_failure(self, mock_client_class):
        mock_client_class.side_effect = Exception("Connection failed")

        adapter = ClickHouseAdapter(_deployment_selector="server")

        with pytest.raises(Exception, match="Connection failed"):
            adapter.create_connection()

    def test_sql_translation(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            adapter = ClickHouseAdapter(_deployment_selector="server")

            result = adapter.translate_sql("SELECT * FROM orders", "duckdb")
            assert result == "SELECT * FROM orders;"

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_create_schema(self, mock_client_class):
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client

        mock_benchmark = Mock()
        mock_benchmark.get_create_tables_sql.return_value = (
            "CREATE TABLE test (id INT NOT NULL, optional DECIMAL(10,2)); CREATE TABLE test2 (name STRING);"
        )
        mock_benchmark.get_schema.return_value = {
            "test": {
                "columns": [
                    {"name": "id", "type": "INT", "nullable": False},
                    {"name": "optional", "type": "DECIMAL(10,2)", "nullable": True},
                ]
            },
            "test2": {"columns": {"name": {"type": "STRING", "nullable": False}}},
        }

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        schema_time = adapter.create_schema(mock_benchmark, connection)

        assert isinstance(schema_time, float)
        assert schema_time >= 0
        assert mock_client.execute.call_count >= 2
        executed_ddl = "\n".join(str(call.args[0]) for call in mock_client.execute.call_args_list)
        assert "id Int32 NOT NULL" in executed_ddl
        assert "optional Nullable(Decimal(10, 2))" in executed_ddl
        assert "name String" in executed_ddl

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_load_data_with_tables(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client
        execute_results = iter([[], [], None, None])

        def execute(query, *args, **kwargs):
            if query == "SELECT currentDatabase()":
                return [("default",)]
            return next(execute_results)

        mock_client.execute.side_effect = execute

        import tempfile

        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, encoding="utf-8") as f:
            f.write("1,test\n2,test2\n")
            temp_path = Path(f.name)

        try:
            mock_benchmark = Mock(spec=["tables", "get_schema"])
            tables_dict = {"test_table": str(temp_path)}
            mock_benchmark.tables = tables_dict
            mock_benchmark.get_schema.return_value = {}

            adapter = ClickHouseAdapter(_deployment_selector="server")
            connection = adapter.create_connection()

            with (
                patch(
                    "benchbox.platforms.clickhouse.client.http_insert",
                    side_effect=lambda endpoint, table, fmt, chunks, settings, columns=None, source="": b"".join(
                        chunks
                    ).count(b"\n"),
                ) as http_insert,
                patch(
                    "benchbox.platforms.clickhouse.workload.wait_for_merges_to_settle",
                    return_value=MergeSettleResult(True, 0.0, 1),
                ),
            ):
                table_stats, load_time, _ = adapter.load_data(mock_benchmark, connection, Path("/tmp"))

            assert http_insert.call_args.args[0].port == 8123

            assert isinstance(table_stats, dict)
            assert isinstance(load_time, float)
            assert load_time >= 0
            assert "test_table" in table_stats
            assert table_stats["test_table"] == 2

        finally:
            temp_path.unlink()

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_execute_query_failure(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client
        mock_client.execute.side_effect = [
            [],
            None,
            None,
            Exception("Query failed"),
        ]

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        result = adapter.execute_query(connection, "INVALID SQL", "q1")

        assert result["query_id"] == "q1"
        assert result["status"] == "FAILED"
        assert result["rows_returned"] == 0
        assert result["error"] == "Query failed"
        assert isinstance(result["execution_time_seconds"], float)

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_configure_for_benchmark_tuning_disabled_is_baseline_only(self, mock_client_class):
        mock_client = Mock()
        mock_client.execute.return_value = []
        mock_client_class.return_value = mock_client

        adapter = ClickHouseAdapter(_deployment_selector="server", strict_validation=False)
        adapter.tuning_enabled = False
        connection = adapter.create_connection()
        mock_client.reset_mock()

        adapter.configure_for_benchmark(connection, "olap")

        executed_sql = " ".join(call[0][0] for call in mock_client.execute.call_args_list)
        assert "enable_optimize_predicate_expression" not in executed_sql
        assert "grace_hash" not in executed_sql
        assert "optimize_aggregation_in_order" not in executed_sql
        assert "join_use_nulls" in executed_sql

        mock_client.reset_mock()
        adapter.configure_for_benchmark(connection, "read_primitives")
        assert not any("optimize_aggregation_in_order" in call.args[0] for call in mock_client.execute.call_args_list)

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_configure_for_benchmark_tuning_enabled_applies_olap_pack(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client
        mock_client.execute.return_value = []

        adapter = ClickHouseAdapter(_deployment_selector="server", strict_validation=False)
        adapter.tuning_enabled = True
        connection = adapter.create_connection()

        mock_client.reset_mock()

        adapter.configure_for_benchmark(connection, "olap")

        executed_sql = " ".join(call[0][0] for call in mock_client.execute.call_args_list)
        assert "SET join_use_nulls = 1" in executed_sql
        assert "grace_hash" not in executed_sql
        assert "optimize_aggregation_in_order" in executed_sql

        mock_client.reset_mock()
        adapter.configure_for_benchmark(connection, "read_primitives")
        assert not any("optimize_aggregation_in_order" in call.args[0] for call in mock_client.execute.call_args_list)

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_configure_for_benchmark_join_memory_uses_50_pct_multiplier(self, mock_client_class):
        mock_client = Mock()
        mock_client.execute.return_value = []
        mock_client_class.return_value = mock_client

        adapter = ClickHouseAdapter(_deployment_selector="server", strict_validation=False)
        adapter.tuning_enabled = True

        connection = adapter.create_connection()
        mock_client.reset_mock()
        adapter.configure_for_benchmark(connection, "tpch")

        executed_statements = [call[0][0] for call in mock_client.execute.call_args_list]
        join_stmt = next((s for s in executed_statements if "max_bytes_in_join" in s), None)
        assert join_stmt is not None, "max_bytes_in_join setting was not applied"

        import re

        m = re.search(r"max_bytes_in_join\s*=\s*(\d+)", join_stmt)
        assert m is not None, f"Could not parse max_bytes_in_join value from: {join_stmt}"
        join_limit = int(m.group(1))

        memory_bytes = adapter._parse_memory_setting(adapter.max_memory_usage)
        expected_50pct = int(memory_bytes * 0.5)
        assert join_limit == expected_50pct, (
            f"max_bytes_in_join should be 50% of max_memory_usage ({expected_50pct}), got {join_limit}"
        )

        assert not any("join_algorithm" in s for s in executed_statements)

    @pytest.mark.skipif(not CHDB_AVAILABLE, reason=f"{CHDB_SKIP_REASON} (required for embedded mode test)")
    def test_configure_for_benchmark_embedded_mode(self):
        mock_connection = Mock()

        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            adapter = ClickHouseAdapter(
                _deployment_selector="local",
                strict_validation=False,
                data_path=tmpdir,
            )
            adapter.tuning_enabled = True

            adapter.configure_for_benchmark(mock_connection, "olap")

            executed_statements = [call[0][0] for call in mock_connection.execute.call_args_list]
            executed_sql = " ".join(executed_statements)

            assert "join_algorithm" not in executed_sql
            assert "enable_multiple_joins_emulation" not in executed_sql

            assert "max_memory_usage" in executed_sql
            assert "max_threads" not in executed_sql

    @pytest.mark.skipif(not CHDB_AVAILABLE, reason=f"{CHDB_SKIP_REASON} (required to execute real ClickHouse DDL)")
    def test_tuned_ddl_executes_against_real_chdb(self, tmp_path, request):
        from benchbox.core.tpcds.benchmark.runner import TPCDSBenchmark
        from benchbox.core.tuning.interface import TableTuning, TuningColumn

        adapter = ClickHouseAdapter(_deployment_selector="local", strict_validation=False, data_path=str(tmp_path))
        connection = adapter.create_connection()
        request.addfinalizer(connection.close)

        table_tuning = TableTuning(
            table_name="lineitem",
            partitioning=[TuningColumn(name="l_shipdate", type="DATE", order=1)],
            sorting=[TuningColumn(name="l_orderkey", type="INTEGER", order=1)],
        )
        table_tunings = {"lineitem": table_tuning}

        statement = "CREATE TABLE lineitem (l_orderkey Int32, l_shipdate Date)"
        rendered = adapter._translate_schema_statement(statement, table_tunings)

        assert "PARTITION BY (toYYYYMM(l_shipdate))" in rendered
        assert "ORDER BY (l_orderkey)" in rendered

        connection.execute(rendered)

        keys = connection.execute(
            "SELECT partition_key, sorting_key FROM system.tables WHERE database = currentDatabase() AND name = 'lineitem'"
        ).fetchall()
        partition_key, sorting_key = (
            key[1:-1] if key.startswith("(") and key.endswith(")") else key for key in keys[0]
        )

        assert partition_key == "toYYYYMM(l_shipdate)"
        assert sorting_key == "l_orderkey"

        connection.execute("INSERT INTO lineitem VALUES (1, '2026-01-15'), (2, '2026-02-01')")
        count_rows = connection.execute("SELECT count(*) FROM lineitem").fetchall()
        assert count_rows[0][0] == 2

        import yaml

        from benchbox.core.tuning.packaged_templates import packaged_template_path

        benchmark = TPCDSBenchmark(scale_factor=0.01, output_dir=tmp_path / "tpcds")
        nullable_by_table = adapter._get_nullable_columns_by_table(benchmark)
        template_path = packaged_template_path("clickhouse", "tpcds")
        assert template_path.exists(), f"missing curated template: {template_path}"
        payload = yaml.safe_load(template_path.read_text(encoding="utf-8")) or {}
        tpcds_tunings = {
            name: TableTuning.from_dict(entry) for name, entry in (payload.get("table_tunings") or {}).items()
        }
        assert tpcds_tunings, f"curated template carries no table tunings: {template_path}"
        created_tables: list[str] = []
        tuned_tables: list[str] = []
        statements = [
            statement.strip()
            for statement in benchmark.get_create_tables_sql(dialect="duckdb").split(";")
            if statement.strip()
        ]
        for statement in statements:
            table_name = adapter._extract_table_name(statement)
            assert table_name is not None
            nullable_columns = nullable_by_table.get(table_name.lower(), set())
            tuning_clauses = adapter._resolve_tuned_ddl_clauses(statement, tpcds_tunings)
            key_columns = {column.lower() for column in adapter._extract_primary_key_columns(statement)}
            rendered = adapter._translate_schema_statement(
                statement,
                tpcds_tunings,
                nullable_columns=nullable_columns,
            )
            for key_column in key_columns:
                assert f"{key_column} Nullable(" not in rendered
            if tuning_clauses is not None:
                tuned_tables.append(table_name)
            connection.execute(rendered)
            created_tables.append(table_name)

        assert len([table for table in created_tables if table != "dbgen_version"]) == 24
        assert len(tuned_tables) == len(tpcds_tunings), (
            f"every curated template table must render tuned DDL, got tuned={sorted(tuned_tables)}"
        )

    def test_get_database_path_server_mode(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            adapter = ClickHouseAdapter(_deployment_selector="server")

            result = adapter.get_database_path(database_path="some/path.duckdb")
            assert result is None

    @pytest.mark.skipif(not CHDB_AVAILABLE, reason=f"{CHDB_SKIP_REASON} (required for embedded mode)")
    def test_apply_setting_with_validation_embedded_mode(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            mock_connection = Mock()

            adapter = ClickHouseAdapter(_deployment_selector="local")

            result = adapter._apply_setting_with_validation(mock_connection, "join_algorithm", "hash")
            assert result is True
            mock_connection.execute.assert_called_once_with("SET join_algorithm = 'hash'")

            mock_connection.reset_mock()

            result = adapter._apply_setting_with_validation(mock_connection, "enable_multiple_joins_emulation", 1)
            assert result is False
            mock_connection.execute.assert_not_called()

            mock_connection.reset_mock()
            result = adapter._apply_setting_with_validation(mock_connection, "max_threads", 4)
            assert result is True
            mock_connection.execute.assert_called_once_with("SET max_threads = 4")

    def test_apply_setting_with_validation_server_mode(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            mock_connection = Mock()

            adapter = ClickHouseAdapter(_deployment_selector="server")

            result = adapter._apply_setting_with_validation(mock_connection, "join_algorithm", "hash")
            assert result is True
            mock_connection.execute.assert_called_once_with("SET join_algorithm = 'hash'")

            mock_connection.reset_mock()
            mock_connection.execute.side_effect = Exception("Setting not supported")

            result = adapter._apply_setting_with_validation(mock_connection, "some_setting", "value")
            assert result is False
            mock_connection.execute.assert_called_once_with("SET some_setting = 'value'")

    def test_memory_setting_parsing(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            adapter = ClickHouseAdapter(_deployment_selector="server")

            assert adapter._parse_memory_setting("8GB") == 8 * 1024 * 1024 * 1024
            assert adapter._parse_memory_setting("512MB") == 512 * 1024 * 1024
            assert adapter._parse_memory_setting("1024KB") == 1024 * 1024
            assert adapter._parse_memory_setting(1024) == 1024

    def test_table_optimization(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
            adapter = ClickHouseAdapter(_deployment_selector="server")

            original = "CREATE TABLE test (id INT, name STRING)"
            optimized = adapter._translate_schema_statement(original)
            expected = "CREATE TABLE test (id Int32, name String) ENGINE=MergeTree() ORDER BY tuple()"
            assert optimized == expected

            with_engine = "CREATE TABLE test (id INT) ENGINE = ReplacingMergeTree()"
            optimized_with_engine = adapter._translate_schema_statement(with_engine)
            expected_with_engine = "CREATE TABLE test (id Int32) ENGINE=ReplacingMergeTree() ORDER BY tuple()"
            assert optimized_with_engine == expected_with_engine

            duckdb_array = "CREATE TABLE vectors (id BIGINT, embedding FLOAT[128])"
            assert "Array(Float32)" in adapter._translate_schema_statement(duckdb_array)
            assert "FLOAT[" not in adapter._translate_schema_statement(duckdb_array)

            duckdb_double_array = "CREATE TABLE vectors (id BIGINT, embedding DOUBLE[256])"
            assert "Array(Float64)" in adapter._translate_schema_statement(duckdb_double_array)

            from benchbox.core.vector_search.benchmark import VectorSearchBenchmark

            vector_benchmark = VectorSearchBenchmark(scale_factor=0.01)
            assert adapter._get_nullable_columns_by_table(vector_benchmark) == {}
            vector_ddl = vector_benchmark.get_create_tables_sql(dialect="duckdb")
            rendered = [
                adapter._translate_schema_statement(statement.strip())
                for statement in vector_ddl.split(";")
                if statement.strip()
            ]
            assert all("Nullable(Array(" not in statement for statement in rendered)
            assert any("embedding Array(Float32)" in statement for statement in rendered)
            assert any("query_vector Array(Float32)" in statement for statement in rendered)

            mixed = "CREATE TABLE t (vec FLOAT[10], my_float_col INT)"
            mixed_out = adapter._translate_schema_statement(mixed)
            assert "vec Array(Float32)" in mixed_out
            assert "my_float_col Int32" in mixed_out
            assert "FLOAT[" not in mixed_out

            time_ddl = (
                "CREATE TABLE metrics (time TIMESTAMP, metric_time TIME, hostname VARCHAR(64), "
                "PRIMARY KEY (time, hostname))"
            )
            time_out = adapter._translate_schema_statement(time_ddl)
            assert "time DateTime" in time_out
            assert "metric_time String" in time_out
            assert "PRIMARY KEY (time, hostname)" in time_out
            assert "String TIMESTAMP" not in time_out

            compact = "CREATE TABLE t (amount DECIMAL(10,2), next_col INTEGER, tail VARCHAR(5))"
            compact_out = adapter._translate_schema_statement(
                compact,
                nullable_columns={"amount", "next_col"},
            )
            assert "amount Nullable(Decimal(10, 2)), next_col Nullable(Int32), tail String" in compact_out

            with pytest.raises(ValueError, match="source-nullable column 'amount'"):
                adapter._translate_schema_statement(
                    "CREATE TABLE t (amount DECIMAL(10,2) NOT NULL)",
                    nullable_columns={"amount"},
                )

            from benchbox.core.tuning.interface import TableTuning, TuningColumn

            tuned = {
                "events": TableTuning(
                    table_name="events",
                    partitioning=[TuningColumn(name="event_date", type="DATE", order=1)],
                    sorting=[TuningColumn(name="event_id", type="INTEGER", order=1)],
                )
            }
            with pytest.raises(ValueError, match="table 'events'.*cannot be Nullable"):
                adapter._translate_schema_statement(
                    "CREATE TABLE events (event_id INTEGER, event_date DATE, payload VARCHAR(50))",
                    tuned,
                    nullable_columns={"event_id", "event_date", "payload"},
                )
            keyed = adapter._translate_schema_statement(
                "CREATE TABLE events (event_id INTEGER, event_date DATE, payload VARCHAR(50))",
                tuned,
                nullable_columns={"payload"},
            )
            assert "ORDER BY (event_id)" in keyed
            assert "payload Nullable(String)" in keyed
            assert "event_id Nullable" not in keyed
            assert "event_date Nullable" not in keyed

    def test_schema_inspector_counts_object_and_dict_schema_columns(self):
        from benchbox.core.datavault import schema as dv
        from benchbox.platforms.base.data_loading import SchemaInspector

        class _ObjectSchemaBenchmark:
            def get_schema(self):
                return dv.TABLES_BY_NAME.copy()

        benchmark = _ObjectSchemaBenchmark()
        table_name, table = next(iter(dv.TABLES_BY_NAME.items()))
        assert SchemaInspector.get_column_count(benchmark, table_name, file_handle=None, delimiter=",") == len(
            table.columns
        )

        class _DictSchemaBenchmark:
            def get_schema(self):
                return {"t": {"columns": [{"type": "INTEGER"}, {"type": "VARCHAR"}]}}

        assert SchemaInspector.get_column_count(_DictSchemaBenchmark(), "t", file_handle=None, delimiter=",") == 2

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_get_platform_metadata(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client

        mock_client.execute.return_value = [["21.8.0"]]

        adapter = ClickHouseAdapter(_deployment_selector="server", host="test", port=9000, database="test")
        connection = adapter.create_connection()

        metadata = adapter._get_platform_metadata(connection)

        assert metadata["platform"] == "ClickHouse (Server)"
        assert metadata["host"] == "test"
        assert metadata["port"] == 9000
        assert metadata["database"] == "test"
        assert "clickhouse_version" in metadata

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_get_table_info(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client

        mock_client.execute.side_effect = [
            [],
            None,
            None,
            [("id", "Int32"), ("name", "String")],
            [(1000, 1024000, 512000)],
        ]

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        info = adapter.get_table_info(connection, "test_table")

        assert info["columns"] == [("id", "Int32"), ("name", "String")]
        assert info["row_count"] == 1000
        assert info["bytes_on_disk"] == 1024000
        assert info["compressed_size"] == 512000

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_optimize_table(self, mock_client_class):
        mock_client = Mock()
        mock_client.execute.return_value = []
        mock_client_class.return_value = mock_client

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        adapter.optimize_table(connection, "test_table")

        mock_client.execute.assert_called_with("OPTIMIZE TABLE test_table FINAL")

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_close_connection(self, mock_client_class):
        created = []

        def _factory(*args, **kwargs):
            client = Mock()
            client.execute.return_value = []
            created.append(client)
            return client

        mock_client_class.side_effect = _factory

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        adapter.close_connection(connection)

        assert len(created) >= 2
        for client in created:
            client.disconnect.assert_called_once()

    def test_test_connection(self):
        with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient") as mock_client_class:
            mock_client = Mock()
            mock_client.execute.return_value = []
            mock_client_class.return_value = mock_client

            adapter = ClickHouseAdapter(_deployment_selector="server")

            assert adapter.test_connection() is True

            mock_client_class.side_effect = Exception("Connection failed")
            assert adapter.test_connection() is False

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_apply_table_tunings_with_sorting(self, mock_client_class):
        mock_client = Mock()
        mock_client.execute.return_value = []
        mock_client_class.return_value = mock_client

        mock_tuning = Mock()
        mock_tuning.table_name = "test_table"

        mock_sort_col = Mock()
        mock_sort_col.name = "id"
        mock_sort_col.order = 1

        def mock_get_columns_by_type(tuning_type):
            from benchbox.core.tuning.interface import TuningType

            if str(tuning_type) == str(TuningType.SORTING):
                return [mock_sort_col]
            return []

        mock_tuning.get_columns_by_type.side_effect = mock_get_columns_by_type

        mock_tuning.sorting = [mock_sort_col]
        mock_tuning.clustering = None
        mock_tuning.partitioning = None
        mock_tuning.distribution = None

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        adapter.apply_table_tunings(mock_tuning, connection)

        optimize_calls = [call for call in mock_client.execute.call_args_list if "OPTIMIZE" in str(call)]
        assert optimize_calls == []

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_apply_table_tunings_with_clustering(self, mock_client_class):
        mock_client = Mock()
        mock_client.execute.return_value = []
        mock_client_class.return_value = mock_client

        mock_tuning = Mock()
        mock_tuning.table_name = "test_table"

        mock_cluster_col = Mock()
        mock_cluster_col.name = "cluster_key"
        mock_cluster_col.order = 1

        def mock_get_columns_by_type(tuning_type):
            from benchbox.core.tuning.interface import TuningType

            if str(tuning_type) == str(TuningType.CLUSTERING):
                return [mock_cluster_col]
            return []

        mock_tuning.get_columns_by_type.side_effect = mock_get_columns_by_type

        mock_tuning.sorting = None
        mock_tuning.clustering = [mock_cluster_col]
        mock_tuning.partitioning = None
        mock_tuning.distribution = None

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        adapter.apply_table_tunings(mock_tuning, connection)

        optimize_final_calls = [
            call for call in mock_client.execute.call_args_list if "OPTIMIZE TABLE test_table FINAL" in str(call)
        ]
        assert optimize_final_calls == []

        adapter.platform_config["optimize_after_load"] = True
        adapter.tuning_enabled = True
        adapter.apply_post_load_tunings("test_table", Mock(table_tunings={}), connection)

        post_load_calls = [
            call for call in mock_client.execute.call_args_list if "OPTIMIZE TABLE test_table FINAL" in str(call)
        ]
        assert len(post_load_calls) > 0

    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_apply_table_tunings_none(self, mock_client_class):
        mock_client = Mock()
        mock_client.execute.return_value = []
        mock_client_class.return_value = mock_client

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        adapter.apply_table_tunings(None, connection)


class TestClickHouseNativeHandlerBulk:
    def _make_handler(self, dry_run: bool = False, server_mode: bool = False):
        from benchbox.platforms.base.data_loading import ClickHouseNativeHandler

        adapter = Mock(spec=[])
        if server_mode:
            adapter.deployment_mode = "server"
        if dry_run:
            adapter.dry_run_mode = True
            adapter.capture_sql = Mock()
        benchmark = Mock(spec=[])
        return ClickHouseNativeHandler("|", adapter, benchmark)

    def _make_bulk_connection(self, before: int, after: int) -> Mock:
        connection = Mock()
        connection.execute.side_effect = [[[before]], None, [[after]]]
        return connection

    def test_bulk_load_same_dir_reads_the_listed_files_in_one_statement(self, tmp_path):
        shards = [tmp_path / f"lineitem.tbl.{i}" for i in range(1, 5)]
        for s in shards:
            s.touch()

        handler = self._make_handler()
        connection = self._make_bulk_connection(before=0, after=4000)

        result = handler.load_table_bulk("lineitem", shards, connection, Mock(), Mock())

        assert result == 4000
        assert connection.execute.call_count == 3
        insert_sql = connection.execute.call_args_list[1][0][0]
        assert "INSERT INTO lineitem" in insert_sql
        assert "{lineitem.tbl.1,lineitem.tbl.2,lineitem.tbl.3,lineitem.tbl.4}" in insert_sql
        assert "file(" in insert_sql
        assert "format_csv_delimiter" in insert_sql

    @pytest.mark.parametrize("folder", ["data", "{a,b}", "run?*", "co,mma"])
    def test_bulk_load_reads_exactly_the_listed_files(self, tmp_path, folder):
        chdb = pytest.importorskip("chdb")
        directory = tmp_path / folder
        directory.mkdir()
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "lineitem.tbl.1").write_text("900\n")
        (directory / "lineitem.tbl.10").write_text("800\n")
        shards = [directory / "lineitem.tbl.1", directory / "lineitem.tbl.2"]
        for number, shard in enumerate(shards, 1):
            shard.write_text(f"{number}\n")
        loaded: list[str] = []

        def execute(sql):
            if sql.startswith("SELECT COUNT(*)"):
                return [[len(loaded)]]
            select = sql[sql.index("SELECT") : sql.find("SETTINGS") if "SETTINGS" in sql else len(sql)]
            source = select.replace("SELECT * FROM file(", "file(").strip()
            query = f"SELECT * FROM {source[:-1]}, 'x Int32')"
            loaded.extend(str(chdb.query(query, "CSV")).split())
            return None

        connection = Mock()
        connection.execute.side_effect = execute

        result = self._make_handler().load_table_bulk("lineitem", shards, connection, Mock(), Mock())

        assert (result, sorted(loaded)) == (2, ["1", "2"])

    def test_bulk_load_of_a_very_long_file_list_stays_within_the_query_size_limit(self, tmp_path):
        shards = [tmp_path / f"lineitem_with_a_long_name.tbl.{i:05d}" for i in range(12_000)]
        statements: list[str] = []

        def execute(sql):
            if sql.startswith("SELECT COUNT(*)"):
                return [[0]]
            statements.append(sql)
            return None

        connection = Mock()
        connection.execute.side_effect = execute

        self._make_handler().load_table_bulk("lineitem", shards, connection, Mock(), Mock())

        assert max(len(sql.encode()) for sql in statements) < 262_144
        assert len(statements) < 10
        assert sum(sql.count(".tbl.") for sql in statements) == len(shards)

    def test_bulk_load_different_dirs_falls_back(self, tmp_path):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        shards = [dir_a / "orders.tbl.1", dir_b / "orders.tbl.2"]
        for s in shards:
            s.touch()

        handler = self._make_handler()

        connection = Mock()
        connection.execute.side_effect = [
            [[0]],
            None,
            [[500]],
            [[500]],
            None,
            [[1000]],
        ]

        result = handler.load_table_bulk("orders", shards, connection, Mock(), Mock())

        assert connection.execute.call_count == 6
        assert result == 1000

    def test_bulk_load_single_shard_delegates_to_load_table(self, tmp_path):
        shard = tmp_path / "region.tbl"
        shard.touch()

        handler = self._make_handler()
        connection = self._make_bulk_connection(before=0, after=5)

        result = handler.load_table_bulk("region", [shard], connection, Mock(), Mock())

        assert result == 5

    def test_load_table_parquet_zst_uses_parquet_sql(self, tmp_path):
        parquet_file = tmp_path / "lineitem.parquet.zst"
        parquet_file.touch()

        handler = self._make_handler()
        connection = self._make_bulk_connection(before=0, after=6000)

        result = handler.load_table("lineitem", parquet_file, connection, Mock(), Mock())

        assert result == 6000
        insert_sql = connection.execute.call_args_list[1][0][0]
        assert "file(" in insert_sql
        assert "'Parquet'" in insert_sql
        assert "format_csv_delimiter" not in insert_sql

    def test_bulk_load_parquet_shards_use_parquet_sql(self, tmp_path):
        shards = [tmp_path / f"lineitem.parquet.{i}.zst" for i in range(1, 3)]
        for shard in shards:
            shard.touch()

        handler = self._make_handler()
        connection = self._make_bulk_connection(before=0, after=6000)

        result = handler.load_table_bulk("lineitem", shards, connection, Mock(), Mock())

        assert result == 6000
        insert_sql = connection.execute.call_args_list[1][0][0]
        assert "{lineitem.parquet.1.zst,lineitem.parquet.2.zst}" in insert_sql
        assert "'Parquet'" in insert_sql
        assert "format_csv_delimiter" not in insert_sql

    def test_bulk_load_dry_run_returns_placeholder(self, tmp_path):
        shards = [tmp_path / f"customer.tbl.{i}" for i in range(1, 5)]
        for s in shards:
            s.touch()

        handler = self._make_handler(dry_run=True)
        connection = Mock()

        result = handler.load_table_bulk("customer", shards, connection, Mock(), Mock())

        assert result == 4000
        assert not connection.execute.called
        handler.adapter.capture_sql.assert_called_once()

    def test_server_mode_streams_host_files_over_the_client_insert(self, tmp_path):
        shard = tmp_path / "region.tbl"
        shard.write_bytes(b"1|AFRICA\n2|AMERICA\n")

        handler = self._make_handler(server_mode=True)
        connection = Mock()
        seen: dict[str, object] = {}

        def insert_stream(table, insert_format, chunks, settings, columns=None):
            seen.update(table=table, insert_format=insert_format, body=b"".join(chunks), settings=dict(settings))
            return 2

        connection.insert_stream.side_effect = insert_stream

        with patch("benchbox.platforms.base.data_loading.RowBatchProcessor") as batch_processor:
            result = handler.load_table_bulk("region", [shard], connection, Mock(), Mock())

        assert result == 2
        batch_processor.assert_not_called()
        assert not connection.execute.called
        assert seen["table"] == "region"
        assert seen["insert_format"] == "CSV"
        assert seen["body"] == b"1|AFRICA\n2|AMERICA\n"
        assert seen["settings"]["max_insert_block_size"] == 65536
        assert seen["settings"]["format_csv_delimiter"] == "|"

    def test_server_mode_inserts_each_shard_as_its_own_stream(self, tmp_path):
        shards = [tmp_path / "region.tbl.1", tmp_path / "region.tbl.2"]
        shards[0].write_bytes(b"1|AFRICA\n")
        shards[1].write_bytes(b"2|AMERICA\n")

        handler = self._make_handler(server_mode=True)
        connection = Mock()
        bodies: list[bytes] = []

        def insert_stream(table, insert_format, chunks, settings, columns=None):
            bodies.append(b"".join(chunks))
            return 1

        connection.insert_stream.side_effect = insert_stream

        result = handler.load_table_bulk("region", shards, connection, Mock(), Mock())

        assert result == 2
        assert bodies == [b"1|AFRICA\n", b"2|AMERICA\n"]

    def test_server_mode_load_settings_are_recorded_as_harness_entries(self, tmp_path):
        from benchbox.core.tuning.applied_ledger import HARNESS_DEFAULT, AppliedTuningLedger
        from benchbox.platforms.clickhouse.adapter import ClickHouseAdapter

        shard = tmp_path / "region.tbl"
        shard.write_text("1|AFRICA\n", encoding="utf-8")
        adapter = ClickHouseAdapter(_deployment_selector="server", strict_validation=False)
        adapter._applied_tuning_ledger = AppliedTuningLedger()
        from benchbox.platforms.base.data_loading import ClickHouseNativeHandler

        handler = ClickHouseNativeHandler("|", adapter, Mock(spec=[]))
        connection = Mock()
        connection.insert_stream.side_effect = lambda *args, **kwargs: sum(len(chunk) > 0 for chunk in args[2])

        handler.load_table_bulk("region", [shard], connection, Mock(), Mock())
        handler.load_table_bulk("region", [shard], connection, Mock(), Mock())

        recorded = adapter._applied_tuning_ledger.statements
        assert len(recorded) == 1
        assert recorded[0].status == HARNESS_DEFAULT
        assert recorded[0].statement.startswith("load CSV SETTINGS ")
        assert "max_insert_block_size = 65536" in recorded[0].statement
        assert "format_csv_delimiter = '|'" in recorded[0].statement

    def test_server_mode_dry_run_is_explicit_and_not_a_batch_placeholder(self, tmp_path):
        shard = tmp_path / "region.tbl"
        shard.write_text("1|AFRICA\n", encoding="utf-8")
        handler = self._make_handler(dry_run=True, server_mode=True)
        connection = Mock()

        result = handler.load_table_bulk("region", [shard], connection, Mock(), Mock())

        assert result == 0
        assert not connection.insert_stream.called
        handler.adapter.capture_sql.assert_called_once()
        assert "INSERT INTO region FORMAT CSV" in handler.adapter.capture_sql.call_args.args[0]

    def test_server_mode_header_files_use_csv_with_names(self, tmp_path):
        shard = tmp_path / "events.csv.gz"
        with gzip.open(shard, "wb") as file_handle:
            file_handle.write(b"id,name\n1,alpha\n")

        handler = self._make_handler(server_mode=True)
        handler.delimiter_char = ","
        handler.has_header = True
        connection = Mock()
        seen: dict[str, object] = {}

        def insert_stream(table, insert_format, chunks, settings, columns=None):
            seen.update(insert_format=insert_format, body=b"".join(chunks), settings=dict(settings), columns=columns)
            return 1

        connection.insert_stream.side_effect = insert_stream

        result = handler.load_table_bulk("events", [shard], connection, Mock(), Mock())

        assert result == 1
        assert seen["insert_format"] == "CSVWithNames"
        assert seen["body"] == b"id,name\n1,alpha\n"
        assert seen["settings"]["format_csv_delimiter"] == ","
        assert seen["columns"] == ["id", "name"]

    def test_server_mode_parquet_streams_file_bytes(self, tmp_path):
        pa = pytest.importorskip("pyarrow")
        import pyarrow.parquet as pq

        shard = tmp_path / "events.parquet"
        pq.write_table(pa.table({"id": [1, 2], "name": ["alpha", "beta"]}), shard)
        handler = self._make_handler(server_mode=True)
        connection = Mock()
        seen: dict[str, object] = {}

        def insert_stream(table, insert_format, chunks, settings, columns=None):
            seen.update(insert_format=insert_format, body=b"".join(chunks), columns=columns)
            assert settings["input_format_parquet_allow_missing_columns"] == 0
            return 2

        connection.insert_stream.side_effect = insert_stream

        result = handler.load_table_bulk("events", [shard], connection, Mock(), Mock())

        assert result == 2
        assert seen == {"insert_format": "Parquet", "body": shard.read_bytes(), "columns": ["id", "name"]}

    def test_server_mode_failure_is_typed_and_terminal(self, tmp_path):
        from benchbox.platforms.base.data_loading import ClickHouseServerLoadError

        shard = tmp_path / "events.tbl"
        shard.write_text("1|alpha\n2|beta\n", encoding="utf-8")
        handler = self._make_handler(server_mode=True)
        connection = Mock()
        connection.insert_stream.side_effect = RuntimeError("server timed out")

        with pytest.raises(ClickHouseServerLoadError) as exc_info:
            handler.load_table_bulk("events", [shard], connection, Mock(), Mock())

        error = exc_info.value
        assert error.table_name == "events"
        assert error.source_files == (shard,)
        assert error.rows_attempted == 0
        assert "server timed out" in str(error)


from benchbox.platforms.clickhouse.metadata import ClickHouseMetadataMixin


class _DummyClickHouseMetadata(ClickHouseMetadataMixin):
    def __init__(self, deployment_mode="local"):
        self.deployment_mode = deployment_mode
        self.data_path = "/tmp/ch"
        self.host = "localhost"
        self.port = 9000
        self.database = "bench"
        self.disable_result_cache = False
        self.logger = SimpleNamespace(debug=lambda *a, **k: None)


class TestClickHouseMetadataCoverage:
    def test_platform_name_and_target_dialect(self):
        assert _DummyClickHouseMetadata(deployment_mode="local").platform_name == "ClickHouse (Local)"
        assert _DummyClickHouseMetadata(deployment_mode="server").get_target_dialect() == "clickhouse"

    def test_get_database_path_variants(self, tmp_path):
        adapter = _DummyClickHouseMetadata(deployment_mode="local")

        duckdb_path = adapter.get_database_path(database_path="/tmp/db.duckdb")
        bare_path = adapter.get_database_path(database_path="/tmp/db")
        assert duckdb_path is not None
        assert bare_path is not None
        assert duckdb_path.endswith(".chdb")
        assert bare_path.endswith(".chdb")

        assert adapter.get_database_path(database_name="bench_local") is None

        server_adapter = _DummyClickHouseMetadata(deployment_mode="server")
        assert server_adapter.get_database_path(database_path="/tmp/db.duckdb") is None

    def test_get_platform_info_local_no_connection(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="local")
        info = adapter.get_platform_info(connection=None)
        assert info["platform_type"] == "clickhouse"
        assert info["platform_version"] is None
        assert info["configuration"]["deployment_mode"] == "local"

    def test_get_platform_info_local_connection(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="local")

        class LocalConn:
            def execute(self, sql):
                assert sql == "SELECT version()"
                return [("24.10.1.1234",)]

        info = adapter.get_platform_info(connection=LocalConn())
        assert info["platform_version"] == "24.10.1.1234"
        assert info["engine_version"] == "24.10.1.1234"
        assert info["engine_version_source"] == "sql_query"

    @pytest.mark.skipif(not CHDB_AVAILABLE, reason=CHDB_SKIP_REASON)
    def test_get_platform_info_local_real_client_reports_version(self):
        from benchbox.platforms.clickhouse.client import ClickHouseLocalClient

        adapter = _DummyClickHouseMetadata(deployment_mode="local")
        client = ClickHouseLocalClient()
        try:
            info = adapter.get_platform_info(connection=client)
        finally:
            client.close()
        assert info["platform_version"]
        assert info["platform_version"] != "unknown"

    def test_get_platform_info_server_connection(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="server")

        class Conn:
            def execute(self, sql):
                if "version()" in sql:
                    return [("24.9",)]
                if "system.settings" in sql:
                    return [("max_threads", "8")]
                if "system.build_options" in sql:
                    return [("BUILD_TYPE", "Release")]
                return []

        info = adapter.get_platform_info(connection=Conn())
        assert info["platform_version"] == "24.9"
        assert info["compute_configuration"]["system_settings"]["max_threads"] == "8"
        assert info["compute_configuration"]["build_options"]["BUILD_TYPE"] == "Release"

    def test_get_platform_info_server_connection_without_cursor_attribute(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="server")

        class Conn:
            def execute(self, sql):
                return [("24.9",)] if "version()" in sql else []

            def __getattr__(self, name):
                raise AttributeError(name)

        assert adapter.get_platform_info(connection=Conn())["platform_version"] == "24.9"

    def test_effective_session_config_captures_changed_settings(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="server")
        statements = []
        changed = [("join_use_nulls", "1"), ("max_memory_usage", "8589934592")]

        class Conn:
            def execute(self, sql):
                statements.append(sql)
                return changed

        connection = Conn()
        adapter.capture_effective_session_config(connection, "after_configuration")
        adapter.capture_effective_session_config(connection, "run_start")
        payload = adapter.effective_session_config_payload()

        assert all("WHERE changed" in statement for statement in statements)
        assert payload["engine"] == adapter.platform_name
        for snapshot in ("after_configuration", "run_start"):
            assert payload["snapshots"][snapshot]["status"] == "captured"
            assert payload["snapshots"][snapshot]["values"] == {
                "join_use_nulls": "1",
                "max_memory_usage": "8589934592",
            }
        assert payload["discrepancies"] == []

    def test_effective_session_config_flags_settings_changed_before_run(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="server")
        rows = [[("max_threads", "4")], [("max_threads", "8")]]

        class Conn:
            def execute(self, _sql):
                return rows.pop(0)

        connection = Conn()
        adapter.capture_effective_session_config(connection, "after_configuration")
        adapter.capture_effective_session_config(connection, "run_start")
        payload = adapter.effective_session_config_payload()

        assert payload["discrepancies"] == [
            {"key": "max_threads", "kind": "changed_before_run", "snapshot": "run_start", "actual": "8"}
        ]
        assert any("max_threads" in line for line in adapter.effective_session_config_report())

    def test_effective_session_config_redacts_discrepancy_values(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="server")
        rows = [[], [("s3_secret_access_key", "hunter2"), ("user_files_path", "/home/runner/files")]]

        class Conn:
            def execute(self, _sql):
                return rows.pop(0)

        connection = Conn()
        adapter.capture_effective_session_config(connection, "after_configuration")
        adapter.capture_effective_session_config(connection, "run_start")
        payload = adapter.effective_session_config_payload()
        report = "\n".join(adapter.effective_session_config_report())

        actual = {entry["key"]: entry["actual"] for entry in payload["discrepancies"]}
        assert "hunter2" not in actual["s3_secret_access_key"]
        assert "/home/runner" not in actual["user_files_path"]
        assert "hunter2" not in report
        assert "/home/runner" not in report

    def test_effective_session_config_unreadable_connection_is_reported(self):
        adapter = _DummyClickHouseMetadata(deployment_mode="local")

        class Conn:
            def execute(self, _sql):
                raise RuntimeError("no system table")

        adapter.capture_effective_session_config(Conn(), "after_configuration")
        payload = adapter.effective_session_config_payload()

        assert payload["snapshots"]["after_configuration"]["status"] == "not_readable"
        assert "not readable" in adapter.effective_session_config_report()[0]


class TestClickHouseWorkloadCoverage:
    @staticmethod
    def _adapter(deployment_mode: str = "server") -> ClickHouseAdapter:
        adapter = ClickHouseAdapter.__new__(ClickHouseAdapter)
        adapter.deployment_mode = deployment_mode
        adapter.fetch_mode = "rows"
        logger = logging.getLogger(f"benchbox.tests.clickhouse.{deployment_mode}")
        logger.debug = Mock()
        adapter.logger = logger
        adapter.verbose_enabled = False
        adapter.very_verbose = False
        adapter.log_verbose = Mock()
        adapter.log_very_verbose = Mock()
        return adapter

    def test_extract_primary_key_columns_handles_inline_and_composite_keys(self):
        adapter = self._adapter()

        columns = adapter._extract_primary_key_columns(
            "CREATE TABLE orders (id INT PRIMARY KEY, customer_id INT, PRIMARY KEY (customer_id, order_id))"
        )

        assert "id" in columns
        assert "customer_id" in columns
        assert "order_id" in columns

    def test_get_existing_tables_handles_local_server_and_errors(self):
        local_adapter = self._adapter(deployment_mode="local")
        local_connection = Mock()
        local_connection.execute.return_value = [("Orders",), "LineItem"]
        assert local_adapter._get_existing_tables(local_connection) == ["orders", "lineitem"]

        server_adapter = self._adapter()
        server_connection = Mock()
        server_connection.execute.return_value = [("Orders",), ("LineItem",)]
        assert server_adapter._get_existing_tables(server_connection) == ["orders", "lineitem"]

        failing_connection = Mock()
        failing_connection.execute.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            server_adapter._get_existing_tables(failing_connection)
        with pytest.raises(RuntimeError, match="boom"):
            local_adapter._get_existing_tables(failing_connection)

    def test_get_table_row_count_uses_execute_not_cursor(self):
        adapter = self._adapter(deployment_mode="local")

        conn = Mock()
        conn.execute.return_value = [(42,)]
        assert adapter.get_table_row_count(conn, "orders") == 42
        conn.execute.assert_called_once_with("SELECT COUNT(*) FROM orders")

        conn2 = Mock(spec=[])
        conn2.execute = Mock(return_value=[(99,)])
        assert adapter.get_table_row_count(conn2, "orders") == 99

        conn3 = Mock()
        conn3.execute.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            adapter.get_table_row_count(conn3, "orders")

    def test_get_constraint_configuration_uses_effective_config(self):
        adapter = self._adapter()
        adapter.get_effective_tuning_configuration = Mock(
            return_value=SimpleNamespace(foreign_keys=SimpleNamespace(enabled=True))
        )

        assert adapter._get_constraint_configuration() == (True, True)

    def test_validate_data_integrity_covers_success_failure_and_missing_execute(self):
        adapter = self._adapter()

        healthy_connection = Mock()
        healthy_connection.execute.return_value = None
        status, details = adapter._validate_data_integrity(None, healthy_connection, {"orders": 1})
        assert status == "PASSED"
        assert details["accessible_tables"] == ["orders"]
        assert details["constraints_enabled"] is True

        def _execute(sql):
            if "lineitem" in sql:
                raise RuntimeError("missing")
            return None

        flaky_connection = SimpleNamespace(execute=_execute)
        status, details = adapter._validate_data_integrity(None, flaky_connection, {"orders": 1, "lineitem": 2})
        assert status == "FAILED"
        assert details["inaccessible_tables"] == ["lineitem"]
        assert details["constraints_enabled"] is False

        status, details = adapter._validate_data_integrity(None, SimpleNamespace(execute=None), {"orders": 1})
        assert status == "FAILED"
        assert "execute() method" in details["integrity_error"]

    def test_execute_query_turns_validation_failures_into_failed_results(self):
        adapter = self._adapter()
        connection = Mock()
        connection.execute.return_value = [(1,), (2,)]

        validation_result = SimpleNamespace(
            is_valid=False,
            warning_message=None,
            error_message="row count mismatch",
            expected_row_count=5,
        )

        with patch("benchbox.core.validation.query_validation.QueryValidator") as validator_cls:
            validator_cls.return_value.validate_query_result.return_value = validation_result
            result = adapter.execute_query(connection, "SELECT * FROM orders", "Q2", benchmark_type="tpch")

        assert result["status"] == "FAILED"
        assert result["row_count_validation"]["status"] == "FAILED"
        assert result["row_count_validation"]["error"] == "row count mismatch"
        assert result["error"] == "row count mismatch"

    def test_execute_query_returns_failure_payload_on_exceptions(self):
        adapter = self._adapter()
        connection = Mock()
        connection.execute.side_effect = RuntimeError("boom")

        result = adapter.execute_query(connection, "SELECT * FROM orders", "Q3")

        assert result["status"] == "FAILED"
        assert result["error"] == "boom"
        assert result["error_type"] == "RuntimeError"


_SESSION_CAP_MODES = [
    "server",
    pytest.param("local", marks=pytest.mark.skipif(not CHDB_AVAILABLE, reason=CHDB_SKIP_REASON)),
]


class TestClickHouseSessionCapOptions:
    @pytest.mark.parametrize("platform", ["clickhouse-server", "clickhouse-local"])
    def test_platform_options_accepted_and_typed(self, platform):
        from benchbox.core.hooks.platform_hooks import PlatformHookRegistry

        parsed = PlatformHookRegistry.parse_options(
            platform, [("max_threads", "6"), ("max_memory_usage", "4GB"), ("max_execution_time", "120")]
        )
        assert {key: parsed[key] for key in ("max_threads", "max_memory_usage", "max_execution_time")} == {
            "max_threads": 6,
            "max_memory_usage": "4GB",
            "max_execution_time": 120,
        }

    @pytest.mark.parametrize("mode", _SESSION_CAP_MODES)
    def test_options_reach_session_settings(self, mode):
        adapter = ClickHouseAdapter.from_config(
            {
                "_deployment_selector": mode,
                "max_threads": 6,
                "max_memory_usage": "4GB",
                "max_execution_time": 120,
                "strict_validation": False,
                "disable_result_cache": False,
            }
        )
        connection = Mock()
        adapter.validate_session_cache_control = Mock(return_value={"validated": True, "cache_disabled": True})
        adapter.configure_for_benchmark(connection, "tpch")
        statements = [call[0][0] for call in connection.execute.call_args_list]
        assert "SET max_threads = 6" in statements
        assert "SET max_execution_time = 120" in statements
        assert f"SET max_memory_usage = {4 * 1024**3}" in statements

    @pytest.mark.parametrize("mode", _SESSION_CAP_MODES)
    def test_defaults_do_not_set_threads(self, mode):
        adapter = ClickHouseAdapter.from_config(
            {"_deployment_selector": mode, "strict_validation": False, "disable_result_cache": False}
        )
        connection = Mock()
        adapter.validate_session_cache_control = Mock(return_value={"validated": True, "cache_disabled": True})
        adapter.configure_for_benchmark(connection, "tpch")
        statements = [call[0][0] for call in connection.execute.call_args_list]
        assert not any("max_threads" in statement for statement in statements)
        assert f"SET max_memory_usage = {8 * 1024**3}" in statements
        assert "SET max_execution_time = 300" in statements
