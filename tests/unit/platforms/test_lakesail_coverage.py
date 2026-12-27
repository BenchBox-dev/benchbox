# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def mock_pyspark():
    mock_spark_session = MagicMock()
    mock_builder = MagicMock()
    mock_builder.remote.return_value = mock_builder
    mock_builder.config.return_value = mock_builder
    mock_builder.create.return_value = mock_spark_session

    mock_spark_session.version = "3.5.0"
    mock_spark_session.catalog.listDatabases.return_value = []
    mock_spark_session.sql.return_value = MagicMock()
    mock_spark_session.conf = MagicMock()

    mock_session_class = MagicMock()
    mock_session_class.builder = mock_builder

    with (
        patch.dict(
            "sys.modules",
            {
                "pyspark": MagicMock(__version__="3.5.0"),
                "pyspark.sql": MagicMock(SparkSession=mock_session_class),
                "pyspark.sql.types": MagicMock(
                    StructType=MagicMock(),
                    StructField=MagicMock(),
                    StringType=MagicMock(),
                    IntegerType=MagicMock(),
                    LongType=MagicMock(),
                    DoubleType=MagicMock(),
                    DecimalType=MagicMock(),
                    DateType=MagicMock(),
                ),
            },
        ),
        patch("benchbox.platforms.lakesail.is_spark_connect_reachable", return_value=True),
    ):
        yield mock_session_class, mock_spark_session


class TestLakeSailInitNoPyspark:
    def test_init_raises_when_no_pyspark_and_deps_missing(self):
        import benchbox.platforms.lakesail as mod

        orig = mod.SparkSession
        try:
            mod.SparkSession = None
            with (
                patch(
                    "benchbox.platforms.lakesail.check_platform_dependencies",
                    return_value=(False, ["pyspark"]),
                ),
                patch(
                    "benchbox.platforms.lakesail.get_dependency_error_message",
                    return_value="pyspark is required",
                ),
                pytest.raises(ImportError, match="pyspark is required"),
            ):
                from benchbox.platforms.lakesail import LakeSailAdapter

                LakeSailAdapter()
        finally:
            mod.SparkSession = orig

    def test_init_ok_when_no_pyspark_but_deps_available(self):
        import benchbox.platforms.lakesail as mod

        orig = mod.SparkSession
        try:
            mod.SparkSession = None
            with (
                patch(
                    "benchbox.platforms.lakesail.check_platform_dependencies",
                    return_value=(True, []),
                ),
            ):
                from benchbox.platforms.lakesail import LakeSailAdapter

                adapter = LakeSailAdapter()
            assert adapter.endpoint == "sc://localhost:50051"
        finally:
            mod.SparkSession = orig


class TestLakeSailFromConfig:
    def test_from_config_with_explicit_database(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        config = {
            "benchmark": "tpch",
            "scale_factor": 1.0,
            "database": "my_explicit_db",
            "endpoint": "sc://server:50051",
        }
        adapter = LakeSailAdapter.from_config(config)
        assert adapter.database == "my_explicit_db"

    def test_from_config_optional_keys_forwarded(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        config = {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "shuffle_partitions": 100,
            "adaptive_enabled": False,
            "table_format": "orc",
            "spark_config": {"some.key": "val"},
            "disable_cache": False,
        }
        adapter = LakeSailAdapter.from_config(config)
        assert adapter.shuffle_partitions == 100
        assert adapter.adaptive_enabled is False
        assert adapter.table_format == "orc"
        assert adapter.spark_config == {"some.key": "val"}
        assert adapter.disable_cache is False


class TestLakeSailDatabasePerTableFormat:
    def test_a_delta_run_does_not_reuse_the_parquet_database(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        config = {"benchmark": "tpch", "scale_factor": 0.01}
        default = LakeSailAdapter.from_config(dict(config)).database
        parquet = LakeSailAdapter.from_config({**config, "table_format": "parquet"}).database
        delta = LakeSailAdapter.from_config({**config, "table_format": "delta"}).database
        named = LakeSailAdapter.from_config({**config, "table_format": "delta", "database": "mine"}).database

        assert parquet == default
        assert delta == f"{default}_delta"
        assert named == "mine"


class TestLakeSailGetPlatformInfo:
    def test_platform_info_records_the_sail_servers_version(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        mock_conn = MagicMock()
        mock_conn.version = "4.2.0"
        mock_conn.range.return_value.select.return_value.first.return_value = ["0.8.0"]

        adapter = LakeSailAdapter()
        info = adapter.get_platform_info(connection=mock_conn)

        assert info["platform_version"] == "0.8.0"

    def test_platform_info_connection_version_error(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        mock_conn = MagicMock()
        mock_conn.range.side_effect = RuntimeError("no version")

        adapter = LakeSailAdapter()
        info = adapter.get_platform_info(connection=mock_conn)

        assert info["platform_version"] is None

    def test_platform_info_pyspark_version_importerror(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        with patch.object(mod, "SparkSession", MagicMock()):
            adapter = mod.LakeSailAdapter()
            with patch.dict("sys.modules", {"pyspark": None}):
                info = adapter.get_platform_info()
            assert info["client_library_version"] is None


class TestLakeSailGetSparkConf:
    def test_spark_conf_disable_cache_false(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter(disable_cache=False)
        conf = adapter._get_spark_conf()
        assert "spark.sql.inMemoryColumnarStorage.enabled" not in conf

    def test_spark_conf_merges_user_spark_config(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter(spark_config={"custom.key": "custom_val"})
        conf = adapter._get_spark_conf()
        assert conf["custom.key"] == "custom_val"

    def test_a_remote_server_is_not_given_a_client_warehouse_path(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        remote = LakeSailAdapter(table_format="delta", endpoint="sc://sail.example.com:50051")

        assert "spark.sql.warehouse.dir" not in remote._get_spark_conf()

    def test_delta_tables_get_an_absolute_warehouse_directory(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        delta = LakeSailAdapter(table_format="delta")._get_spark_conf()
        chosen = LakeSailAdapter(
            table_format="delta", spark_config={"spark.sql.warehouse.dir": "/srv/wh"}
        )._get_spark_conf()

        assert Path(delta["spark.sql.warehouse.dir"]).is_absolute()
        assert chosen["spark.sql.warehouse.dir"] == "/srv/wh"
        assert "spark.sql.warehouse.dir" not in LakeSailAdapter()._get_spark_conf()


class TestLakeSailTableFormatOption:
    def test_table_format_delta_is_an_accepted_platform_option(self):
        from benchbox.cli.platform_hooks import PlatformHookRegistry

        parsed = PlatformHookRegistry.parse_options("lakesail", [("table_format", "delta")])

        assert parsed["table_format"] == "delta"


class TestLakeSailSessionOwnership:
    def test_only_the_connection_that_started_the_server_stops_it(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        outer, nested, server = MagicMock(), MagicMock(), MagicMock()

        def start_server():
            if adapter._managed_server_process is None:
                adapter._managed_server_process = server

        def validate_and_close(**_):
            with patch.object(adapter, "_create_spark_session", return_value=nested):
                start_server()
                adapter.close_connection(nested)
            adapter._spark_session = outer

        with (
            patch.object(adapter, "_ensure_server_ready", side_effect=start_server),
            patch.object(adapter, "_create_spark_session", return_value=outer),
            patch.object(adapter, "capture_effective_session_config"),
            patch.object(adapter, "check_server_database_exists", return_value=True),
            patch.object(adapter, "handle_existing_database", side_effect=validate_and_close),
        ):
            adapter.create_connection()

        server.terminate.assert_not_called()
        adapter.close_connection(outer)
        server.terminate.assert_called_once()

    def test_a_nested_connection_closed_during_reuse_leaves_the_session_in_place(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        outer, nested = MagicMock(), MagicMock()

        def validate_and_close(**_):
            adapter._spark_session = nested
            adapter.close_connection(nested)

        with (
            patch.object(adapter, "_ensure_server_ready"),
            patch.object(adapter, "_create_spark_session", return_value=outer),
            patch.object(adapter, "capture_effective_session_config"),
            patch.object(adapter, "check_server_database_exists", return_value=True),
            patch.object(adapter, "handle_existing_database", side_effect=validate_and_close),
        ):
            assert adapter.create_connection() is outer

        assert adapter._spark_session is outer
        nested.stop.assert_called_once()
        outer.stop.assert_not_called()


class TestLakeSailCreateSparkSession:
    def test_create_spark_session_calls_remote(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(endpoint="sc://myhost:50051")
            result = adapter._create_spark_session()

        mock_session_class.builder.remote.assert_called_with("sc://myhost:50051")
        assert result is mock_session


class TestLakeSailCheckServerDatabaseExists:
    def test_check_db_exists_uses_existing_session(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark
        mock_db = MagicMock()
        mock_db.name = "mydb"
        mock_session.catalog.listDatabases.return_value = [mock_db]

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")
            adapter._spark_session = mock_session

            result = adapter.check_server_database_exists(database="mydb")

        assert result is True
        mock_session_class.builder.remote.assert_not_called()

    def test_check_db_creates_session_and_stops(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark
        mock_session.catalog.listDatabases.return_value = []

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="test_db")
            adapter._spark_session = None

            result = adapter.check_server_database_exists(database="test_db")

        assert result is False
        mock_session.stop.assert_called_once()

    def test_check_db_returns_false_on_exception(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark
        mock_session_class.builder.remote.side_effect = RuntimeError("connection refused")

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter()
            result = adapter.check_server_database_exists()

        assert result is False

    def test_check_db_stop_error_suppressed_in_finally(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark
        mock_session.catalog.listDatabases.return_value = []
        mock_session.stop.side_effect = RuntimeError("stop failed")

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter()
            result = adapter.check_server_database_exists()

        assert result is False


class TestLakeSailDropDatabase:
    def test_drop_database_invalid_identifier_raises(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter(database="valid_db")
        with pytest.raises(ValueError, match="Invalid database identifier"):
            adapter.drop_database(database="123invalid")

    def test_drop_database_nonexistent_returns_early(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")

            with patch.object(adapter, "check_server_database_exists", return_value=False):
                adapter.drop_database(database="mydb")

            mock_session.sql.assert_not_called()

    def test_drop_database_success(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")

            with patch.object(adapter, "check_server_database_exists", return_value=True):
                adapter.drop_database(database="mydb")

            mock_session.sql.assert_called_once_with("DROP DATABASE IF EXISTS mydb CASCADE")
            mock_session.stop.assert_called_once()

    def test_drop_database_uses_existing_session(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")
            adapter._spark_session = mock_session

            with patch.object(adapter, "check_server_database_exists", return_value=True):
                adapter.drop_database(database="mydb")

        mock_session.stop.assert_not_called()
        mock_session.sql.assert_called_with("DROP DATABASE IF EXISTS mydb CASCADE")

    def test_drop_database_exception_raises_runtime_error(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark
        mock_session.sql.side_effect = Exception("permission denied")

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")

            with (
                patch.object(adapter, "check_server_database_exists", return_value=True),
                pytest.raises(RuntimeError, match="Failed to drop database"),
            ):
                adapter.drop_database(database="mydb")

    def test_drop_database_default_database_name(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="default_db")

            with patch.object(adapter, "check_server_database_exists", return_value=True):
                adapter.drop_database()

            mock_session.sql.assert_called_once_with("DROP DATABASE IF EXISTS default_db CASCADE")


class TestLakeSailCreateConnection:
    def test_create_connection_database_was_reused_skips_db_check(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="reused_db")

            with patch.object(adapter, "handle_existing_database"):
                adapter.database_was_reused = True
                adapter.create_connection()

        assert adapter._spark_session is mock_session
        calls = [str(c) for c in mock_session.sql.call_args_list]
        assert any("USE" in c for c in calls)

    def test_create_connection_creates_db_when_not_exists(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="new_db")

            with (
                patch.object(adapter, "handle_existing_database"),
                patch.object(adapter, "check_server_database_exists", return_value=False),
            ):
                adapter.database_was_reused = False
                adapter.create_connection()

        assert adapter._spark_session is mock_session
        sql_calls = [c[0][0] for c in mock_session.sql.call_args_list]
        assert any("CREATE DATABASE" in s for s in sql_calls)
        assert any("USE" in s for s in sql_calls)

    def test_create_connection_skips_create_when_db_exists(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="existing_db")

            with (
                patch.object(adapter, "handle_existing_database"),
                patch.object(adapter, "check_server_database_exists", return_value=True),
            ):
                adapter.database_was_reused = False
                adapter.create_connection()

        sql_calls = [c[0][0] for c in mock_session.sql.call_args_list]
        assert not any("CREATE DATABASE" in s for s in sql_calls)
        assert any("USE" in s for s in sql_calls)

    def test_create_connection_exception_stops_and_clears_session(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")

            with (
                patch.object(adapter, "handle_existing_database", side_effect=RuntimeError("db error")),
                pytest.raises(RuntimeError, match="db error"),
            ):
                adapter.create_connection()

        mock_session.stop.assert_called_once()
        assert adapter._spark_session is None

    def test_create_connection_stop_error_in_exception_handler_suppressed(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark
        mock_session.stop.side_effect = RuntimeError("stop failed")

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter(database="mydb")

            with (
                patch.object(adapter, "handle_existing_database", side_effect=RuntimeError("original error")),
                pytest.raises(RuntimeError, match="original error"),
            ):
                adapter.create_connection()

        assert adapter._spark_session is None


class TestLakeSailCreateSchema:
    def test_create_schema_success(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark

        adapter = LakeSailAdapter(table_format="parquet")

        mock_benchmark = MagicMock()
        with patch.object(
            adapter,
            "_create_schema_with_tuning",
            return_value="CREATE TABLE orders (id INT); CREATE TABLE lineitem (id INT)",
        ):
            elapsed = adapter.create_schema(mock_benchmark, mock_session)

        assert isinstance(elapsed, float)
        assert mock_session.sql.call_count >= 2

    def test_create_schema_table_already_exists_retries(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark

        existing = MagicMock()
        existing.name = "orders"
        mock_session.catalog.listTables.return_value = [existing]

        mock_session.sql.side_effect = [
            Exception("table already exists"),
            MagicMock(),
            MagicMock(),
        ]

        adapter = LakeSailAdapter(table_format="parquet")
        mock_benchmark = MagicMock()
        with patch.object(
            adapter,
            "_create_schema_with_tuning",
            return_value="CREATE TABLE orders (id INT)",
        ):
            adapter.create_schema(mock_benchmark, mock_session)

        calls = [str(c) for c in mock_session.sql.call_args_list]
        assert any("DROP TABLE IF EXISTS" in c for c in calls)

    def test_create_schema_non_exists_error_raises(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        mock_session.sql.side_effect = Exception("syntax error")

        adapter = LakeSailAdapter()
        mock_benchmark = MagicMock()
        with (
            patch.object(
                adapter,
                "_create_schema_with_tuning",
                return_value="CREATE TABLE orders (id INT)",
            ),
            pytest.raises(Exception, match="syntax error"),
        ):
            adapter.create_schema(mock_benchmark, mock_session)

    def test_create_schema_skips_empty_statements(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark

        existing = MagicMock()
        existing.name = "orders"
        mock_session.catalog.listTables.return_value = [existing]

        adapter = LakeSailAdapter()
        mock_benchmark = MagicMock()
        with patch.object(
            adapter,
            "_create_schema_with_tuning",
            return_value="CREATE TABLE orders (id INT); ; ",
        ):
            adapter.create_schema(mock_benchmark, mock_session)

        assert mock_session.sql.call_count == 1


class TestLakeSailLoadData:
    def test_load_data_delegates_to_mixin(self, mock_pyspark):
        from pathlib import Path

        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_benchmark = MagicMock()
        mock_conn = MagicMock()
        expected = ({"orders": 100}, 1.0, None)

        with patch.object(adapter, "_load_data_spark", return_value=expected) as mock_mixin:
            result = adapter.load_data(mock_benchmark, mock_conn, Path("/tmp/data"))

        mock_mixin.assert_called_once_with(mock_benchmark, Path("/tmp/data"), mock_conn)
        assert result == expected


class TestLakeSailConfigureForBenchmark:
    def test_configure_non_olap_benchmark_no_confs_set(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        adapter = LakeSailAdapter()
        adapter.configure_for_benchmark(mock_session, "ssb")
        mock_session.conf.set.assert_not_called()

    def test_configure_for_benchmark_exception_logged(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        mock_session.conf.set.side_effect = Exception("conf error")

        adapter = LakeSailAdapter()
        adapter.configure_for_benchmark(mock_session, "tpch")


class TestLakeSailCloseConnection:
    def test_close_connection_stop_error_logged(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        mock_session.stop.side_effect = RuntimeError("stop error")

        adapter = LakeSailAdapter()
        adapter.close_connection(mock_session)


class TestLakeSailTestConnection:
    def test_test_connection_success(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, mock_session = mock_pyspark

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter()
            result = adapter.test_connection()

        assert result is True
        mock_session.sql.assert_called_with("SELECT 1")
        mock_session.stop.assert_called_once()

    def test_test_connection_failure(self, mock_pyspark):
        import benchbox.platforms.lakesail as mod

        mock_session_class, _ = mock_pyspark
        mock_session_class.builder.remote.side_effect = Exception("refused")

        with patch.object(mod, "SparkSession", mock_session_class):
            from benchbox.platforms.lakesail import LakeSailAdapter

            adapter = LakeSailAdapter()
            result = adapter.test_connection()

        assert result is False


class TestLakeSailSupportsTuningType:
    def test_supports_tuning_type_import_error(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()

        with patch.dict("sys.modules", {"benchbox.core.tuning.interface": None}):
            result = adapter.supports_tuning_type("partitioning")

        assert result is False


class TestLakeSailGenerateTuningClause:
    def test_generate_tuning_clause_no_partition_cols(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_tuning = MagicMock()
        mock_tuning.has_any_tuning.return_value = True
        mock_tuning.get_columns_by_type.return_value = []

        clause = adapter.generate_tuning_clause(mock_tuning)
        assert clause == ""

    def test_generate_tuning_clause_import_error(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_tuning = MagicMock()
        mock_tuning.has_any_tuning.return_value = True

        with patch.dict("sys.modules", {"benchbox.core.tuning.interface": None}):
            clause = adapter.generate_tuning_clause(mock_tuning)

        assert clause == ""


class TestLakeSailApplyTableTunings:
    def test_apply_table_tunings_calls_log_partition(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_tuning = MagicMock()
        mock_conn = MagicMock()

        with patch("benchbox.platforms.base.tuning_utils.log_partition_tunings") as mock_log:
            adapter.apply_table_tunings(mock_tuning, mock_conn)
            mock_log.assert_called_once_with(mock_tuning, adapter.logger, "LakeSail")


class TestLakeSailApplyUnifiedTuning:
    def test_apply_unified_tuning_none_returns_early(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        adapter.apply_unified_tuning(None, MagicMock())

    def test_apply_unified_tuning_calls_sub_methods(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_conn = MagicMock()

        mock_config = MagicMock()
        mock_config.platform_optimizations = None
        mock_config.table_tunings = {"orders": MagicMock()}

        with (
            patch.object(adapter, "apply_constraint_configuration") as mock_constraints,
            patch.object(adapter, "apply_table_tunings") as mock_table_tunings,
        ):
            adapter.apply_unified_tuning(mock_config, mock_conn)

        mock_constraints.assert_called_once()
        mock_table_tunings.assert_called_once()

    def test_apply_unified_tuning_with_platform_optimizations(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_conn = MagicMock()
        mock_platform_opt = MagicMock()

        mock_config = MagicMock()
        mock_config.platform_optimizations = mock_platform_opt
        mock_config.table_tunings = {}

        with (
            patch.object(adapter, "apply_constraint_configuration"),
            patch.object(adapter, "apply_platform_optimizations") as mock_plat,
        ):
            adapter.apply_unified_tuning(mock_config, mock_conn)

        mock_plat.assert_called_once_with(mock_platform_opt, mock_conn)


class TestLakeSailApplyPlatformOptimizations:
    def test_apply_platform_opts_none_returns_early(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        adapter.apply_platform_optimizations(None, MagicMock())

    def test_apply_platform_opts_sets_spark_conf(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        adapter = LakeSailAdapter()

        mock_config = MagicMock()
        mock_config.spark = {"sql.shuffle.partitions": "400"}

        adapter.apply_platform_optimizations(mock_config, mock_session)

        mock_session.conf.set.assert_not_called()

    def test_apply_platform_opts_conf_error_logged(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        mock_session.conf.set.side_effect = Exception("conf error")

        adapter = LakeSailAdapter()
        mock_config = MagicMock()
        mock_config.spark = {"bad.key": "value"}

        adapter.apply_platform_optimizations(mock_config, mock_session)

    def test_apply_platform_opts_no_spark_attr(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        adapter = LakeSailAdapter()

        mock_config = MagicMock(spec=[])

        adapter.apply_platform_optimizations(mock_config, mock_session)
        mock_session.conf.set.assert_not_called()


class TestLakeSailApplyConstraintConfiguration:
    def test_apply_constraints_primary_key_enabled(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_pk = MagicMock()
        mock_pk.enabled = True
        mock_fk = MagicMock()
        mock_fk.enabled = False

        with patch.object(adapter.logger, "info") as mock_log:
            adapter.apply_constraint_configuration(mock_pk, mock_fk, MagicMock())

        calls = [str(c) for c in mock_log.call_args_list]
        assert any("Primary key" in c for c in calls)

    def test_apply_constraints_foreign_key_enabled(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        mock_pk = MagicMock()
        mock_pk.enabled = False
        mock_fk = MagicMock()
        mock_fk.enabled = True

        with patch.object(adapter.logger, "info") as mock_log:
            adapter.apply_constraint_configuration(mock_pk, mock_fk, MagicMock())

        calls = [str(c) for c in mock_log.call_args_list]
        assert any("Foreign key" in c for c in calls)

    def test_apply_constraints_none_values(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        adapter = LakeSailAdapter()
        adapter.apply_constraint_configuration(None, None, MagicMock())


class TestLakeSailGetExistingTables:
    def test_get_existing_tables_success(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        t1, t2 = MagicMock(), MagicMock()
        t1.name = "Orders"
        t2.name = "LINEITEM"
        mock_session.catalog.listTables.return_value = [t1, t2]

        adapter = LakeSailAdapter()
        tables = adapter._get_existing_tables(mock_session)

        assert tables == ["orders", "lineitem"]

    def test_a_failed_listing_is_not_an_empty_catalog(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        mock_session.catalog.listTables.side_effect = RuntimeError("catalog error")

        with pytest.raises(RuntimeError, match="catalog error"):
            LakeSailAdapter()._get_existing_tables(mock_session)


class TestLakeSailAnalyzeTable:
    def test_analyze_table_exception_logged(self, mock_pyspark):
        from benchbox.platforms.lakesail import LakeSailAdapter

        _, mock_session = mock_pyspark
        mock_session.sql.side_effect = RuntimeError("analyze failed")

        adapter = LakeSailAdapter()
        adapter.analyze_table(mock_session, "orders")


class _LeftoverWarehouse:
    def __init__(self, directories: set[str]):
        self.directories = directories
        self.tables: list[str] = []
        self.catalog = SimpleNamespace(
            listTables=lambda: [SimpleNamespace(name=name) for name in self.tables], clearCache=lambda: None
        )

    def sql(self, query: str) -> SimpleNamespace:
        created = re.match(r"\s*CREATE TABLE (?:IF NOT EXISTS )?`?(\w+)", query)
        if created:
            name = created[1].lower()
            if name in self.directories:
                raise RuntimeError(f"[LOCATION_ALREADY_EXISTS] the location of {name} already exists")
            self.tables.append(name)
            self.directories.add(name)
        elif query.startswith("DROP DATABASE"):
            self.directories.clear()
        rows = [("bench",)] if "current_database" in query else []
        return SimpleNamespace(collect=lambda: rows, columns=[])


class TestBuildLakeSailConfig:
    def test_build_lakesail_config_calls_build_platform_config(self):
        from benchbox.platforms.lakesail import _build_lakesail_config

        mock_result = MagicMock()
        mock_info = MagicMock()

        with patch(
            "benchbox.platforms.base.config_utils.build_platform_config", return_value=mock_result
        ) as mock_build:
            result = _build_lakesail_config(
                platform="lakesail",
                options={"endpoint": "sc://host:50051"},
                overrides={},
                info=mock_info,
            )

        mock_build.assert_called_once()
        call_kwargs = mock_build.call_args[1]
        assert call_kwargs["platform_type"] == "lakesail"
        assert call_kwargs["credential_key"] == "lakesail"
        assert result is mock_result
