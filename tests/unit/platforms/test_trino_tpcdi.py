from __future__ import annotations

import time
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import ETL_DIR
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.xml_client import SOURCE_PATH_METADATA
from benchbox.platforms.trino_tpcdi import TrinoTPCDIHooks, bind_named_parameters, sql_literal, value_text

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_the_visibility_session_is_a_new_connection_not_the_writer_or_its_cursor():
    writer = MagicMock(name="writer")
    opened = MagicMock(name="opened")
    adapter = MagicMock()
    adapter._connect_with_params.return_value = opened
    hooks = TrinoTPCDIHooks(adapter)

    session = hooks.visibility_session(writer)

    assert session.connection is opened
    assert session.connection is not writer
    writer.cursor.assert_not_called()
    adapter.new_stream_connection.assert_not_called()
    session.close()
    opened.close.assert_called_once_with()
    writer.close.assert_not_called()


def test_publication_replaces_dimensions_before_the_rows_that_point_at_them_and_appends_messages():
    hooks = TrinoTPCDIHooks(MagicMock())
    connection = MagicMock()
    connection.cursor.return_value.fetchall.return_value = [("id",)]
    swaps = {name: f"{name}__shadow" for name in ("DImessages", "FactWatches", "DimAccount", "DimCustomer")}

    hooks.publish(connection, swaps)

    statements = [call.args[0] for call in connection.cursor.return_value.execute.call_args_list]
    statements = [statement for statement in statements if not statement.startswith("SELECT snapshot_id")]
    statements = [statement for statement in statements if not statement.startswith("DESCRIBE")]
    assert [statement.split(" AS ")[0] for statement in statements[:4]] == [
        "MERGE INTO DimCustomer",
        "MERGE INTO DimAccount",
        "MERGE INTO FactWatches",
        "INSERT INTO DImessages SELECT * FROM DImessages__shadow",
    ]


def test_named_parameters_are_not_bound_inside_string_literals():
    assert bind_named_parameters(
        "SELECT ':id', :id, 'a''b' WHERE x = :name", {"id": 1, "name": "o'k"}, sql_literal, backslash_escapes=False
    ) == ("SELECT ':id', 1, 'a''b' WHERE x = 'o''k'")


def test_a_failed_external_load_keeps_nulls_apart_from_empty_strings_and_removes_its_files(tmp_path):
    adapter = MagicMock()
    adapter.source_catalog = "hive"
    hooks = TrinoTPCDIHooks(adapter)
    staged = []

    def execute(connection, sql, parameters=None):
        if sql.startswith("SELECT connector_name"):
            return MagicMock(fetchone=lambda: ["iceberg"])
        if sql.startswith("SELECT count(*)"):
            (path,) = tmp_path.glob("*/*/rows.parquet")
            staged.append(pq.read_table(path).column("c0").to_pylist())
            raise RuntimeError("server failure")
        return MagicMock()

    hooks.execute = execute
    table = pa.table({"A": pa.array(["x", None, ""])}).replace_schema_metadata(
        {SOURCE_PATH_METADATA: str(tmp_path / "CustomerMgmt.xml")}
    )

    with pytest.raises(RuntimeError, match="server failure"):
        hooks.load_arrow(None, "stage", table)

    assert staged == [["x", None, ""]]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("connector", "source_catalog", "expected"),
    [("memory", "hive", "Iceberg catalog"), ("iceberg", None, "source_catalog=<hive catalog>")],
)
def test_a_missing_load_setting_is_named_before_anything_is_created(connector, source_catalog, expected):
    adapter = MagicMock()
    adapter.source_catalog = source_catalog
    hooks = TrinoTPCDIHooks(adapter)
    statements = []

    def execute(connection, sql, parameters=None):
        statements.append(sql)
        return MagicMock(fetchone=lambda: [connector])

    hooks.execute = execute

    with pytest.raises(ValueError, match=expected):
        hooks.load_arrow(None, "stage", pa.table({"A": ["x"]}))

    assert all(statement.startswith("SELECT") for statement in statements)


@pytest.mark.parametrize("load", ["historical", "incremental"])
def test_the_52_week_window_stays_a_window_with_each_rows_offset_in_days(load):
    source = (ETL_DIR / load / "fact_market_history.sql").read_text(encoding="utf-8")

    staging = render_sql(source, profile_for("trino"))[0]

    assert (
        "RANGE BETWEEN COALESCE(DATE_DIFF('DAY', dm_date - INTERVAL '1' YEAR + INTERVAL '1' DAY, dm_date), 0) "
        "* INTERVAL '1' DAY PRECEDING AND CURRENT ROW"
    ) in staging
    assert "ROW_NUMBER" not in staging


def test_a_failed_publication_rolls_the_replaced_tables_back_in_reverse_order():
    hooks = TrinoTPCDIHooks(MagicMock())
    statements = []

    def execute(connection, sql, parameters=None):
        statements.append(sql)
        if sql.startswith("INSERT INTO DImessages"):
            raise RuntimeError("append failed")
        return MagicMock(fetchone=lambda: [len(statements)], fetchall=lambda: [("id",)])

    hooks.execute = execute
    swaps = {name: f"{name}__shadow" for name in ("DImessages", "FactWatches", "DimCustomer")}

    with pytest.raises(RuntimeError, match="append failed"):
        hooks.publish(None, swaps)

    assert statements[-2:] == [
        "ALTER TABLE FactWatches EXECUTE rollback_to_snapshot(snapshot_id => 4)",
        "ALTER TABLE DimCustomer EXECUTE rollback_to_snapshot(snapshot_id => 1)",
    ]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the platform cannot change the process time zone")
def test_a_spring_gap_wall_time_is_staged_unchanged_because_trino_timestamps_have_no_zone(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        assert value_text("2024-03-10 02:30:00", "TIMESTAMP") == "2024-03-10 02:30:00"
        source = (ETL_DIR / "ingest" / "finwire.sql").read_text(encoding="utf-8")
        rendered = " ".join(render_sql(source, profile_for("trino")))
    finally:
        monkeypatch.undo()
        time.tzset()
    assert "WITH TIME ZONE" not in rendered
