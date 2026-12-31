from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from threading import Event
from types import SimpleNamespace

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi import audit
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl import apply, staging
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.render import execute_sql, execute_statements
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import run_initialization
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter
from benchbox.sql_compat.rules.query_adapter.clickhouse_local_tpcdi_rewrites import TPCDI_PROFILE

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


@pytest.fixture
def warehouse(tmp_path):
    pytest.importorskip("chdb")
    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "db"))
    connection = adapter.create_connection()
    runtime = TPCDIRuntime(TPCDI_PROFILE, adapter.tpcdi_hooks(), visibility_active=True)
    runtime.hooks.prepare_session(connection)
    yield adapter, connection, runtime
    connection.close()


def test_profile_is_registered_under_the_adapter_platform_key():
    assert profile_for("clickhouse-local", "sql") is TPCDI_PROFILE
    assert TPCDI_PROFILE.dialect == "clickhouse"


def test_initialization_creates_lowercase_wide_typed_tables(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)

    columns = dict(
        connection.execute(
            "SELECT name, type FROM system.columns WHERE database = currentDatabase() AND table = 'dimtime'"
        ).fetchall()
    )

    assert columns["timevalue"] == "Time"
    assert (
        dict(
            connection.execute(
                "SELECT name, type FROM system.columns WHERE database = currentDatabase() AND table = 'dimdate'"
            ).fetchall()
        )["datevalue"]
        == "Date32"
    )
    assert connection.execute("EXISTS TABLE DimDate").fetchone()[0] == 0


@pytest.mark.parametrize(("stored", "expected"), [(None, "decimal"), ("Float64", "float")])
def test_money_is_labelled_from_the_lowercase_tables(warehouse, tmp_path, stored, expected):
    adapter, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    if stored:
        connection.execute(f"ALTER TABLE factcashbalances MODIFY COLUMN cash {stored}")

    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)

    assert benchmark._sql_warehouse_money_type(adapter, runtime, connection) == expected


def test_pre_epoch_dates_survive_the_warehouse_columns(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)

    execute_sql(
        connection,
        "INSERT INTO DimCompany (SK_CompanyID, CompanyID, Status, Name, Industry, SPrating, isLowGrade, CEO, "
        "AddressLine1, AddressLine2, PostalCode, City, StateProv, Country, Description, FoundingDate, IsCurrent, "
        "BatchID, EffectiveDate, EndDate) VALUES (1, 1, 'ACTV', 'n', 'i', NULL, NULL, 'c', 'a', NULL, 'p', 'c', 's', "
        "'US', 'd', DATE '1800-01-01', TRUE, 1, DATE '1950-01-01', DATE '9999-12-31')",
        runtime,
    )

    assert connection.execute("SELECT foundingdate, enddate FROM dimcompany").fetchall() == [
        (date(1800, 1, 1), date(9999, 12, 31))
    ]


def test_delimited_files_keep_quotes_and_surrounding_whitespace(warehouse, tmp_path):
    _, connection, runtime = warehouse
    path = tmp_path / "StatusType.txt"
    path.write_text('"A| "quoted, name |\n', encoding="utf-8")
    run_initialization(connection, runtime=runtime)
    step = staging.STEPS_BY_NAME["status_type"]

    staging.run_step(
        runtime.hooks.writer_session(connection), step, runtime, {step.parameter: str(path)}, table_exists=True
    )

    assert connection.execute("SELECT st_id, st_name FROM statustype").fetchall() == [('"A', ' "quoted, name ')]


def test_quoted_audit_fields_preserve_embedded_commas(warehouse, tmp_path):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    path = tmp_path / "Batch1_audit.csv"
    path.write_text('DataSet,BatchID,Date,Attribute,Value,DValue\n"Trade",1,2017-07-08,"rows, total",5,1.25\n')
    staging.execute_with_files(connection, runtime, "audit_load", audit.AUDIT_SQL["load_audit"], {"paths": [path]})
    assert connection.execute("SELECT dataset, attribute, value FROM audit").fetchall() == [("Trade", "rows, total", 5)]


@pytest.mark.parametrize("setting,value", [("join_use_nulls", 0), ("session_timezone", "America/New_York")])
def test_conflicting_session_tuning_is_refused(warehouse, monkeypatch, setting, value):
    adapter, connection, runtime = warehouse
    config = SimpleNamespace(platform_optimizations=SimpleNamespace(clickhouse_settings={setting: value}))
    monkeypatch.setattr(adapter, "user_tuning_configuration", lambda: config)
    with pytest.raises(RunRefusedError, match=setting):
        runtime.hooks.prepare_session(connection)


def test_failed_shadow_does_not_publish_messages(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    writer = runtime.hooks.writer_session(connection)
    insert = "INSERT INTO DImessages VALUES (CURRENT_TIMESTAMP, 2, 'Prospect', 'Source rows', 'Status', '1')"
    with pytest.raises(Exception, match="missing_table"):
        apply.shadow_swap(writer, insert + "; INSERT INTO StatusType SELECT * FROM missing_table", runtime, {})
    assert connection.execute("SELECT count(*) FROM dimessages WHERE batchid = 2").fetchone()[0] == 0
    apply.shadow_swap(writer, insert, runtime, {})
    assert connection.execute("SELECT DISTINCT batchid FROM dimessages ORDER BY batchid").fetchall() == [(0,), (2,)]


def test_finwire_rows_load_with_their_timestamps(warehouse, tmp_path):
    _, connection, runtime = warehouse
    (tmp_path / "FINWIRE2017Q1").write_text("20170102-030405CMPfirst\n", encoding="utf-8")
    run_initialization(connection, runtime=runtime)
    step = staging.STEPS_BY_NAME["finwire"]

    staging.run_step(
        runtime.hooks.writer_session(connection),
        step,
        runtime,
        {step.parameter: str(tmp_path / step.source)},
        table_exists=True,
    )

    assert connection.execute("SELECT rectype, recdate, value, rects FROM finwire").fetchall() == [
        ("CMP", date(2017, 1, 2), "first", datetime(2017, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    ]


def test_bound_parameters_use_typed_placeholders(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    execute_sql(
        connection,
        "INSERT INTO DImessages (BatchID, MessageSource, MessageText, MessageType) "
        "VALUES ($batch_id, 'src', 'text', 'Status')",
        runtime,
        {"batch_id": 4},
    )

    assert connection.execute("SELECT max(batchid) FROM dimessages").fetchone()[0] == 4


def test_shadow_publish_swaps_tables_and_drops_the_clone(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    hooks = runtime.hooks
    execute_sql(connection, "INSERT INTO StatusType VALUES ('A', 'old')", runtime)

    hooks.clone_table(connection, "StatusType", "StatusType__shadow")
    connection.execute("ALTER TABLE StatusType__shadow UPDATE st_name = 'new' WHERE 1")
    assert connection.execute("SELECT st_name FROM statustype").fetchall() == [("old",)]
    hooks.publish(connection, {"StatusType": "StatusType__shadow"})

    assert connection.execute("SELECT st_name FROM statustype").fetchall() == [("new",)]
    assert connection.execute("EXISTS TABLE StatusType__shadow").fetchone()[0] == 0


def test_a_failed_message_append_undoes_the_exchange(warehouse, monkeypatch):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    hooks = runtime.hooks
    execute_sql(connection, "INSERT INTO StatusType VALUES ('A', 'old')", runtime)
    hooks.clone_table(connection, "StatusType", "StatusType__shadow")
    hooks.clone_table(connection, "DImessages", "DImessages__shadow")
    connection.execute("ALTER TABLE StatusType__shadow UPDATE st_name = 'new' WHERE 1")
    messages = connection.execute("SELECT count(*) FROM dimessages").fetchall()
    execute = connection.execute

    def fail_the_append(sql, *args, **kwargs):
        if sql.startswith("INSERT INTO dimessages SELECT"):
            raise RuntimeError("injected message failure")
        return execute(sql, *args, **kwargs)

    monkeypatch.setattr(connection, "execute", fail_the_append)
    with pytest.raises(RuntimeError, match="injected"):
        hooks.publish(connection, {"StatusType": "StatusType__shadow", "DImessages": "DImessages__shadow"})

    assert execute("SELECT st_name FROM statustype").fetchall() == [("old",)]
    assert execute("SELECT count(*) FROM dimessages").fetchall() == messages


def test_a_visibility_statement_holds_back_the_next_publication(warehouse, monkeypatch):
    _, connection, runtime = warehouse
    hooks = runtime.hooks
    for table in ("fact", "dim", "dim__shadow"):
        connection.execute(f"CREATE TABLE {table} (b Int64) ENGINE = MergeTree ORDER BY tuple()")
    connection.execute("INSERT INTO fact VALUES (1)")
    connection.execute("INSERT INTO dim VALUES (1)")
    connection.execute("INSERT INTO dim__shadow VALUES (1), (2)")
    visible = hooks.visibility_session(connection)
    query = (
        "SELECT 'joined' AS k, toInt64(count()) AS n FROM fact f INNER JOIN dim d ON f.b = d.b "
        "UNION ALL SELECT 'slow', toInt64((SELECT sleep(3))) "
        "UNION ALL SELECT 'plain', toInt64(count()) FROM fact"
    )
    started = Event()
    execute = visible.client.execute

    def signal_then_execute(sql, *args):
        started.set()
        return execute(sql, *args)

    monkeypatch.setattr(visible.client, "execute", signal_then_execute)
    with ThreadPoolExecutor(1) as executor:
        reader = executor.submit(lambda: dict(hooks.execute(visible, query).fetchall()))
        assert started.wait(5)
        Event().wait(1)
        hooks.publish(connection, {"dim": "dim__shadow"})
        connection.execute("INSERT INTO fact VALUES (2)")
        rows = reader.result(timeout=10)

    assert rows["plain"] == rows["joined"] == 1
    visible.close()


@pytest.mark.parametrize("name", ["visibility_1", "visibility_2"])
def test_visibility_uses_one_fractional_time_per_statement(warehouse, name):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    for statement in load_appendix_sql(name, profile=runtime.profile).statements():
        assert "now64(6)" in statement.lower()
        runtime.hooks.execute(connection, statement)
    assert connection.execute(
        "SELECT uniqExact(messagedateandtime) FROM dimessages WHERE messagetype LIKE 'Visibility_%'"
    ).fetchone() == (1,)


def test_visibility_audit_detects_decrease_within_a_second(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    connection.execute(
        "INSERT INTO dimessages VALUES "
        "('2026-01-01 00:00:00.100001', 1, 'DimAccount', 'Row count', 'Visibility_1', '2'),"
        "('2026-01-01 00:00:00.100002', 1, 'DimAccount', 'Row count', 'Visibility_2', '1')"
    )
    for statement in load_appendix_sql("audit", profile=runtime.profile).statements():
        rows = runtime.hooks.execute(connection, statement).fetchall()
    assert any(row[0] == "Data visibility row counts: DimAccount" and row[2] == "Row count decreased" for row in rows)


def test_visibility_session_reads_only_committed_state_until_the_swap(warehouse):
    _, connection, runtime = warehouse
    hooks = runtime.hooks
    run_initialization(connection, runtime=runtime)
    execute_sql(connection, "INSERT INTO StatusType VALUES ('A', 'old')", runtime)
    reader = hooks.visibility_session(connection)
    try:
        hooks.clone_table(connection, "StatusType", "StatusType__shadow")
        connection.execute("INSERT INTO StatusType__shadow VALUES ('B', 'added')")
        before = hooks.execute(reader, "SELECT st_id FROM statustype ORDER BY st_id").fetchall()
        hooks.publish(connection, {"StatusType": "StatusType__shadow"})
        after = hooks.execute(reader, "SELECT st_id FROM statustype ORDER BY st_id").fetchall()
    finally:
        reader.close()

    assert (before, after) == ([("A",)], [("A",), ("B",)])


def test_client_side_xml_rows_load_as_text(warehouse):
    pa = pytest.importorskip("pyarrow")
    _, connection, runtime = warehouse

    runtime.hooks.load_arrow(connection, "tpcdi_src_xml", pa.table({"customerid": ["7", None]}))

    assert connection.execute("SELECT customerid FROM tpcdi_src_xml ORDER BY customerid").fetchall() == [
        ("7",),
        (None,),
    ]


@pytest.mark.parametrize(
    ("steps", "batch"), [(HISTORICAL_STEPS, 1), (INCREMENTAL_STEPS, 2)], ids=["historical", "update"]
)
def test_trade_alerts_preserve_cents_and_both_violations(warehouse, steps, batch):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    connection.execute(
        "CREATE TABLE traderaw (t_id Int64, batchid Int32, commission Decimal(10,2), fee Nullable(Decimal(10,2)), "
        "tradeprice Decimal(8,2), quantity Int32) ENGINE = Memory"
    )
    connection.execute(
        f"INSERT INTO traderaw VALUES (1, {batch}, 44615.20, 500.00, 1, 1), (2, {batch}, 1.01, NULL, 1, 1)"
    )
    step = next(step for step in steps if step.name == "dim_trade")
    statements = staging.render_step(step, runtime.profile)
    execute_statements(connection, statements[:1], runtime, {"batch_id": batch})
    assert connection.execute(
        "SELECT batchid, messagedata FROM dimessages "
        "WHERE messagesource = 'DimTrade' AND messagetype = 'Alert' ORDER BY messagedata"
    ).fetchall() == [
        (batch, "T_ID = 1, T_CHRG = 500.00"),
        (batch, "T_ID = 1, T_COMM = 44615.20"),
        (batch, "T_ID = 2, T_COMM = 1.01"),
    ]


def test_exported_tables_keep_exact_decimals(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    execute_sql(connection, "INSERT INTO TaxRate VALUES ('T1', 'name', CAST(0.12345 AS DECIMAL(6, 5)))", runtime)

    exported = runtime.hooks.export_arrow(connection, "TaxRate")

    assert exported.column("tx_rate").to_pylist() == [Decimal("0.12345")]


def test_exported_timestamps_carry_no_time_zone(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    execute_sql(
        connection,
        "INSERT INTO FinWire VALUES ('CMP', DATE '1967-01-02', 'v', TIMESTAMP '1967-01-02 03:04:05')",
        runtime,
    )

    exported = runtime.hooks.export_arrow(connection, "FinWire")

    assert exported.column("rects").to_pylist() == [datetime(1967, 1, 2, 3, 4, 5)]


def test_harness_settings_are_the_only_session_settings(warehouse):
    adapter, connection, runtime = warehouse
    assert dict(runtime.hooks.harness_settings()) == {"session_timezone": "UTC", "join_use_nulls": 1}
    assert connection.execute("SELECT getSetting('join_use_nulls'), getSetting('session_timezone')").fetchall() == [
        (1, "UTC")
    ]


def test_nonexistent_local_times_keep_their_wall_clock(warehouse):
    _, connection, _ = warehouse
    assert connection.execute("SELECT toString(parseDateTime64('20170312-023000', '%Y%m%d-%H%i%S'))").fetchall() == [
        ("2017-03-12 02:30:00.000000",)
    ]


def test_row_counts_resolve_spec_spelled_table_names(warehouse):
    adapter, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    execute_sql(connection, "INSERT INTO StatusType VALUES ('A', 'x')", runtime)

    assert adapter.get_table_row_count(connection, "StatusType") == 1


def test_a_published_table_keeps_the_definition_of_the_table_it_replaces(warehouse):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    hooks = runtime.hooks
    declared = connection.execute("DESCRIBE statustype").fetchall()
    hooks.execute(connection, "CREATE TABLE StatusType__shadow AS SELECT toNullable('A') AS st_id, 'new' AS st_name")

    hooks.publish(connection, {"StatusType": "statustype__shadow"})

    assert connection.execute("DESCRIBE statustype").fetchall() == declared
    assert connection.execute("SELECT st_id, st_name FROM statustype").fetchall() == [("A", "new")]
    assert connection.execute("SHOW TABLES LIKE 'statustype\\\\_\\\\_%'").fetchall() == []


@pytest.mark.parametrize("setting", ["insert_null_as_default", "cast_keep_nullable"])
def test_publication_refuses_a_null_in_a_column_declared_not_null(warehouse, setting):
    _, connection, runtime = warehouse
    run_initialization(connection, runtime=runtime)
    hooks = runtime.hooks
    execute_sql(connection, "INSERT INTO StatusType VALUES ('A', 'old')", runtime)
    hooks.execute(
        connection,
        "CREATE TABLE StatusType__shadow AS SELECT toNullable('A') AS st_id, CAST(NULL AS Nullable(String)) AS st_name",
    )
    connection.execute(f"SET {setting} = 1")

    with pytest.raises(Exception, match="NULL"):
        hooks.publish(connection, {"StatusType": "statustype__shadow"})

    assert connection.execute("SELECT st_name FROM statustype").fetchall() == [("old",)]
    assert connection.execute("EXISTS TABLE statustype__shadow__declared").fetchone()[0] == 0


def declare_tax_rate(connection):
    connection.execute("DROP TABLE taxrate")
    connection.execute(
        "CREATE TABLE taxrate (tx_id Decimal(8, 2), tx_name Nullable(Decimal(10, 2)), tx_rate Decimal(6, 5)) "
        "ENGINE = ReplacingMergeTree ORDER BY tx_id"
    )
    connection.execute("INSERT INTO taxrate VALUES (1, NULL, 0.1), (2, 3, 0.2)")
    return connection.execute("SHOW CREATE TABLE taxrate").fetchall()


def tax_rate_state(connection):
    return (
        connection.execute("SHOW CREATE TABLE taxrate").fetchall(),
        connection.execute("SELECT toString(tx_id), toString(tx_rate) FROM taxrate ORDER BY tx_id").fetchall(),
        connection.execute("SHOW TABLES ILIKE '%taxrate_%'").fetchall(),
    )


def update_tax_rate(connection, runtime, sql):
    apply.run(connection, sql, apply.render_sql(sql, runtime.profile), runtime, {})


@pytest.mark.parametrize("visibility_active", [True, False], ids=["shadow", "direct"])
def test_an_update_keeps_the_declared_definition(warehouse, visibility_active):
    _, connection, runtime = warehouse
    runtime = replace(runtime, visibility_active=visibility_active)
    run_initialization(connection, runtime=runtime)
    declared = declare_tax_rate(connection)
    scratch = "TaxRate__shadow__rebuilt" if visibility_active else "taxrate__rebuilt"
    connection.execute(f"CREATE TABLE {scratch} (leftover String) ENGINE = MergeTree ORDER BY tuple()")

    update_tax_rate(connection, runtime, "UPDATE TaxRate SET TX_RATE = 0.5 WHERE TX_ID = 1")

    assert tax_rate_state(connection) == (declared, [("1", "0.5"), ("2", "0.2")], [])


@pytest.mark.parametrize("visibility_active", [True, False], ids=["shadow", "direct"])
def test_an_update_that_breaks_a_constraint_leaves_the_table_unchanged(warehouse, visibility_active):
    _, connection, runtime = warehouse
    runtime = replace(runtime, visibility_active=visibility_active)
    run_initialization(connection, runtime=runtime)
    declare_tax_rate(connection)
    before = tax_rate_state(connection)

    with pytest.raises(Exception, match="NULL"):
        update_tax_rate(connection, runtime, "UPDATE TaxRate SET TX_RATE = NULL WHERE TX_ID = 1")

    assert tax_rate_state(connection)[:2] == before[:2]
    if visibility_active:
        assert tax_rate_state(connection)[2] == []
    runtime.hooks.drop_table(connection, "taxrate")
    assert connection.execute("SHOW TABLES ILIKE '%taxrate%'").fetchall() == []


@pytest.mark.parametrize("platform", ["clickhouse-local", "clickhouse-server"])
def test_the_rebuild_is_written_after_retargeting_to_the_shadow_table(warehouse, platform):
    _, _, runtime = warehouse
    runtime = replace(runtime, profile=profile_for(platform))

    _, statements = apply.shadow_statements("UPDATE TaxRate SET TX_RATE = 0.5 WHERE TX_ID = 1", runtime)

    assert statements[1] == "CREATE TABLE TaxRate__shadow__rebuilt AS TaxRate__shadow"
    assert statements[3] == "EXCHANGE TABLES TaxRate__shadow AND TaxRate__shadow__rebuilt"


def test_a_statement_that_only_mentions_the_scratch_suffix_is_prepared_as_usual(warehouse):
    _, connection, runtime = warehouse

    runtime.hooks.execute(connection, "CREATE TABLE Example (Value String DEFAULT '__rebuilt')")

    assert connection.execute("EXISTS TABLE example").fetchone()[0] == 1
    definition = connection.execute("SHOW CREATE TABLE example").fetchone()[0]
    assert "ENGINE = MergeTree" in definition and "`value`" in definition
