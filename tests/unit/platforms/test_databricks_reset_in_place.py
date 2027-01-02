from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.databricks import DatabricksAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def adapter():
    with patch("benchbox.platforms.databricks.adapter.check_platform_dependencies", return_value=(True, [])):
        instance = DatabricksAdapter(
            server_hostname="h.cloud.databricks.com",
            http_path="/sql/1.0/warehouses/x",
            access_token="t",
            catalog="cat",
            schema="sch",
        )
    instance.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}, "lineitem": {}})
    return instance


TYPES_QUERY = "SELECT table_name, table_type FROM cat.information_schema.tables WHERE table_schema = lower('sch')"
BENCHMARK_ROWS = [("sch", "orders", False), ("sch", "lineitem", False), ("sch", "benchbox_tuning_metadata", False)]


def _connection(tables, fail_on=None, types=None, information_schema=True):
    cursor = MagicMock()
    executed = []
    known = {row[1]: "MANAGED" for row in tables} if types is None else types

    def execute(sql):
        executed.append(sql)
        if fail_on and fail_on in sql:
            raise RuntimeError("boom")
        if not information_schema and "information_schema" in sql:
            raise RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] information_schema.tables")

    def fetchall():
        sql = executed[-1]
        if sql == "SHOW CATALOGS":
            return [("cat",)]
        if sql.startswith("SHOW SCHEMAS"):
            return [("sch",)]
        if "information_schema" in sql:
            return list(known.items())
        if sql.startswith("DESCRIBE TABLE EXTENDED"):
            kind = known.get(sql.split("`")[1], "")
            return [("type", "string", None), ("# Detailed Table Information", "", ""), ("Type", kind, "")]
        return tables

    cursor.execute.side_effect = execute
    cursor.fetchall.side_effect = fetchall
    connection = MagicMock()
    connection.cursor.return_value = cursor
    return connection, executed


def _changes(executed):
    return [sql for sql in executed if not sql.startswith(("SHOW", "SELECT", "DESCRIBE", "USE"))]


def _forced_connect(adapter, connection):
    adapter.force_recreate = True
    adapter._ensure_session_cache_disabled = MagicMock()
    with patch.object(adapter, "_create_admin_connection", return_value=connection):
        adapter.create_connection()


def test_forced_native_run_checks_a_schema_written_in_another_case(adapter):
    adapter.catalog, adapter.schema = "Cat", "SCH"
    types = {row[1]: "MANAGED" for row in BENCHMARK_ROWS} | {"orders": "EXTERNAL"}
    connection, executed = _connection(BENCHMARK_ROWS, types=types)

    with pytest.raises(RuntimeError, match=r"orders \(EXTERNAL\).*Nothing was changed"):
        _forced_connect(adapter, connection)

    assert _changes(executed) == []


@pytest.mark.parametrize("catalog_has_information_schema", [True, False], ids=["unity", "no-information-schema"])
@pytest.mark.parametrize("table", ["orders", "benchbox_tuning_metadata"])
@pytest.mark.parametrize("kind", ["EXTERNAL", "FOREIGN", "VIEW"])
def test_forced_native_run_changes_nothing_over_a_table_that_is_not_managed(
    adapter, kind, table, catalog_has_information_schema
):
    types = {row[1]: "MANAGED" for row in BENCHMARK_ROWS} | {table: kind}
    connection, executed = _connection(BENCHMARK_ROWS, types=types, information_schema=catalog_has_information_schema)

    with pytest.raises(RuntimeError, match=rf"cat\.sch.*{table} \({kind}\).*Nothing was changed"):
        _forced_connect(adapter, connection)

    assert _changes(executed) == []


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        ({"fail_on": "information_schema"}, "Could not check the table types"),
        ({"fail_on": "DESCRIBE", "information_schema": False}, "Could not check the table types"),
        ({"types": {"lineitem": "MANAGED"}}, r"orders \(type not reported\)"),
        ({"types": {"lineitem": "MANAGED"}, "information_schema": False}, r"orders \(type not reported\)"),
    ],
    ids=["lookup-fails", "describe-fails", "lookup-omits", "describe-omits"],
)
def test_forced_run_changes_nothing_when_a_table_type_is_unknown(adapter, fake, message):
    connection, executed = _connection(BENCHMARK_ROWS[:2], **fake)

    with pytest.raises(RuntimeError, match=message):
        _forced_connect(adapter, connection)

    assert _changes(executed) == []


def test_forced_run_resets_managed_tables_without_information_schema(adapter):
    connection, executed = _connection(BENCHMARK_ROWS, information_schema=False)

    _forced_connect(adapter, connection)

    assert _changes(executed) == [
        "TRUNCATE TABLE cat.sch.`orders`",
        "TRUNCATE TABLE cat.sch.`lineitem`",
        "TRUNCATE TABLE cat.sch.`benchbox_tuning_metadata`",
        "CREATE SCHEMA IF NOT EXISTS cat.sch",
    ]
    assert "DESCRIBE TABLE EXTENDED cat.sch.`orders`" in executed


def test_forced_external_run_never_empties_an_external_table(adapter):
    adapter.table_mode = "external"
    adapter.staging_root = "s3://bucket/data"
    types = {"orders": "EXTERNAL", "lineitem": "EXTERNAL", "benchbox_tuning_metadata": "MANAGED"}
    connection, executed = _connection(BENCHMARK_ROWS, types=types)

    _forced_connect(adapter, connection)

    assert _changes(executed) == [
        "TRUNCATE TABLE cat.sch.`benchbox_tuning_metadata`",
        "CREATE SCHEMA IF NOT EXISTS cat.sch",
    ]


def test_forced_external_run_changes_nothing_over_a_managed_benchmark_table(adapter):
    adapter.table_mode = "external"
    adapter.staging_root = "s3://bucket/data"
    types = {"orders": "MANAGED", "lineitem": "EXTERNAL", "benchbox_tuning_metadata": "MANAGED"}
    connection, executed = _connection(BENCHMARK_ROWS, types=types)

    with pytest.raises(RuntimeError, match=r"these are managed: orders\. Nothing was changed\. Drop them"):
        _forced_connect(adapter, connection)

    assert _changes(executed) == []


@pytest.mark.parametrize(("table", "kind"), [("benchbox_tuning_metadata", "EXTERNAL"), ("orders", "VIEW")])
def test_forced_external_run_refuses_what_it_cannot_keep_or_empty(adapter, table, kind):
    adapter.table_mode = "external"
    adapter.staging_root = "s3://bucket/data"
    types = {row[1]: "MANAGED" for row in BENCHMARK_ROWS} | {table: kind}
    connection, executed = _connection(BENCHMARK_ROWS, types=types)

    with pytest.raises(RuntimeError, match=rf"{table} \({kind}\)"):
        _forced_connect(adapter, connection)

    assert _changes(executed) == []


def test_reset_truncates_only_this_benchmarks_tables_and_never_drops(adapter):
    connection, executed = _connection(
        [
            ("sch", "orders", False),
            ("sch", "lineitem", False),
            ("sch", "invoices", False),
            ("sch", "benchbox_tuning_metadata", False),
            ("sch", "tmp", True),
        ]
    )
    with patch.object(adapter, "_create_admin_connection", return_value=connection):
        assert adapter.reset_database_in_place(catalog="cat", schema="sch") is True

    assert executed == [
        "SHOW TABLES IN cat.sch",
        TYPES_QUERY,
        "TRUNCATE TABLE cat.sch.`orders`",
        "TRUNCATE TABLE cat.sch.`lineitem`",
        *TuningMetadataManager(adapter).forget_tunings_statements(
            "cat.sch.`benchbox_tuning_metadata`", adapter._tables_to_reset(), {"invoices"}
        ),
    ]
    connection.close.assert_called_once()


def test_reset_raises_when_a_table_cannot_be_truncated(adapter):
    connection, executed = _connection([("sch", "orders", False)], fail_on="TRUNCATE")
    with patch.object(adapter, "_create_admin_connection", return_value=connection):
        with pytest.raises(RuntimeError, match="boom"):
            adapter.reset_database_in_place(catalog="cat", schema="sch")

    assert not any(sql.startswith("DROP") for sql in executed)


@pytest.mark.parametrize(
    ("tables", "fail_on"),
    [
        ([], "SHOW TABLES"),
        ([("sch", "orders", False), ("sch", "lineitem", False)], "`lineitem`"),
    ],
)
def test_remove_database_never_drops_after_reset_error(adapter, tables, fail_on):
    connection, executed = _connection(tables, fail_on=fail_on)
    adapter.drop_database = MagicMock()
    adapter.force_recreate = True

    with (
        patch.object(adapter, "_create_admin_connection", return_value=connection),
        pytest.raises(RuntimeError, match="Could not remove existing database: boom"),
    ):
        adapter._remove_database(False, "", catalog="cat", schema="sch")

    adapter.drop_database.assert_not_called()
    assert not any(sql.startswith("DROP") for sql in executed)


def test_remove_database_never_drops_after_reset_connection_error(adapter):
    adapter.drop_database = MagicMock()
    adapter.force_recreate = True

    with (
        patch.object(adapter, "_create_admin_connection", side_effect=RuntimeError("offline")),
        pytest.raises(RuntimeError, match="Could not remove existing database: offline"),
    ):
        adapter._remove_database(False, "", catalog="cat", schema="sch")

    adapter.drop_database.assert_not_called()


def test_handle_existing_database_preserves_known_absent_schema(adapter):
    adapter.check_database_exists = MagicMock(return_value=False)
    adapter.reset_database_in_place = MagicMock()
    adapter.drop_database = MagicMock()

    adapter.handle_existing_database(catalog="cat", schema="sch")

    adapter.reset_database_in_place.assert_not_called()
    adapter.drop_database.assert_not_called()


def test_if_not_exists_tables_are_replaced_only_after_reset(adapter):
    from benchbox.utils.dialect_utils import translate_ddl

    ddl = "CREATE TABLE IF NOT EXISTS flights (id INT)"

    def convert():
        return translate_ddl(ddl, "databricks", "standard", **adapter._schema_ddl_options(ddl))[0]

    assert "IF NOT EXISTS" in convert()

    adapter._schema_reset_in_place = True
    converted = convert()
    assert converted.startswith("CREATE OR REPLACE TABLE `flights`")
    assert "IF NOT EXISTS" not in converted


def test_reset_marks_schema_for_replacement(adapter):
    connection, _ = _connection([("sch", "orders", False)])
    with patch.object(adapter, "_create_admin_connection", return_value=connection):
        adapter.reset_database_in_place(catalog="cat", schema="sch")
    assert adapter._schema_reset_in_place is True
