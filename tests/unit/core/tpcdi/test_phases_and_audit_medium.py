from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import duckdb
import pytest

from benchbox.core.loaded_data import dataframe_money_type, sql_money_type
from benchbox.core.results.bundle_json_schema import build_result_bundle_schema
from benchbox.core.results.corpus_rule import load_data
from benchbox.core.results.loader import ResultLoadError, load_result_file
from benchbox.core.results.schema import SchemaV2ValidationError, SchemaV2Validator, build_result_payload
from benchbox.core.results.schema_policy import CURRENT_SCHEMA_VERSION
from benchbox.core.results.tpcdi_audit import TPCDI_AUDIT_ROLE_EXPORT, legacy_tpcdi_note
from benchbox.core.tpcdi import audit, benchmark as benchmark_module, phases
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit import AuditResult
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME, StepResult, load_batch
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_power import timed_row
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.reference_counts import REFERENCE_SOURCES
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.core.tpcdi.sources import downsample, staging as source_staging
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.validation.bundle import find_public_path_leaks, validate_bundles
from tests.fixtures.tpcdi_result import native_manifest
from tests.integration._tpcdi_staging_outputs import customer_mgmt_digest
from tests.unit.core.tpcdi.test_phases_and_audit import (
    DuckDBTarget,
    StubRunner,
    measured_benchmark,
    measured_records,
    outcome_with,
    record,
    validity_with,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


@pytest.mark.parametrize("platform", ["datafusion", "clickhouse-local"])
def test_audit_receipt_hashes_the_statements_sent_to_the_execution_hook(platform, tmp_path, monkeypatch):
    profile = profile_for(platform, "sql")
    assert profile is not None
    hooks = Mock(spec=TPCDIHooks)
    hooks.execute.return_value.fetchall.return_value = []
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))
    monkeypatch.setattr(audit, "execute_sql", lambda *_: hooks.execute.return_value)
    outcome = audit.run_audit(object(), tmp_path, latest_batch=3, runtime=TPCDIRuntime(profile, hooks))

    sent = [call.args[1] for call in hooks.execute.call_args_list]
    supporting = [
        statement
        for name in ("validation", "visibility_1", "visibility_2")
        for statement in load_appendix_sql(name, profile=profile).statements()
    ]
    digest = hashlib.sha256(b"".join(statement.encode("utf-8") + b"\0" for statement in [*sent, *supporting]))
    pins = load_data()["tpcdi_audit"]
    assert (
        outcome.executed_sql_sha256
        == digest.hexdigest()
        == pins["accepted_audit_receipts"][f"{platform}:sql"][-1]["sql_sha256"]
    )
    assert outcome.appendix_sha256 == pins["sql_sha256"] != digest.hexdigest()
    assert outcome.modifications == profile.approved_modifications


@pytest.mark.parametrize(("stored", "expected"), [("DECIMAL(15,2)", "decimal"), ("DOUBLE", "float")])
def test_an_engine_without_a_type_reader_is_labelled_from_its_real_tables(
    measured_benchmark, monkeypatch, stored, expected
):
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    connection.execute(f"ALTER TABLE FactCashBalances ALTER Cash TYPE {stored}")
    monkeypatch.setattr(benchmark_module, "run_audit", lambda *args, **kwargs: outcome_with(()))
    monkeypatch.setattr(benchmark_module, "export_warehouse", lambda *args: None)
    measured_benchmark.record_measured_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1), measured_records(), StubRunner()
    )

    measured_benchmark.complete_power_test(DuckDBTarget(), connection)

    assert sql_money_type(measured_benchmark, "tpcdi", connection, (), lambda *_: ()) == expected


@pytest.mark.parametrize(("stored", "expected"), [(None, "decimal"), ("float64", "float")])
def test_dataframe_money_is_labelled_from_the_stored_delta_files(measured_benchmark, monkeypatch, stored, expected):
    pytest.importorskip("deltalake")
    import pyarrow as pa

    from benchbox.core.tpcdi.dataframe.common import empty_table
    from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
    from benchbox.core.tpcdi.dataframe.power import DELTA_DIRECTORY

    tables = {name: empty_table(name) for name in DELTA_TABLES}
    if stored:
        cash = tables["FactCashBalances"]
        index = cash.schema.get_field_index("Cash")
        tables["FactCashBalances"] = cash.set_column(index, "Cash", pa.array([], pa.type_for_alias(stored)))
    DeltaWarehouse(Path(measured_benchmark.config.warehouse_dir) / DELTA_DIRECTORY).initialize(tables)
    monkeypatch.setattr(benchmark_module, "run_audit", lambda *args, **kwargs: outcome_with(()))
    monkeypatch.setattr(benchmark_module, "export_warehouse", lambda *args: None)
    measured_benchmark.record_measured_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1), measured_records(), StubRunner()
    )
    runtime = TPCDIRuntime(profile_for("duckdb"), TPCDIHooks())

    measured_benchmark.finish_power_test(
        None,
        audit_runtime=runtime,
        export_runtime=runtime,
        audit_engine=TPCDI_AUDIT_ROLE_EXPORT,
        row_count=lambda name: 0,
        tables=(),
    )

    assert dataframe_money_type(measured_benchmark, "tpcdi", Mock(list_tables=list)) == expected


def test_datafusion_power_results_include_measured_counts(measured_benchmark, monkeypatch, tmp_path):
    datafusion = pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter, DataFusionConnectionCompat

    connection = DataFusionConnectionCompat(datafusion.SessionContext())
    adapter = DataFusionAdapter(working_dir=tmp_path / "datafusion")
    benchmark = measured_benchmark
    benchmark.run_skipped_data_load(adapter, connection)
    TPCDISchemaManager().create_schema(connection, "datafusion")
    connection.execute("INSERT INTO StatusType VALUES ('A', 'active'), ('I', 'inactive')")
    monkeypatch.setattr(benchmark_module, "run_audit", lambda *args, **kwargs: outcome_with(()))
    benchmark.record_measured_phases(record(phases.INITIALIZATION_PHASE, 0, 1), measured_records(), StubRunner())
    benchmark.complete_power_test(adapter, connection)
    run_config = {}
    adapter._record_data_provenance(run_config, benchmark, "tpcdi", connection, {})
    assert run_config["money_type"] == "decimal"
    result = benchmark.create_enhanced_benchmark_result("DataFusion", [], test_execution_type="power")
    assert build_result_payload(result)["tables"]["StatusType"]["rows"] == 2
    with pytest.raises(Exception, match="(?i)missing_table"):
        adapter.get_table_row_count(connection, "missing_table")


def test_tpcdi_evidence_and_metric_round_trip(measured_benchmark, tmp_path):
    import jsonschema

    benchmark = measured_benchmark
    initialization = record(phases.INITIALIZATION_PHASE, 0, 1)
    measured = measured_records()
    outcome = outcome_with((AuditResult("DimTrade row count", 1, "OK", "", True),))
    benchmark.record_power_phases(initialization, measured, outcome, validity_with(), staging_unchanged=True)
    row_ids = ("TDI_HISTORICAL", "TDI_INCREMENTAL_1", "TDI_INCREMENTAL_2")
    rows = [
        timed_row(name, previous, current, index, {})
        for index, (name, previous, current) in enumerate(zip(row_ids, (initialization, *measured), measured), start=1)
    ]
    payload = build_result_payload(
        benchmark.create_enhanced_benchmark_result("DuckDB", rows, test_execution_type="power")
    )
    assert payload["result_schema_version"] == CURRENT_SCHEMA_VERSION
    assert [row["id"] for row in payload["queries"]] == list(row_ids)
    block = payload["benchmark"]["tpcdi"]
    assert set(block) == {
        "label",
        "source",
        "row_counts",
        "timing",
        "answer_key",
        "etl",
        "audit",
        "visibility",
        "validity",
    }
    assert block["label"] == (
        "Derived from TPC-DI. Not an audited TPC result; not comparable to TPC Benchmark Results."
    )
    assert block["source"]["provider"] == "benchbox-datagen"
    assert block["source"]["report_sha256"] == REFERENCE_SOURCES["benchbox-datagen"][3]["report_sha256"]
    assert block["etl"]["base"] == "databricks-tpc-di@8e0f944"
    assert not find_public_path_leaks(block)
    assert payload["benchmark"]["data_generation_hash"] == "b" * 64
    assert block["audit"]["tests"] == [
        {"test": "DimTrade row count", "batch": 1, "result": "OK", "description": "", "evaluable": True}
    ]
    assert block["audit"]["dvalues_not_stored"] == []
    assert block["audit"]["executed_sql_sha256"] == outcome.executed_sql_sha256
    assert payload["summary"]["tpc_metrics"]["tpc_di_rps"] == 2501
    schema = build_result_bundle_schema()
    jsonschema.validate(payload, schema)

    path = tmp_path / "result.json"
    payload["summary"]["validation"] = "passed"
    path.write_text(json.dumps(payload), encoding="utf-8")
    result, _ = load_result_file(path)
    assert result.tpcdi == block
    assert result.tpcdi_metrics == payload["summary"]["tpc_metrics"]
    assert result.validation_status == "NOT_VALIDATED"
    assert legacy_tpcdi_note(result) is None

    payload["version"] = payload["result_schema_version"] = "2.9"
    path.write_text(json.dumps(payload), encoding="utf-8")
    message = "benchmark.tpcdi requires schema version 2.10 or later"
    with pytest.raises(SchemaV2ValidationError, match=message):
        SchemaV2Validator().validate(payload)
    with pytest.raises(ResultLoadError, match=message):
        load_result_file(path)
    assert any(message in error for error in validate_bundles([path])[0].errors)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(payload, schema)


def test_a_repeat_duckdb_run_initializes_its_database_again_and_keeps_a_users_table(tmp_path, monkeypatch):
    monkeypatch.setattr(phases, "verify_staging", lambda _output_dir: native_manifest())
    database = tmp_path / "warehouse.duckdb"

    def run() -> TPCDIBenchmark:
        adapter = DuckDBAdapter(database_path=str(database))
        benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
        adapter.benchmark_instance = benchmark
        adapter.run_benchmark(benchmark, benchmark_name="tpcdi", test_execution_type="load_only")
        return benchmark

    assert run().take_initialization_record() is not None
    with duckdb.connect(str(database)) as connection:
        connection.execute("CREATE TABLE TradeRaw (a INTEGER)")
        connection.execute("CREATE TABLE customer_notes AS SELECT 42 AS a")

    assert run().take_initialization_record() is not None

    with duckdb.connect(str(database)) as connection:
        assert connection.execute("SELECT a FROM customer_notes").fetchall() == [(42,)]
        assert connection.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'TradeRaw'").fetchone() == (
            0,
        )


def test_completing_a_phase_logs_its_five_slowest_steps(caplog):
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    connection.execute("INSERT INTO DImessages VALUES (now(), 1, 'Phase', 'Batch one', 'Status', 'x')")
    steps = tuple(
        StepResult(STEPS_BY_NAME[name], 1, seconds)
        for name, seconds in (
            ("dim_date", 0.2),
            ("dim_time", 0.9),
            ("industry", 0.1),
            ("status_type", 0.5),
            ("tax_rate", 0.7),
            ("trade_type", 0.3),
        )
    )

    with caplog.at_level("INFO", logger=phases.__name__):
        phases.complete_phase(connection, phases.HISTORICAL_PHASE, phases.HISTORICAL_BATCH, steps=steps)

    assert [record.getMessage() for record in caplog.records if record.name == phases.__name__] == [
        "TPC-DI historical_load slowest steps: dim_time (DimTime) 0.900s, tax_rate (TaxRate) 0.700s, "
        "status_type (StatusType) 0.500s, trade_type (TradeType) 0.300s, dim_date (DimDate) 0.200s"
    ]


@pytest.mark.parametrize(
    ("create", "refusal"),
    [
        (
            ("CREATE TABLE CustomerRaw AS SELECT 42 AS a",),
            r"refusing to drop the database.*\(customerraw\)",
        ),
        (
            ("CREATE VIEW CustomerRaw AS SELECT 42 AS a", "CREATE VIEW TradeIncremental AS SELECT 42 AS a"),
            r"Not native tables: customerraw \(view\), tradeincremental \(view\)",
        ),
        (
            ("CREATE TABLE CustomerRaw AS SELECT 42 AS a", "CREATE TABLE DimDate AS SELECT 7 AS a"),
            r"refusing to drop the database.*\(customerraw\)",
        ),
        (
            ('CREATE TABLE "CUSTOMERRAW" AS SELECT 42 AS a', 'CREATE TABLE "dimDATE" AS SELECT 7 AS a'),
            r"refusing to drop the database.*\(customerraw\)",
        ),
    ],
    ids=["table", "views", "beside-a-schema-name", "mixed-case"],
)
def test_a_database_holding_only_a_users_objects_under_staging_names_is_refused(tmp_path, create, refusal):
    database = tmp_path / "warehouse.duckdb"
    with duckdb.connect(str(database)) as connection:
        for statement in create:
            connection.execute(statement)
    adapter = DuckDBAdapter(database_path=str(database))
    adapter.benchmark_instance = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)

    with pytest.raises(RuntimeError, match=refusal):
        adapter.handle_existing_database(database_path=str(database))

    with duckdb.connect(str(database)) as connection:
        assert connection.execute("SELECT a FROM CustomerRaw").fetchall() == [(42,)]
        if any("date" in statement.lower() for statement in create):
            assert connection.execute("SELECT a FROM DimDate").fetchall() == [(7,)]


@pytest.mark.data_generation
def test_customer_rows_at_scale_factor_001_match_the_recorded_digest(tmp_path):
    source_staging.generate(3, tmp_path / "sf3")
    downsample.downsample(tmp_path / "sf3", tmp_path / "sf001", 0.01)
    connection = duckdb.connect()

    load_batch(connection, tmp_path / "sf001", 1, steps=[STEPS_BY_NAME["customer_mgmt"]])

    assert customer_mgmt_digest(connection) == "bb86ccd4ed3a3edee5b4e4eeb7181ad671b0f62332b3e0174e1d667f5afa46f9"
