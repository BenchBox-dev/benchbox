from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.redshift import RedshiftAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def adapter_factory(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", Mock())
    monkeypatch.setattr("benchbox.platforms.redshift.get_dependency_group_packages", lambda platform: [])

    def make(**kwargs):
        return RedshiftAdapter(
            host="test.redshift.amazonaws.com", username="reader", password="test", table_mode="external", **kwargs
        )

    return make


class _Reader:
    def __init__(self, tables=("orders",)):
        self.tables = tables
        self.executed = []
        self.result = []

    def cursor(self):
        return self

    def execute(self, sql, args=()):
        self.executed.append(sql)
        if "svv_external_tables" in sql:
            assert args == ("lake",)
            self.result = [(table,) for table in self.tables]
        elif sql == 'SELECT COUNT(*) FROM "lake"."orders"':
            self.result = [(17,)]
        elif sql == 'SELECT 1 FROM "lake"."orders" LIMIT 1':
            self.result = [(1,)]
        elif sql.startswith("SET ") or sql == "SELECT version()":
            self.result = [("test",)]
        elif "current_setting" in sql:
            self.result = [("off",)]
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0]

    def close(self):
        pass


def test_repeat_attach_and_validate_without_local_data_or_writes(adapter_factory, tmp_path):
    adapter = adapter_factory(external_schema="lake")
    benchmark = SimpleNamespace(get_schema=lambda: {"orders": {}})
    reader = _Reader()
    with (
        patch.object(adapter, "_connect_with_driver", return_value=reader),
        patch.object(adapter, "_create_admin_connection", side_effect=AssertionError),
        patch.object(adapter, "_create_glue_client", side_effect=AssertionError),
        patch.object(adapter, "_create_s3_client", side_effect=AssertionError),
        patch.object(adapter, "_run_vacuum_analyze_isolated", side_effect=AssertionError),
    ):
        for _ in range(2):
            connection = adapter.create_connection()
            assert adapter.database_was_reused
            stats, _, _ = adapter.create_external_tables(benchmark, connection, tmp_path / "missing")
            assert stats == {"orders": 17}
            assert adapter._get_existing_tables(connection) == ["orders"]
            assert adapter._validate_data_integrity(benchmark, connection, stats)[0] == "PASSED"
            adapter.configure_for_benchmark(connection, "tpch")
    assert reader.executed.count('SELECT COUNT(*) FROM "lake"."orders"') == 2


def test_missing_table_never_falls_back_to_registration(adapter_factory, tmp_path):
    adapter = adapter_factory(external_schema="lake")
    reader = _Reader(tables=())
    with pytest.raises(ValueError, match="Missing external tables.*orders"):
        adapter.create_external_tables(SimpleNamespace(get_schema=lambda: {"orders": {}}), reader, tmp_path)
    assert len(reader.executed) == 1


@pytest.mark.parametrize("setting", ["auto_vacuum", "auto_analyze", "force_recreate", "tuning_enabled"])
def test_attachment_rejects_writes_before_connect(adapter_factory, setting):
    adapter = adapter_factory(**{setting: True})
    with patch.object(adapter, "_connect_with_driver", side_effect=AssertionError), pytest.raises(ConfigurationError):
        adapter.create_connection()


@pytest.mark.parametrize(
    "config", [{"test_execution_type": "maintenance"}, {"tpch_refresh_functions": True}, {"gather_statistics": True}]
)
def test_attachment_refuses_mutating_runs(adapter_factory, config):
    with pytest.raises(ConfigurationError, match="Read-only"):
        adapter_factory().run_enhanced_benchmark(object(), **config)


@pytest.mark.parametrize("sql", ["DELETE FROM orders", "SELECT 1; DROP TABLE orders", "SELECT 1 INTO copied"])
def test_attachment_rejects_writes_in_query_api(adapter_factory, sql):
    reader = _Reader()
    result = adapter_factory().execute_query(reader, sql, "Q")
    assert result["status"] == "FAILED"
    assert result["error_type"] == "ValueError"
    assert not reader.executed


def test_attachment_accepts_qualified_read(adapter_factory):
    reader = _Reader()
    adapter = adapter_factory(external_schema="lake")
    with patch.object(adapter, "_last_statement_id", return_value=None):
        result = adapter.execute_query(reader, 'SELECT COUNT(*) FROM "lake"."orders"', "Q")
    assert result["status"] == "SUCCESS", result
    assert result["rows_returned"] == 1


def test_existing_schema_stops_before_upload_or_catalog_create(adapter_factory, tmp_path):
    adapter = adapter_factory(external_table_action="create", iam_role="test", s3_bucket="test")
    glue, s3, connection = Mock(), Mock(), Mock()
    connection.cursor.return_value.fetchone.return_value = (1,)
    source = tmp_path / "orders.parquet"
    source.write_bytes(b"test")
    with (
        patch.object(adapter, "_resolve_data_files", return_value={"orders": [source]}),
        patch.object(adapter, "_build_external_column_list", return_value=[("id", "INT")]),
        patch.object(adapter, "_create_glue_client", return_value=glue),
        patch.object(adapter, "_create_s3_client", return_value=s3),
        pytest.raises(ValueError, match="already exists"),
    ):
        adapter.create_external_tables(object(), connection, tmp_path)
    assert not glue.mock_calls and not s3.mock_calls


def test_failed_staging_never_replaces_glue_pointer(adapter_factory, tmp_path):
    adapter = adapter_factory(external_table_action="replace", iam_role="test", s3_bucket="test")
    glue, s3, connection = Mock(), Mock(), Mock()
    connection.cursor.return_value.fetchall.return_value = [("dev_external",)]
    staged = tmp_path / "orders.parquet"
    staged.write_bytes(b"test")
    s3.head_object.return_value = {"ContentLength": 0}
    with (
        patch.object(adapter, "_external_sources", return_value={"orders": ("iceberg", [tmp_path])}),
        patch.object(adapter, "_build_external_column_list", return_value=[("id", "INT")]),
        patch.object(adapter, "_create_glue_client", return_value=glue),
        patch.object(adapter, "_create_s3_client", return_value=s3),
        patch("benchbox.platforms.redshift.prepare_iceberg_registration", return_value="1"),
        patch(
            "benchbox.platforms.redshift.relocate_iceberg_table", return_value=SimpleNamespace(data_files=[staged.name])
        ),
        pytest.raises(ValueError, match="size mismatch"),
    ):
        adapter.create_external_tables(object(), connection, tmp_path)
    assert not glue.mock_calls
