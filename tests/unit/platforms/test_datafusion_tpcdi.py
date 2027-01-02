from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import date, datetime
from decimal import Decimal
from threading import Event
from unittest.mock import Mock

import pytest

from benchbox.core.tpcdi import audit
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.etl import apply, staging
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.render import execute_sql, render_sql
from benchbox.core.tpcdi.etl.staging import ETL_DIR
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import run_initialization
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.core.tuning.applied_ledger import NOT_APPLICABLE
from benchbox.platforms.base.runtime_metadata import build_default_normalized_result_metadata
from benchbox.platforms.base.tuning_trust import read_back_applied_ledger
from benchbox.platforms.datafusion import (
    DECIMAL_LITERALS_SETTING,
    PLAIN_STRING_TYPES_SETTING,
    DataFusionAdapter,
    DataFusionConnectionCompat,
)
from benchbox.sql_compat.rules.query_adapter.datafusion_tpcdi_rewrites import TPCDI_PROFILE

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def _callers_session(decimal_literals: str = "false") -> DataFusionConnectionCompat:
    datafusion = pytest.importorskip("datafusion")
    config = datafusion.SessionConfig().with_target_partitions(1).set(PLAIN_STRING_TYPES_SETTING, "false")
    config = config.set(DECIMAL_LITERALS_SETTING, decimal_literals)
    return DataFusionConnectionCompat(datafusion.SessionContext(config), config)


@pytest.fixture
def warehouse():
    connection = _callers_session()
    runtime = TPCDIRuntime(TPCDI_PROFILE, DataFusionAdapter().tpcdi_hooks(), visibility_active=True)
    TPCDISchemaManager().create_schema(connection, runtime.dialect)
    return connection, runtime


def test_incremental_trade_reader_preserves_cdc_and_typed_nullable_fields(warehouse, tmp_path):
    connection, runtime = warehouse
    step = next(step for step in INCREMENTAL_INGEST_STEPS if step.name == "trade")
    path = tmp_path / "Batch2" / "Trade.txt"
    path.parent.mkdir()
    path.write_text('I|42|7|2017-07-08 01:00:00|SBMT|TMB|1|AAA|10|4.06|100|"exec|4.00|||\n', encoding="utf-8")

    result = staging.run_step(connection, step, runtime, {step.parameter: str(path), "batch_id": 2}, table_exists=False)

    assert result.rows == 1
    assert connection.execute(
        "SELECT cdc_dsn, t_id, t_dts, t_is_cash, executedby, tradeprice, commission, batchid FROM TradeRaw"
    ).fetchall() == [(42, 7, datetime(2017, 7, 8, 1), 1, '"exec', Decimal("4.00"), None, 2)]
    assert not connection.table_exist("tpcdi_src_incremental_ingest_trade")


def test_time_staging_accepts_textual_and_numeric_flags(warehouse, tmp_path):
    connection, runtime = warehouse
    path = tmp_path / "Time.txt"
    path.write_text(
        "0|00:00:00|0|00|0|00:00|0|00:00:00|false|1\n1|00:00:01|0|00|0|00:00|1|00:00:01|true|0\n",
        encoding="utf-8",
    )
    step = staging.STEPS_BY_NAME["dim_time"]

    staging.run_step(connection, step, runtime, {step.parameter: str(path)}, table_exists=True)

    assert connection.execute("SELECT MarketHoursFlag, OfficeHoursFlag FROM DimTime ORDER BY SK_TimeID").fetchall() == [
        (False, True),
        (True, False),
    ]


def test_finwire_reads_the_expanded_quarter_files(warehouse, tmp_path):
    connection, runtime = warehouse
    for quarter, row in ((1, "20170101-010203CMPfirst"), (2, "20170401-040506SECsecond")):
        (tmp_path / f"FINWIRE2017Q{quarter}").write_text(row + "\n", encoding="utf-8")
    (tmp_path / "FINWIRE2017Q1_audit.csv").write_text("not a FINWIRE row", encoding="utf-8")
    step = staging.STEPS_BY_NAME["finwire"]

    result = staging.run_step(
        connection, step, runtime, {step.parameter: str(tmp_path / step.source)}, table_exists=True
    )

    assert result.rows == 2
    assert connection.execute("SELECT rectype, recdate, value, rects FROM FinWire ORDER BY recdate").fetchall() == [
        ("CMP", date(2017, 1, 1), "first", datetime(2017, 1, 1, 1, 2, 3)),
        ("SEC", date(2017, 4, 1), "second", datetime(2017, 4, 1, 4, 5, 6)),
    ]


def test_xml_source_runs_the_canonical_projection_without_an_extension(warehouse, tmp_path):
    connection, runtime = warehouse
    path = tmp_path / "CustomerMgmt.xml"
    path.write_text(
        '<TPCDI:Actions xmlns:TPCDI="urn:x">'
        '<TPCDI:Action ActionType="NEW" ActionTS="2020-01-02T03:04:05">'
        '<Customer C_ID="7" C_DOB="1980-02-03"><Name><C_L_NAME>Doe</C_L_NAME><C_M_NAME/></Name>'
        '<Account CA_ID="5"><CA_B_ID>9</CA_B_ID></Account></Customer>'
        "</TPCDI:Action></TPCDI:Actions>",
        encoding="utf-8",
    )
    step = staging.STEPS_BY_NAME["customer_mgmt"]

    staging.run_step(connection, step, runtime, {step.parameter: str(path)}, table_exists=False)

    assert connection.execute(
        "SELECT customerid, accountid, brokerid, lastname, middleinitial, dob, update_ts FROM CustomerMgmtRaw"
    ).fetchall() == [(7, 5, 9, "Doe", None, date(1980, 2, 3), datetime(2020, 1, 2, 3, 4, 5))]
    assert not connection.table_exist("tpcdi_src_ingest_customer_mgmt")


def test_audit_csv_and_bound_correction_store_the_expected_values(warehouse, tmp_path):
    connection, runtime = warehouse
    paths = [tmp_path / f"Batch{i}_audit.csv" for i in (1, 2)]
    for batch, path in enumerate(paths, 1):
        path.write_text(
            f"DataSet,BatchID,Date,Attribute,Value,DValue\nTrade,{batch},2017-07-08,rows,{batch},1.25\n",
            encoding="utf-8",
        )
    staging.execute_with_files(connection, runtime, "audit_load", audit.AUDIT_SQL["load_audit"], {"paths": paths})

    execute_sql(
        connection,
        audit.AUDIT_SQL["correct_value"],
        runtime,
        {"value": 19, "data_set": "Trade", "batch": 2, "attribute": "rows"},
    )

    assert connection.execute("SELECT BatchID, Value, DValue FROM Audit ORDER BY BatchID").fetchall() == [
        (1, 1, Decimal("1.25000")),
        (2, 19, Decimal("1.25000")),
    ]


def test_shadow_messages_publish_only_on_success_and_preserve_concurrent_samples(warehouse):
    connection, runtime = warehouse
    insert = "INSERT INTO DImessages VALUES (CURRENT_TIMESTAMP, 2, 'Prospect', 'Source rows', 'Status', '1')"
    with pytest.raises(Exception, match="missing_table"):
        apply.shadow_swap(connection, insert + "; INSERT INTO StatusType SELECT * FROM missing_table", runtime, {})
    assert connection.execute("SELECT count(*) FROM DImessages").fetchone()[0] == 0
    runtime.hooks.clone_table(connection, "DImessages", "DImessages__shadow")
    connection.execute("INSERT INTO DImessages VALUES (CURRENT_TIMESTAMP, 1, 'Trade', 'rows', 'Visibility_2', '1')")
    connection.execute(insert.replace("DImessages", "DImessages__shadow"))
    runtime.hooks.publish(connection, {"DImessages": "DImessages__shadow"})
    assert connection.execute("SELECT BatchID FROM DImessages ORDER BY BatchID").fetchall() == [(1,), (2,)]


def test_failed_shadows_preserve_rows_even_when_an_insert_precedes_a_rebuild(warehouse):
    connection, runtime = warehouse
    connection.execute("INSERT INTO FactWatches VALUES (1, 2, 3, NULL, 1)")
    sql = (
        "INSERT INTO FactWatches VALUES (8, 9, 10, NULL, 1); "
        "UPDATE FactWatches SET BatchID = $batch_id WHERE SK_CustomerID IN (SELECT 1); "
        "INSERT INTO FactWatches SELECT * FROM missing_table"
    )

    with pytest.raises(Exception, match="missing_table"):
        apply.shadow_swap(connection, sql, runtime, {"batch_id": 2})

    assert connection.execute("SELECT SK_CustomerID, BatchID FROM FactWatches").fetchall() == [(1, 1)]
    assert not connection.table_exist("factwatches__shadow")
    apply.shadow_swap(connection, sql.rsplit(";", 1)[0], runtime, {"batch_id": 2})
    assert connection.execute("SELECT SK_CustomerID, BatchID FROM FactWatches ORDER BY 1").fetchall() == [
        (1, 2),
        (8, 1),
    ]


def test_a_table_whose_inserts_differ_in_nullability_can_be_shadow_swapped_again(warehouse):
    connection, runtime = warehouse
    connection.execute("INSERT INTO FactWatches VALUES (1, 2, 3, NULL, 1)")
    apply.shadow_swap(connection, "INSERT INTO FactWatches SELECT 4, 5, 6, 7, 1", runtime, {})
    apply.shadow_swap(connection, "UPDATE FactWatches SET BatchID = $batch_id", runtime, {"batch_id": 3})
    assert connection.execute("SELECT SK_CustomerID, BatchID FROM FactWatches ORDER BY 1").fetchall() == [
        (1, 3),
        (4, 3),
    ]


def test_another_session_reads_and_writes_while_a_publication_is_in_progress(warehouse, monkeypatch):
    from datafusion.catalog import Schema

    connection, runtime = warehouse
    hooks = runtime.hooks
    visible = hooks.visibility_session(connection)
    connection.execute("INSERT INTO FactWatches VALUES (1, 2, 3, NULL, 1)")
    connection.execute("INSERT INTO Audit VALUES ('Watches', 1, DATE '2017-01-01', 'Rows', 1, NULL)")
    query = "SELECT FactWatches.BatchID, Audit.BatchID FROM FactWatches CROSS JOIN Audit"
    register_table = Schema.register_table
    reads = []

    def read_then_register(schema, name, table):
        if not reads:
            visible.execute("INSERT INTO DImessages VALUES (CURRENT_TIMESTAMP, 1, 'reader', 'kept', 'PCR', '1')")
        reads.append(visible.execute(query).fetchall())
        register_table(schema, name, table)

    monkeypatch.setattr(Schema, "register_table", read_then_register)
    sql = "UPDATE FactWatches SET BatchID = $batch_id; UPDATE Audit SET BatchID = $batch_id"
    apply.shadow_swap(connection, sql, runtime, {"batch_id": 2})

    assert reads and all(rows == [(1, 1)] for rows in reads)
    assert hooks.execute(visible, query).fetchall() == [(2, 2)]
    assert connection.execute("SELECT MessageText FROM DImessages").fetchall() == [("kept",)]
    visible.close()


def test_a_visibility_statement_holds_back_the_next_publication(warehouse, monkeypatch):
    connection, runtime = warehouse
    hooks = runtime.hooks
    visible = hooks.visibility_session(connection)
    connection.execute("INSERT INTO FactWatches VALUES (1, 2, 3, NULL, 1)")
    connection.execute("INSERT INTO Audit VALUES ('Watches', 1, DATE '2017-01-01', 'Rows', 1, NULL)")
    query = (
        "SELECT (SELECT count(*) FROM FactWatches) AS plain, "
        "(SELECT count(*) FROM FactWatches f JOIN Audit a ON f.BatchID = a.BatchID) AS joined"
    )
    planned = Event()
    release = Event()
    lazy_sql = visible._lazy_sql

    def plan_then_wait(sql, parameters=None):
        frame = lazy_sql(sql, parameters)
        planned.set()
        assert release.wait(5)
        return frame

    monkeypatch.setattr(visible, "_lazy_sql", plan_then_wait)

    def advance():
        apply.shadow_swap(connection, "UPDATE Audit SET BatchID = $batch_id", runtime, {"batch_id": 2})
        connection.execute("INSERT INTO FactWatches VALUES (4, 5, 6, NULL, 2)")

    with ThreadPoolExecutor(2) as executor:
        reader = executor.submit(lambda: hooks.execute(visible, query).fetchall())
        assert planned.wait(5)
        writer = executor.submit(advance)
        with pytest.raises(FutureTimeoutError):
            writer.result(timeout=1)
        release.set()
        assert reader.result(timeout=5) == [(1, 1)]
        writer.result(timeout=5)
    visible.close()


def test_the_visibility_session_draws_on_the_writers_memory_pool():
    datafusion = pytest.importorskip("datafusion")
    config = datafusion.SessionConfig().with_target_partitions(1)
    runtime = datafusion.RuntimeEnvBuilder().with_greedy_memory_pool(30_000_000).with_disk_manager_disabled()
    writer = DataFusionConnectionCompat(datafusion.SessionContext(config, runtime), config, runtime)
    visible = DataFusionAdapter().tpcdi_hooks().visibility_session(writer)
    query = "SELECT value FROM generate_series(1, 1500000) ORDER BY value DESC"
    held = writer.sql(query).execute_stream()
    assert next(iter(held))

    with pytest.raises(Exception, match="Resources exhausted"):
        visible.sql(query).collect()
    visible.close()


def test_a_failed_message_append_undoes_the_publication(warehouse, monkeypatch):
    connection, runtime = warehouse
    connection.execute("INSERT INTO FactWatches VALUES (1, 2, 3, NULL, 1)")
    execute = connection.execute

    def fail_the_append(sql, parameters=None):
        if sql.startswith("INSERT INTO dimessages SELECT"):
            raise RuntimeError("injected message failure")
        return execute(sql, parameters)

    monkeypatch.setattr(connection, "execute", fail_the_append)
    sql = (
        "UPDATE FactWatches SET BatchID = $batch_id; "
        "INSERT INTO DImessages VALUES (CURRENT_TIMESTAMP, 2, 'Trade', 'rows', 'Alert', '1')"
    )
    with pytest.raises(RuntimeError, match="injected"):
        apply.shadow_swap(connection, sql, runtime, {"batch_id": 2})

    assert execute("SELECT BatchID FROM FactWatches").fetchall() == [(1,)]
    assert execute("SELECT count(*) FROM DImessages").fetchall() == [(0,)]
    assert not connection.table_exist("factwatches__shadow")
    assert not connection.table_exist("dimessages__shadow")


@pytest.mark.parametrize("directory", ["historical", "incremental"])
def test_registered_profile_renders_market_history_with_exact_decimal_arithmetic(directory):
    sql = (ETL_DIR / directory / "fact_market_history.sql").read_text(encoding="utf-8")
    profile = profile_for("datafusion", "sql")
    assert profile is TPCDI_PROFILE
    rendered = "\n".join(render_sql(sql, profile)).upper()
    assert "INT128" not in rendered
    assert "DOUBLE PRECISION" not in rendered
    assert "FLOAT" not in rendered


def test_the_commented_phase_complete_insert_has_run_when_execute_returns(warehouse):
    connection, runtime = warehouse
    insert = load_appendix_sql("validation", profile=TPCDI_PROFILE).statements()[1]
    assert not insert.upper().startswith("INSERT")
    runtime.hooks.execute(connection, insert)
    assert connection.execute("SELECT MessageType, MessageText FROM DImessages").fetchall() == [
        ("PCR", "Batch Complete")
    ]


def test_every_rendered_appendix_insert_is_classified_as_eager():
    statements = [
        statement
        for name in ("audit", "validation", "visibility_1", "visibility_2")
        for statement in load_appendix_sql(name, profile=TPCDI_PROFILE).statements()
        if "INSERT INTO" in statement.upper()
    ]
    assert statements
    assert all(DataFusionConnectionCompat._requires_eager_execution(statement) for statement in statements)


def test_the_registered_profile_records_the_decorrelation_it_applied_to_the_appendix():
    appendix = load_appendix_sql("audit", profile=TPCDI_PROFILE)
    assert appendix.modifications == TPCDI_PROFILE.appendix_modifications
    assert "aggregate_correlated_scalar_subqueries" in appendix.modifications


def test_the_registered_profiles_rendered_audit_executes_on_an_initialized_warehouse():
    datafusion = pytest.importorskip("datafusion")
    connection = DataFusionConnectionCompat(datafusion.SessionContext())
    runtime = TPCDIRuntime(TPCDI_PROFILE, DataFusionAdapter().tpcdi_hooks())
    run_initialization(connection, runtime=runtime)
    appendix = load_appendix_sql("audit", profile=TPCDI_PROFILE)
    assert appendix.modifications[-1] == "decorrelate_aggregate_scalar_subqueries"
    for statement in appendix.statements():
        runtime.hooks.execute(connection, statement).fetchall()


@pytest.mark.parametrize("failure", [None, "setup", "execution"])
@pytest.mark.parametrize(("decimal_literals", "total"), [("true", Decimal("0.3")), ("false", 0.1 + 0.2)])
def test_audit_preserves_the_callers_session(monkeypatch, tmp_path, decimal_literals, total, failure):
    connection = _callers_session(decimal_literals)
    runtime = TPCDIRuntime(TPCDI_PROFILE, DataFusionAdapter().tpcdi_hooks())
    run_initialization(connection, runtime=runtime)
    connection.execute("CREATE TABLE caller_data AS SELECT 0.1 + 0.2 AS original")
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))
    if failure == "setup":
        monkeypatch.setattr(runtime.hooks, "audit_session", Mock(side_effect=RuntimeError("setup failed")))
    elif failure == "execution":
        connection.execute("DROP TABLE Financial")

    if failure:
        with pytest.raises(Exception, match="setup failed" if failure == "setup" else "(?i)financial"):
            audit.run_audit(connection, tmp_path, latest_batch=1, runtime=runtime)
    else:
        outcome = audit.run_audit(connection, tmp_path, latest_batch=1, runtime=runtime)
        assert any(result.test == "Financial EPS" for result in outcome.results)

    row = connection.execute("SELECT original, 0.1 + 0.2 FROM caller_data").fetchone()
    assert row is not None
    original, current = row
    assert (type(original), original) == (type(current), current) == (type(total), total)


@pytest.mark.parametrize("decimal_literals", ["true", "false"])
@pytest.mark.parametrize("measure", ["basic", "diluted", "margin"])
@pytest.mark.parametrize(
    ("drift", "verdict"),
    [("0.39", "OK"), ("-0.39", "OK"), ("0.40", "OK"), ("-0.40", "OK"), ("0.41", "Bad EPS"), ("-0.41", "Bad EPS")],
)
def test_the_audit_judges_each_earnings_measure_at_its_limit(
    monkeypatch, tmp_path, decimal_literals, measure, drift, verdict
):
    connection = _callers_session(decimal_literals)
    runtime = TPCDIRuntime(TPCDI_PROFILE, DataFusionAdapter().tpcdi_hooks())
    run_initialization(connection, runtime=runtime)
    reported = {"basic": Decimal("10.00"), "diluted": Decimal("10.00"), "margin": Decimal("0.10")}
    reported[measure] += Decimal(drift)
    connection.execute(
        "INSERT INTO Financial VALUES (1, 2015, 1, DATE '2015-01-01', 1000.00, 100.00, "
        f"{reported['basic']}, {reported['diluted']}, {reported['margin']}, 1.00, 1.00, 1.00, 10, 10)"
    )
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))

    outcome = audit.run_audit(connection, tmp_path, latest_batch=1, runtime=runtime)

    assert next(result.result for result in outcome.results if result.test == "Financial EPS") == verdict


@pytest.mark.parametrize("decimal_literals", ["true", "false"])
@pytest.mark.parametrize(
    ("earnings", "revenue", "shares", "eps", "margin", "verdict"),
    [
        ("2.01", "2.00", 2, "1.41", "1.41", "OK"),
        ("-2.01", "2.00", 2, "-1.41", "-1.41", "OK"),
        ("0.00", "10.00", 10, "0.00", "0.00", "OK"),
        ("9999999999999.99", "0.01", 10**14, "0.10", "-99999999.99", "Bad EPS"),
        ("12.00", "0.00", 10, "1.20", "0.00", None),
        ("12.00", "10.00", 0, "0.00", "1.20", None),
    ],
)
def test_financial_audit_preserves_boundary_verdicts(
    monkeypatch, tmp_path, decimal_literals, earnings, revenue, shares, eps, margin, verdict
):
    connection = _callers_session(decimal_literals)
    runtime = TPCDIRuntime(TPCDI_PROFILE, DataFusionAdapter().tpcdi_hooks())
    run_initialization(connection, runtime=runtime)
    connection.execute(
        "INSERT INTO Financial VALUES (1, 2015, 1, DATE '2015-01-01', "
        f"CAST('{revenue}' AS DECIMAL(15,2)), CAST('{earnings}' AS DECIMAL(15,2)), "
        f"{eps}, {eps}, {margin}, 1.00, 1.00, 1.00, {shares}, {shares})"
    )
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))
    if verdict is None:
        with pytest.raises(Exception, match="(?i)divide by zero"):
            audit.run_audit(connection, tmp_path, latest_batch=1, runtime=runtime)
    else:
        outcome = audit.run_audit(connection, tmp_path, latest_batch=1, runtime=runtime)
        assert next(result.result for result in outcome.results if result.test == "Financial EPS") == verdict


def test_the_audit_uses_the_callers_catalog_schema_and_live_settings():
    datafusion = pytest.importorskip("datafusion")
    config = datafusion.SessionConfig().with_default_catalog_and_schema("warehouse", "clearing")
    connection = DataFusionConnectionCompat(datafusion.SessionContext(config), config)
    connection.execute("CREATE TABLE receipts AS SELECT 42 AS value")
    connection.execute("SET datafusion.execution.time_zone = '+02:00'")
    session = DataFusionAdapter().tpcdi_hooks().audit_session(connection)
    try:
        value, zone = session.execute("SELECT value, arrow_typeof(now()) FROM receipts").fetchone()
        assert value == 42
        assert "+02:00" in zone
    finally:
        session.close()


def test_result_discloses_normal_and_audit_only_literal_settings(tmp_path):
    pytest.importorskip("datafusion")
    adapter = DataFusionAdapter(working_dir=tmp_path)
    adapter._start_applied_tuning_ledger()
    connection = adapter.create_connection()
    runtime = tpcdi_runtime(adapter)
    metadata = build_default_normalized_result_metadata(adapter=adapter, connection=connection)
    _, ledger, _, _ = read_back_applied_ledger(adapter, connection, NOT_APPLICABLE, False)

    assert metadata["platform_raw_config"][DECIMAL_LITERALS_SETTING] is True
    assert isinstance(connection.execute("SELECT 0.1").fetchone()[0], Decimal)
    session = runtime.hooks.audit_session(connection)
    try:
        assert isinstance(session.execute("SELECT 0.1").fetchone()[0], float)
    finally:
        session.close()
    assert ledger is not None
    assert any(
        f"{DECIMAL_LITERALS_SETTING} (audit session only) = 'false'" in entry["statement"]
        for entry in ledger["statements"]
    )


@pytest.mark.parametrize("switch_after_connecting", [False, True])
def test_publication_and_rollback_stay_in_the_active_catalog_and_schema(monkeypatch, switch_after_connecting):
    datafusion = pytest.importorskip("datafusion")
    schema = "public" if switch_after_connecting else "clearing"
    config = datafusion.SessionConfig().with_target_partitions(1).set(PLAIN_STRING_TYPES_SETTING, "false")
    config = config.with_default_catalog_and_schema("warehouse", schema)
    connection = DataFusionConnectionCompat(datafusion.SessionContext(config), config)
    if switch_after_connecting:
        connection.execute("CREATE SCHEMA clearing")
        connection.execute("SET datafusion.catalog.default_schema = 'clearing'")
    connection.execute("CREATE SCHEMA unrelated")
    connection.execute("CREATE TABLE unrelated.statustype AS SELECT 'untouched' st_id")
    runtime = TPCDIRuntime(TPCDI_PROFILE, DataFusionAdapter().tpcdi_hooks(), visibility_active=True)
    TPCDISchemaManager().create_schema(connection, runtime.dialect)
    reader = runtime.hooks.visibility_session(connection)
    schemas = connection.catalog("warehouse").schema_names()
    declared = connection.table("statustype").schema()

    def published():
        return runtime.hooks.execute(reader, "SELECT st_id, st_name FROM statustype").fetchall()

    connection.execute("CREATE TABLE statustype__shadow AS SELECT arrow_cast('A', 'Utf8') st_id, 'first' st_name")
    runtime.hooks.publish(connection, {"StatusType": "StatusType__shadow"})
    assert published() == [("A", "first")]
    assert connection.table("statustype").schema() == declared

    connection.execute("CREATE TABLE statustype__shadow AS SELECT arrow_cast('B', 'Utf8') st_id, 'second' st_name")
    connection.execute("CREATE TABLE dimessages__shadow AS SELECT * FROM dimessages")
    execute = connection.execute

    def fail_after_the_swap(sql, parameters=None):
        if sql.startswith("INSERT INTO dimessages SELECT"):
            assert execute("SELECT st_id FROM statustype").fetchall() == [("B",)]
            raise RuntimeError("injected failure after the swap")
        return execute(sql, parameters)

    with monkeypatch.context() as patched:
        patched.setattr(connection, "execute", fail_after_the_swap)
        with pytest.raises(RuntimeError, match="injected failure after the swap"):
            runtime.hooks.publish(connection, {"StatusType": "StatusType__shadow", "DImessages": "DImessages__shadow"})

    assert published() == [("A", "first")]
    assert connection.catalog("warehouse").schema_names() == schemas
    assert execute("SELECT st_id FROM unrelated.statustype").fetchall() == [("untouched",)]
    runtime.hooks.publish(connection, {"StatusType": "StatusType__shadow"})
    assert published() == [("B", "second")]
    reader.close()


def test_a_published_table_keeps_the_definition_of_the_table_it_replaces(warehouse):
    connection, runtime = warehouse
    declared = connection.table("statustype").schema()
    connection.execute("CREATE TABLE statustype__shadow AS SELECT arrow_cast('A', 'Utf8') st_id, 'new' st_name")

    runtime.hooks.publish(connection, {"StatusType": "StatusType__shadow"})

    assert connection.table("statustype").schema() == declared
    assert connection.execute("SELECT st_id, st_name FROM statustype").fetchall() == [("A", "new")]
