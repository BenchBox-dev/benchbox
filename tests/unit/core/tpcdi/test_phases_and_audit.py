from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from benchbox.core.publishing.admission import publish_admission
from benchbox.core.results.bundle_json_schema import build_result_bundle_schema
from benchbox.core.results.corpus_rule import load_data
from benchbox.core.results.loader import ResultLoadError, load_result_file
from benchbox.core.results.schema import SchemaV2ValidationError, SchemaV2Validator, build_result_payload
from benchbox.core.results.schema_policy import CURRENT_SCHEMA_VERSION
from benchbox.core.results.tpcdi_audit import legacy_tpcdi_note
from benchbox.core.tpcdi import audit, benchmark as benchmark_module, phases, platform_power
from benchbox.core.tpcdi.audit import AuditOutcome, AuditResult, audit_inventory, audit_test_specs, is_evaluable
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl import staging
from benchbox.core.tpcdi.etl.render import default_profile
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.phases import POWER_WITHOUT_INITIALIZATION_MESSAGE, PhaseOrderError, PhaseRecord
from benchbox.core.tpcdi.platform_power import execute_tpcdi_power_test, timed_row
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.reference_counts import REFERENCE_SOURCES
from benchbox.core.tpcdi.result_block import build_tpcdi_evidence
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.core.tpcdi.sources.recount import Difference
from benchbox.core.tpcdi.validity import Validity, combined_status
from benchbox.core.tpcdi.visibility import VisibilityEvidence, VisibilityExecution, evaluate_visibility
from benchbox.platforms import duckdb_tpcdi
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.validation.bundle import find_public_path_leaks, validate_bundles
from tests.fixtures.tpcdi_result import native_manifest

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

duckdb = pytest.importorskip("duckdb")

TABLES_COUNTED_OVER_EVERY_BATCH = {
    "DImessages Phase complete records",
    "DImessages batches",
    "DimAccount batches",
    "DimCustomer batches",
    "DimTrade batches",
    "FactCashBalances batches",
    "FactHoldings batches",
    "FactMarketHistory batches",
    "FactWatches batches",
    "Prospect batches",
}

AUDIT_HEADER = "DataSet, BatchID, Date, Attribute, Value, DValue\n"


class Console:
    def print(self, *_: object) -> None:
        pass


class DuckDBTarget:
    def record_queried_files(self, tables):
        pass

    declared_decimal_money_type = None

    loaded_column_types = DuckDBAdapter.loaded_column_types

    def resolve_physical_table(self, logical_name, connection=None):
        return logical_name

    def get_target_dialect(self) -> str:
        return "duckdb"

    def tpcdi_hooks(self):
        return duckdb_tpcdi.DuckDBTPCDIHooks(self)

    def get_table_row_count(self, connection, table):
        return 1

    def new_stream_connection(self, connection, *, benchmark_type=None):
        return connection.cursor()


def warehouse():
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    return connection


def outcome_with(results: tuple[AuditResult, ...]) -> AuditOutcome:
    return AuditOutcome(
        results=results,
        corrections=(),
        dvalues_not_stored=(),
        appendix_sha256="0" * 64,
        executed_sql_sha256="1" * 64,
        pre_steps=(),
        latest_batch=1,
    )


def record(name: str, batch: int, second: int) -> PhaseRecord:
    return PhaseRecord(name, batch, datetime(2026, 11, 25, 12, 0, second), float(second))


@pytest.fixture
def measured_benchmark(tmp_path, monkeypatch):
    manifest = native_manifest()
    monkeypatch.setattr(phases, "verify_staging", lambda _path: manifest)
    monkeypatch.setattr(
        benchmark_module, "run_initialization", lambda *_args, **_kwargs: record(phases.INITIALIZATION_PHASE, 0, 1)
    )
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
    benchmark.run_skipped_data_load(DuckDBTarget(), None)
    return benchmark


def measured_records():
    return (
        record(phases.HISTORICAL_PHASE, 1, 9),
        record("iu1", 2, 20),
        record("iu2", 3, 30),
    )


def validity_with(*reasons: str) -> Validity:
    return Validity((), VisibilityEvidence((), (), reasons, 60.0, 5.0), reasons)


class StubRunner:
    def __init__(self, audit_error: str | None = None):
        self.events: list[str] = []
        self.audit_error = audit_error

    def run_audit_query(self) -> None:
        self.events.append("audit query")

    def close(self) -> None:
        self.events.append("close")

    def evidence(self, *, iu1_start: float, iu2_end: float) -> VisibilityEvidence:
        def execution(kind: str, trigger: str, start: float, error: str | None = None) -> VisibilityExecution:
            return VisibilityExecution(kind, trigger, start, start + 0.1, datetime(2026, 11, 25), error)

        return evaluate_visibility(
            [
                execution("Visibility_1", "phase_start", iu1_start + 0.5),
                execution("Visibility_2", "boundary", 20.0),
                execution("Visibility_1", "audit", iu2_end + 1, self.audit_error),
            ],
            iu1_start=iu1_start,
            iu2_end=iu2_end,
        )


def test_tests_that_fix_the_batch_count_are_found_in_the_shipped_audit_sql():
    specs = audit_test_specs()
    assert {name for name, spec in specs.items() if spec.counts_every_batch} == TABLES_COUNTED_OVER_EVERY_BATCH
    assert not specs["Audit table sources"].per_batch
    assert not specs["Audit table sources"].counts_every_batch


def test_whole_run_sums_name_the_audit_attributes_they_add_up():
    specs = audit_test_specs()
    assert ("DimTrade", "T_CanceledTrades") in specs["DimTrade canceled trades"].summed
    assert specs["DimTrade row count"].per_batch
    assert specs["DimTrade row count"].summed == ()


INVENTORY_SQL = {
    "audit": """/* header */
select * from (
-- note
select 'Whole run' as Test, NULL as Batch, 'OK', 'd' FROM DUMMY TABLE
union
select 'Fixed batch', 1, 'OK', 'd'
union
select 'Listed batches', BatchID, 'OK', 'd' from Audit a where BatchID in (1, 2, 3)
union
select 'Messages', BatchID, 'OK', 'd' from DImessages a
union
select 'Batch row count: ' || MessageSource, BatchID, 'OK', 'd' from Audit a where BatchID in (1, 2, 3)
union
select 'Data visibility row counts: ' || MessageSource, NULL, 'OK', 'd' from DImessages
) q
order by Test, Batch""",
    "validation": "select 'DimA' as MessageSource, 'Row count' as MessageText "
    "union select 'FactB' as MessageSource, 'Row count joined' as MessageText",
    "visibility_1": "select 'DimA' as MessageSource, 'Row count' as MessageText",
    "visibility_2": "select 'FactC' as MessageSource, 'Row count' as MessageText",
}


def test_the_audit_inventory_expands_batches_and_message_sources():
    assert audit_inventory(INVENTORY_SQL) == {
        "Batch row count: DimA": [1, 2, 3],
        "Data visibility row counts: DimA": [None],
        "Data visibility row counts: FactC": [None],
        "Fixed batch": [1],
        "Listed batches": [1, 2, 3],
        "Messages": [0, 1, 2, 3],
        "Whole run": [None],
    }


def test_an_audit_shape_the_inventory_cannot_read_is_refused():
    sql = {**INVENTORY_SQL, "audit": "select * from (select 'Unknown', BatchID from Audit) q order by Test, Batch"}
    with pytest.raises(ValueError, match="unrecognised batches for audit test 'Unknown'"):
        audit_inventory(sql)


@pytest.mark.parametrize(
    ("batch", "later", "expected"),
    [(1, set(), True), (2, set(), False), (None, set(), False)],
)
def test_per_batch_rows_are_evaluable_up_to_the_latest_batch(batch, later, expected):
    spec = audit_test_specs()["DimTrade row count"]
    assert is_evaluable(spec, batch, 1, later) is expected


def test_a_whole_run_sum_is_evaluable_only_without_rows_for_later_batches():
    spec = audit_test_specs()["DimTrade canceled trades"]
    assert is_evaluable(spec, None, 1, set()) is True
    assert is_evaluable(spec, None, 1, {("DimTrade", "T_CanceledTrades")}) is False


def test_status_is_failed_only_for_an_evaluable_test_that_is_not_ok():
    passing = AuditResult("DimTrade row count", 1, "OK", "", True)
    excluded = AuditResult("DimTrade batches", None, "Not 3 batches", "", False)
    failing = AuditResult("DimTrade Type", None, "Bad value", "", True)
    assert outcome_with((passing, excluded)).status == "NOT_VALIDATED"
    assert outcome_with((passing, excluded, failing)).status == "FAILED"
    assert outcome_with((passing, excluded)).excluded_tests == ("DimTrade batches",)


@pytest.mark.parametrize(
    "results",
    [
        (),
        (
            AuditResult("DimTrade row count", 1, "OK", "", True),
            AuditResult("DimTrade batches", None, "Not 3 batches", "", False),
        ),
    ],
    ids=["no-tests", "one-not-evaluated"],
)
def test_the_metric_is_withheld_unless_every_audit_test_ran_and_passed(results):
    records = (record(phases.INITIALIZATION_PHASE, 0, 1), *measured_records())
    block, metrics = build_tpcdi_evidence(
        native_manifest(), records, outcome_with(results), validity_with(), default_profile(), staging_unchanged=True
    )
    assert block["audit"]["status"] != "OK"
    assert metrics is None


def test_a_laid_out_source_is_recorded_and_the_result_carries_no_metric():
    records = (record(phases.INITIALIZATION_PHASE, 0, 1), *measured_records())
    passed = outcome_with((AuditResult("DimTrade row count", 1, "OK", "", True),))
    layout = {"request": "parts=4", "preparation_seconds": 0.5, "size_bytes": 1024}
    evidence = (native_manifest(), records, passed, validity_with(), default_profile())

    plain, plain_metrics = build_tpcdi_evidence(*evidence, staging_unchanged=True)
    block, metrics = build_tpcdi_evidence(*evidence, staging_unchanged=True, input_layout=layout)

    assert plain_metrics is not None and "input_layout" not in plain["source"]
    assert metrics is None
    assert block["source"] == {**plain["source"], "input_layout": layout}


@pytest.mark.parametrize(
    ("latest", "expected"),
    [(1, False), (2, False), (3, True)],
)
def test_the_tests_counting_batches_are_evaluable_only_after_the_last_batch(latest, expected):
    spec = audit_test_specs()["DimTrade batches"]
    assert is_evaluable(spec, None, latest, set()) is expected


def test_a_late_visibility_gap_makes_a_clean_audit_failed():
    passing = AuditResult("DimTrade row count", 1, "OK", "", True)
    assert combined_status(outcome_with((passing,)), validity_with()) == "PASSED"
    assert combined_status(outcome_with((passing,)), validity_with("a gap was late")) == "FAILED"


def test_loading_the_audit_table_applies_and_lists_each_answer_key_correction(tmp_path, monkeypatch):
    (tmp_path / "Batch1").mkdir()
    (tmp_path / "Batch1" / "CustomerMgmt_audit.csv").write_text(
        AUDIT_HEADER + "DimCustomer,1,,C_TIER_INV,251,\nDimCustomer,1,,C_NEW,900,\n", encoding="utf-8"
    )
    (tmp_path / "Generator_audit.csv").write_text(
        AUDIT_HEADER + "Generator,,,ONE_YEAR_IN_MILLISECONDS,,31557600000\nGenerator,,,SCALE,,3\n",
        encoding="utf-8",
    )
    correction = Difference("DimCustomer", 1, "C_TIER_INV", 251, 252, "2.2.2.3")
    monkeypatch.setattr(audit, "recount_answer_key", lambda _staging: [correction])
    connection = warehouse()

    corrections, not_stored = audit.load_audit_table(connection, tmp_path)

    assert corrections == [correction.as_record()]
    assert not_stored == [
        {"data_set": "Generator", "batch": None, "attribute": "ONE_YEAR_IN_MILLISECONDS", "dvalue": "31557600000"}
    ]
    assert connection.execute("SELECT Attribute, Value, DValue FROM Audit ORDER BY Attribute").fetchall() == [
        ("C_NEW", 900, None),
        ("C_TIER_INV", 252, None),
        ("ONE_YEAR_IN_MILLISECONDS", None, None),
        ("SCALE", None, pytest.approx(3)),
    ]


def test_initialization_writes_the_batch_zero_completion_record():
    connection = duckdb.connect()

    initialization = phases.run_initialization(connection)

    assert initialization.batch_id == phases.INITIALIZATION_BATCH
    assert connection.execute(
        "SELECT count(*) FROM DImessages WHERE MessageType = 'PCR' AND BatchID = 0"
    ).fetchone() == (1,)


def test_an_empty_column_lookup_leaves_money_unknown(tmp_path):
    adapter = DuckDBTarget()
    looked_up = []
    adapter.loaded_column_types = lambda _connection, table: looked_up.append(table) or []
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)

    assert benchmark._sql_warehouse_money_type(adapter, warehouse()) == "unknown"
    assert looked_up


def test_staging_generated_at_another_scale_is_refused_before_initialization(tmp_path, monkeypatch):
    monkeypatch.setattr(phases, "verify_staging", lambda _output_dir: {"scale_factor": 3})
    benchmark = TPCDIBenchmark(scale_factor=10, output_dir=tmp_path)
    connection = duckdb.connect()

    with pytest.raises(phases.StagingScaleError, match="scale factor 3; this run is scale factor 10"):
        benchmark.run_skipped_data_load(DuckDBTarget(), connection)

    assert benchmark.take_initialization_record() is None
    assert connection.execute("SELECT count(*) FROM information_schema.tables").fetchone() == (0,)


def test_a_phase_whose_batch_is_not_the_latest_is_refused():
    connection = warehouse()
    connection.execute("INSERT INTO DImessages VALUES (now(), 2, 'Phase', 'Batch two', 'Status', 'x')")
    with pytest.raises(PhaseOrderError, match="BatchID 1 as the latest"):
        phases.complete_phase(connection, phases.HISTORICAL_PHASE, phases.HISTORICAL_BATCH)


@pytest.mark.parametrize(
    ("messages", "allowed"),
    [
        ([(1, "PCR")], True),
        ([(1, "Alert")], False),
        ([(1, "PCR"), (2, "Alert"), (2, "PCR")], False),
        ([(1, "PCR"), (3, "Alert")], False),
    ],
    ids=["normal order", "alerts without a completion record", "batch already completed", "later batch started"],
)
def test_an_update_needs_the_previous_batch_completed_and_nothing_after_it(messages, allowed):
    connection = warehouse()
    for batch_id, message_type in messages:
        connection.execute(
            "INSERT INTO DImessages VALUES (now(), ?, 'Phase', 'text', ?, 'x')", [batch_id, message_type]
        )

    if allowed:
        phases.require_previous_batch(connection, "incremental", 2)
    else:
        with pytest.raises(PhaseOrderError, match="completion record of BatchID 1"):
            phases.require_previous_batch(connection, "incremental", 2)


def test_power_without_initialization_is_refused_with_the_owner_message(tmp_path):
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
    with pytest.raises(PhaseOrderError) as raised:
        execute_tpcdi_power_test(DuckDBTarget(), benchmark, duckdb.connect(), {}, console=Console())
    assert str(raised.value) == POWER_WITHOUT_INITIALIZATION_MESSAGE


def test_an_initialization_serves_one_power_phase_only(tmp_path, monkeypatch):
    monkeypatch.setattr(phases, "verify_staging", lambda _output_dir: {"scale_factor": 3})
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
    connection = duckdb.connect()

    assert benchmark.run_skipped_data_load(DuckDBTarget(), connection) == {}

    assert benchmark.take_initialization_record() is not None
    assert benchmark.take_initialization_record() is None


def test_the_result_carries_the_audit_block_and_its_status(measured_benchmark):
    benchmark = measured_benchmark
    failing = AuditResult("DimTrade Type", None, "Bad value", "", True)
    benchmark.record_power_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1),
        measured_records(),
        outcome_with((failing,)),
        validity_with(),
        staging_unchanged=True,
    )

    result = benchmark.create_enhanced_benchmark_result(
        "DuckDB", [], validation_status="PASSED", validation_details={"row_counts": "ok"}
    )

    block = result.tpcdi
    assert result.validation_status == "FAILED"
    assert result.validation_details["row_counts"] == "ok"
    assert block["audit"]["failed"] == ["DimTrade Type"]
    assert list(block["timing"]["completion_records"]) == ["ct0", "ct1", "ct2", "ct3"]
    assert publish_admission(result, "unofficial-research").allowed is False


def test_a_failed_run_stays_failed_and_the_audit_outcome_is_used_once(measured_benchmark):
    benchmark = measured_benchmark
    passing = AuditResult("DimTrade row count", 1, "OK", "", True)
    benchmark.record_power_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1),
        measured_records(),
        outcome_with((passing,)),
        validity_with(),
        staging_unchanged=True,
    )

    failed = benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status="FAILED")
    later = benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status="FAILED")

    assert failed.validation_status == "FAILED"
    assert failed.tpcdi is not None
    assert later.validation_status == "FAILED"
    assert later.tpcdi is None


@pytest.mark.parametrize(
    ("incoming", "audit_failing", "expected"),
    [
        ("PASSED", False, "NOT_VALIDATED"),
        ("PASSED", True, "FAILED"),
        ("PARTIAL", False, "PARTIAL"),
        ("PARTIAL", True, "PARTIAL"),
        ("timed_out", True, "timed_out"),
        ("UNCERTAIN", False, "UNCERTAIN"),
        ("UNCERTAIN", True, "FAILED"),
    ],
)
def test_the_audit_never_softens_a_non_clean_status(measured_benchmark, incoming, audit_failing, expected):
    benchmark = measured_benchmark
    result = AuditResult("DimTrade Type", None, "Bad value" if audit_failing else "OK", "", True)
    benchmark.record_power_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1),
        measured_records(),
        outcome_with((result,)),
        validity_with(),
        staging_unchanged=True,
    )

    assert benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status=incoming).validation_status == (
        expected
    )


def test_the_power_test_completes_with_the_audit_and_the_measured_interval(measured_benchmark, monkeypatch):
    audited: list[int] = []
    monkeypatch.setattr(
        benchmark_module,
        "run_audit",
        lambda _connection, _staging, *, latest_batch, runtime: audited.append(latest_batch) or outcome_with(()),
    )
    benchmark = measured_benchmark
    initialization = record(phases.INITIALIZATION_PHASE, 0, 1)
    historical, first, second = (record("historical_load", 1, 9), record("iu1", 2, 20), record("iu2", 3, 30))
    runner = StubRunner()

    assert benchmark.complete_power_test(DuckDBTarget(), None) is None
    benchmark.record_measured_phases(initialization, (historical, first, second), runner)
    timing = benchmark.complete_power_test(DuckDBTarget(), None)

    assert audited == [3]
    assert runner.events == ["audit query", "close"]
    assert timing == (initialization.completed_at.isoformat(), second.completed_at.isoformat(), 29000)
    assert benchmark.complete_power_test(DuckDBTarget(), None) is None
    result = benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status="PASSED")
    block = result.tpcdi
    assert result.validation_status == "NOT_VALIDATED"
    assert block["validity"]["valid"] is True
    assert block["timing"]["monotonic_seconds"] == {"eh": 8.0, "ei1": 11.0, "ei2": 10.0}
    assert [update["batch_id"] for update in block["validity"]["incremental_updates"]] == [2, 3]


def test_changed_staging_after_the_audit_fails_the_run(measured_benchmark, monkeypatch):
    def finish_audit(*_args, **_kwargs):
        from benchbox.core.tpcdi.sources.staging import StagingTamperedError

        def changed(_path):
            raise StagingTamperedError("staging input changed")

        monkeypatch.setattr(phases, "verify_staging", changed)
        return outcome_with((AuditResult("DimTrade row count", 1, "OK", "", True),))

    monkeypatch.setattr(benchmark_module, "run_audit", finish_audit)
    benchmark = measured_benchmark
    benchmark.record_measured_phases(record(phases.INITIALIZATION_PHASE, 0, 1), measured_records(), StubRunner())

    benchmark.complete_power_test(DuckDBTarget(), None)
    result = benchmark.create_enhanced_benchmark_result("DuckDB", [])

    assert result.validation_status == "FAILED"
    assert result.tpcdi["source"]["staging_unchanged"] is False
    assert result.tpcdi["validity"]["reasons"] == ["TPC-DI source staging changed after loading"]
    assert result.tpcdi_metrics is None


def test_the_audit_visibility_query_failing_makes_the_run_failed(measured_benchmark, monkeypatch):
    monkeypatch.setattr(
        benchmark_module, "run_audit", lambda _connection, _staging, *, latest_batch, runtime: outcome_with(())
    )
    benchmark = measured_benchmark
    runner = StubRunner(audit_error="boom")
    benchmark.record_measured_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1),
        (record("historical_load", 1, 9), record("iu1", 2, 20), record("iu2", 3, 30)),
        runner,
    )
    benchmark.complete_power_test(DuckDBTarget(), None)

    result = benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status="PASSED")

    assert result.validation_status == "FAILED"
    block = result.tpcdi["validity"]
    assert block["valid"] is False
    assert any("Visibility_1" in reason for reason in block["reasons"])
    assert publish_admission(result, "unofficial-research").allowed is False


def test_the_power_path_runs_both_incremental_updates_and_names_the_timed_rows(tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        platform_power,
        "run_historical_load",
        lambda *_args, **_kwargs: calls.append("historical") or record("historical_load", 1, 9),
    )
    monkeypatch.setattr(
        platform_power,
        "run_incremental_update",
        lambda _connection, _staging, batch_id, **_kwargs: (
            calls.append(f"incremental {batch_id}") or record(f"iu{batch_id}", batch_id, 9 + 11 * (batch_id - 1))
        ),
    )
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
    benchmark._initialization = record(phases.INITIALIZATION_PHASE, 0, 1)
    connection = warehouse()

    rows = execute_tpcdi_power_test(DuckDBTarget(), benchmark, connection, {}, console=Console())

    assert calls == ["historical", "incremental 2", "incremental 3"]
    assert [row["query_id"] for row in rows] == ["TDI_HISTORICAL", "TDI_INCREMENTAL_1", "TDI_INCREMENTAL_2"]
    assert [row["execution_time_seconds"] for row in rows] == [8.0, 11.0, 11.0]
    assert [row["position"] for row in rows] == [1, 2, 3]
    measured = benchmark._measured_phases
    assert measured is not None
    (_, phases_run, runner) = measured
    assert [phase.batch_id for phase in phases_run] == [1, 2, 3]
    kinds = [execution.kind for execution in runner.executions]
    assert kinds[0] == "Visibility_1"
    assert "Visibility_2" in kinds
    runner.close()


def test_a_failure_in_an_incremental_update_stops_the_visibility_thread(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_power, "run_historical_load", lambda *_a, **_k: record("historical_load", 1, 9))

    def failing_update(*_args, **_kwargs):
        raise RuntimeError("update failed")

    monkeypatch.setattr(platform_power, "run_incremental_update", failing_update)
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
    benchmark._initialization = record(phases.INITIALIZATION_PHASE, 0, 1)

    with pytest.raises(RuntimeError, match="update failed"):
        execute_tpcdi_power_test(DuckDBTarget(), benchmark, warehouse(), {}, console=Console())

    assert benchmark._measured_phases is None
    assert not any(thread.name == "tpcdi-visibility" for thread in threading.enumerate())


def test_the_staging_directory_defaults_to_the_source_directory_and_can_be_named(tmp_path):
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path)
    assert benchmark.source_staging_dir == tmp_path / "source" / "digen"
    benchmark.source_staging_dir = tmp_path / "elsewhere"
    assert benchmark.source_staging_dir == Path(tmp_path / "elsewhere")
