import json
import subprocess
import sys
import time
from dataclasses import replace
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from benchbox.core.results import corpus_rule
from benchbox.core.results.execution_variant import read_requested_variant
from benchbox.core.results.integrity_validator import ResultIntegrityValidator
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.schema import build_result_payload
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.platforms import velox_native_share as share
from benchbox.validation.bundle import ValidationResult, _validate_tpcdi_evidence
from tests.fixtures.tpcdi_result import as_engine, complete_payload, native_manifest, open_tpcdi_status

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def execution(identifier, *nodes, plan="", status="COMPLETED", duration=1):
    return {
        "id": identifier,
        "status": status,
        "duration": duration,
        "planDescription": plan,
        "nodes": [{"nodeName": name} for name in nodes],
    }


class SparkUI:
    def __init__(self):
        self.executions = {}
        self.downloads = []
        self.running = {}

    def add(self, *executions):
        self.executions.update((item["id"], item) for item in executions)

    def __call__(self, path):
        if not path:
            return [{"id": "app"}]
        if "/sql?" in path:
            offset = int(path.rpartition("=")[2])
            for number in self.running:
                self.executions[number]["duration"] += 1
            listed = sorted(self.executions)[offset : offset + 200]
            return [{key: self.executions[number][key] for key in ("id", "status", "duration")} for number in listed]
        number = int(path.partition("/sql/")[2].partition("?")[0])
        self.downloads.append(number)
        return self.executions[number]


def marked(ui, log, number, phase):
    log.expect(f"mark-{phase}", phase)
    ui.add(execution(number, plan=f"Project [mark-{phase}]"))
    log.confirm(f"mark-{phase}")


@pytest.fixture
def settled(monkeypatch):
    monkeypatch.setattr(share, "_SETTLE_SECONDS", 0)


def test_the_share_counts_unrecognised_operators_and_leaves_out_wrappers_and_delta_log_reads():
    counted = share.count_operators(
        execution(
            1,
            "^ ProjectExecTransformer (3)",
            "ColumnarExchange",
            "Exchange",
            "SomethingNew",
            "VeloxColumnarToRow",
            "WholeStageCodegen (1)",
            "DeltaScanTransformer parquet db.table",
            "Scan parquet db.table",
            "Scan csv",
        )
    )

    assert (counted.native, sorted(counted.other)) == (
        3,
        ["Exchange", "Scan csv", "Scan parquet db.table", "SomethingNew"],
    )
    assert counted.share() == round(3 / 7, 4)
    assert (counted.native_scans, counted.spark_scans) == (1, 1)
    assert share.count_operators(execution(2, "Filter", plan="Location: /t/_delta_log")).share() is None


def test_metadata_in_a_mixed_plan_does_not_hide_table_fallback():
    counted = share.count_operators(
        execution(2, "Scan parquet _delta_log", "Scan parquet default.trade", plan="Location: /t/_delta_log")
    )
    assert counted.spark_scans == 1
    assert counted.other == {"Scan parquet default.trade": 1}


def test_many_pages_are_folded_without_retaining_each_statement(settled):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(*(execution(n, "DeltaScanTransformer") for n in range(2, 403)))
    marked(ui, log, 403, "audit")
    while log._tick():
        pass
    assert not log._pending
    ui.add(execution(404, "Scan parquet default.trade"))
    marked(ui, log, 405, "end")
    etl, audit = log.phases()
    assert (etl.native_scans, audit.spark_scans) == (401, 1)


def test_a_statement_is_read_only_after_its_duration_stops_growing(settled):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(execution(2, "Scan parquet default.trade"))
    ui.running = {2}
    marked(ui, log, 3, "audit")
    assert 2 not in ui.downloads
    ui.running = {}
    ui.add(execution(2, "DeltaScanTransformer", duration=90), execution(4, "DeltaScanTransformer"))
    marked(ui, log, 5, "end")
    etl, _ = log.phases()
    assert (etl.native_scans, etl.spark_scans) == (1, 0)


def test_a_finished_write_whose_plan_never_becomes_final_does_not_block_the_run(settled):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(*(execution(n, "DeltaScanTransformer", plan="isFinalPlan=false") for n in range(2, 900)))
    marked(ui, log, 900, "audit")
    ui.add(execution(901, "DeltaScanTransformer"))
    marked(ui, log, 902, "end")
    etl, _ = log.phases()
    assert etl.native_scans == 898


def test_history_dropped_by_spark_between_polls_does_not_hide_later_statements(settled):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(*(execution(n, "DeltaScanTransformer") for n in range(2, 901)))
    marked(ui, log, 901, "audit")
    while log._tick():
        pass
    for number in range(1, 700):
        del ui.executions[number]
    ui.add(*(execution(n, "Scan parquet default.trade") for n in range(902, 1300)))
    marked(ui, log, 1300, "end")
    _, audit = log.phases()
    assert audit.spark_scans == 398


def test_execution_deadline_fails_closed(settled, monkeypatch):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    monkeypatch.setattr(share, "_COLLECT_SECONDS", 0)
    try:
        with pytest.raises(TimeoutError, match="deadline"):
            marked(ui, log, 3, "audit")
    finally:
        log.close()


def test_a_burst_that_outlasts_one_deadline_is_finished_on_later_polls(settled, monkeypatch):
    ui = SparkUI()
    clock = SimpleNamespace(now=0.0, read_seconds=0)
    monkeypatch.setattr(share, "mono_time", lambda: clock.now)

    def fetch(path):
        if "/sql/" in path:
            clock.now += clock.read_seconds
        return ui(path)

    log = share.ExecutionLog(fetch, interval=0.001)
    marked(ui, log, 1, "etl")
    clock.read_seconds = share._COLLECT_SECONDS / 2
    ui.add(*(execution(n, "DeltaScanTransformer") for n in range(2, 12)))
    for _ in range(500):
        if log._through == 11 or log._failure:
            break
        time.sleep(0.01)
    clock.read_seconds = 0
    marked(ui, log, 12, "audit")
    marked(ui, log, 13, "end")

    etl, _ = log.phases()

    assert etl.native_scans == 10


def test_a_marker_does_not_spend_its_deadline_waiting_for_another_poll(settled, monkeypatch):
    ui = SparkUI()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(share, "mono_time", lambda: clock.now)
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    log.expect("mark-audit", "audit")
    ui.add(execution(2, plan="Project [mark-audit]"))
    waits = iter([share._COLLECT_SECONDS + 1])

    class BusyLock:
        def __enter__(self):
            clock.now += next(waits, 0)

        def __exit__(self, *_):
            return None

    log._collecting = BusyLock()
    try:
        log.confirm("mark-audit")
    finally:
        log.close()

    assert log.marks["audit"] == 2


@pytest.mark.parametrize("scan", ["Scan csv ", "ArrowFileScan csv "])
def test_a_delta_write_that_reads_csv_is_counted(scan):
    counted = share.count_operators(
        execution(
            2,
            "AppendDataExecV1",
            "HashAggregate",
            "FilterExecTransformer",
            scan,
            plan="Location: /t/_delta_log",
        )
    )

    assert (counted.native, counted.other.total()) == (1, 3)


def test_a_delta_log_replay_stays_out_of_the_share():
    counted = share.count_operators(
        execution(2, "HashAggregate", "Exchange", "Scan json ", "Scan parquet ", plan="Location: /t/_delta_log")
    )

    assert counted.share() is None


def test_a_burst_at_a_phase_change_is_finished_over_capped_ticks(settled, monkeypatch):
    ui, events = SparkUI(), []
    clock = SimpleNamespace(now=0.0, read_seconds=0)
    monkeypatch.setattr(share, "mono_time", lambda: clock.now)
    monkeypatch.setattr(share, "_MAX_READS", 3, raising=False)

    def fetch(path):
        events.append("r" if "/sql/" in path else "l")
        if "/sql/" in path:
            clock.now += clock.read_seconds
        return ui(path)

    log = share.ExecutionLog(fetch, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(*(execution(n, "DeltaScanTransformer") for n in range(2, 12)))
    clock.read_seconds = share._COLLECT_SECONDS / 2
    marked(ui, log, 12, "audit")
    marked(ui, log, 13, "end")
    events.clear()

    etl, _ = log.phases()

    assert etl.native_scans == 10
    assert max(map(len, "".join(events).split("l"))) <= 3


def test_the_shared_state_lock_is_free_while_the_spark_ui_is_read(settled):
    ui, held = SparkUI(), []

    def fetch(path):
        held.append(log._lock.locked())
        return ui(path)

    log = share.ExecutionLog(fetch, interval=60)
    marked(ui, log, 1, "etl")
    log.close()

    assert not any(held)


def test_a_finished_marker_is_confirmed_without_another_poll(settled):
    ui, listings = SparkUI(), []

    def fetch(path):
        if "/sql?" in path:
            listings.append(path)
        return ui(path)

    log = share.ExecutionLog(fetch, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(execution(2, "Filter"))
    listings.clear()

    marked(ui, log, 3, "audit")
    log.close()

    assert (len(listings), ui.downloads) == (1, [1, 3])


def records_first_seen_as(status, number, ui):
    pending = [status]

    def fetch(path):
        record = ui(path)
        if f"/sql/{number}?" in path and pending:
            return {**record, "status": pending.pop()}
        return record

    return fetch


def test_a_marker_whose_record_is_not_final_yet_is_read_again(settled):
    ui = SparkUI()
    log = share.ExecutionLog(records_first_seen_as("RUNNING", 3, ui), interval=60)
    marked(ui, log, 1, "etl")
    ui.add(execution(2, "DeltaScanTransformer"))

    marked(ui, log, 3, "audit")
    marked(ui, log, 4, "end")
    etl, audit = log.phases()

    assert (etl.native, etl.other.total(), audit.share()) == (1, 0, None)
    assert ui.downloads.count(3) == 2


def test_a_marker_whose_record_failed_fails_the_run(settled):
    ui = SparkUI()
    log = share.ExecutionLog(records_first_seen_as("FAILED", 3, ui), interval=60)
    marked(ui, log, 1, "etl")

    with pytest.raises(ValueError, match="execution 3"):
        marked(ui, log, 3, "audit")
    log.close()


def test_a_marker_behind_many_newer_statements_is_found_without_spending_the_tick(settled, monkeypatch):
    ui = SparkUI()
    clock = SimpleNamespace(now=0.0, read_seconds=0.0)
    monkeypatch.setattr(share, "mono_time", lambda: clock.now)

    def fetch(path):
        if "/sql/" in path:
            clock.now += clock.read_seconds
        return ui(path)

    log = share.ExecutionLog(fetch, interval=60)
    marked(ui, log, 1, "etl")
    ui.add(*(execution(n, "Filter") for n in range(3, 43)))
    ui.running = set(range(3, 43))
    clock.read_seconds = 0.6

    marked(ui, log, 2, "audit")
    log.close()

    assert log.marks["audit"] == 2


def test_a_poll_failure_after_a_slow_burst_still_fails_the_run(settled):
    ui, failed = SparkUI(), Event()
    broken = False

    def fetch(path):
        if broken:
            failed.set()
            raise ConnectionRefusedError("Spark UI is gone")
        return ui(path)

    log = share.ExecutionLog(fetch, interval=0.001)
    marked(ui, log, 1, "etl")
    broken = True
    assert failed.wait(5)

    with pytest.raises(ValueError, match="gone"):
        log.phases()


class SparkServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), SparkHandler)
        self.accepted = 0
        self.requests = []
        self.drops = set()

    def get_request(self):
        accepted = super().get_request()
        self.accepted += 1
        return accepted


class SparkHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.requests.append(self.path)
        if len(self.server.requests) in self.server.drops:
            self.close_connection = True
            return
        self.send_response(500 if self.path.endswith("/broken") else 200)
        self.send_header("Content-Length", "3")
        self.end_headers()
        self.wfile.write(b"[1]")

    def log_message(self, *_):
        return None


@pytest.fixture
def spark_server():
    server = SparkServer()
    thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def test_polling_reuses_one_connection_and_reconnects_once_after_a_drop(spark_server):
    fetch = share.http_fetch(f"http://127.0.0.1:{spark_server.server_port}")

    assert (fetch(""), fetch("/a")) == ([1], [1])
    assert (spark_server.accepted, spark_server.requests[-1]) == (1, "/api/v1/applications/a")

    spark_server.drops = {3}
    assert fetch("/b") == [1]
    assert (spark_server.accepted, len(spark_server.requests)) == (2, 4)

    spark_server.drops = {5, 6}
    with pytest.raises(RemoteDisconnected):
        fetch("/c")
    assert len(spark_server.requests) == 6

    with pytest.raises(OSError, match="500"):
        fetch("/broken")


def test_importing_the_hooks_does_not_load_pyspark():
    code = "import sys, benchbox.platforms.velox_tpcdi; print('pyspark' in sys.modules)"
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert loaded.stdout.strip() == "False", loaded.stderr


@pytest.mark.parametrize("fail_setup", [False, True])
def test_remote_reader_stops_only_its_own_connect_session(fail_setup):
    from unittest.mock import MagicMock

    from benchbox.platforms import velox_tpcdi

    reader, writer = MagicMock(), MagicMock()
    adapter = SimpleNamespace(spark_ui_url="ui", open_separate_session=lambda: reader)
    hooks = velox_tpcdi.VeloxTPCDIHooks(adapter)
    if fail_setup:
        reader.catalog.setCurrentDatabase.side_effect = ValueError("catalog unavailable")
        with pytest.raises(ValueError, match="catalog unavailable"):
            hooks.visibility_session(writer)
    else:
        hooks.visibility_session(writer).close()
    reader.stop.assert_called_once_with()
    writer.stop.assert_not_called()


def test_each_execution_is_downloaded_once_and_counted_in_its_phase(settled):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    ui.add(execution(3, "Filter"))
    marked(ui, log, 4, "etl")
    ui.add(execution(5, "FilterExecTransformer"), execution(6, "Filter", status="RUNNING"))
    marked(ui, log, 7, "audit")
    ui.add(execution(6, "Filter"), execution(8, "ProjectExecTransformer"))
    marked(ui, log, 9, "end")
    ui.add(execution(10, "Filter"))

    etl, audit = log.phases()

    assert (etl.share(), audit.share()) == (0.5, 1.0)
    assert len(ui.downloads) == len(set(ui.downloads))


def test_a_run_whose_executions_are_no_longer_retained_is_not_measured(settled):
    ui = SparkUI()
    log = share.ExecutionLog(ui, interval=60)
    marked(ui, log, 1, "etl")
    marked(ui, log, 3, "audit")
    marked(ui, log, 4, "end")

    with pytest.raises(ValueError, match="retained"):
        log.phases()


def test_a_spark_ui_that_does_not_show_this_run_is_not_measured(settled):
    ui = SparkUI()
    ui.add(execution(7, plan="Project [another run]"))
    log = share.ExecutionLog(ui, interval=60)
    log.expect("mark-etl", "etl")

    with pytest.raises(ValueError, match="another server"):
        log.confirm("mark-etl")


def test_a_failed_runs_executions_are_not_counted_in_the_next_run(settled, monkeypatch):
    pytest.importorskip("grpc")
    from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks
    from benchbox.platforms.velox_tpcdi import VeloxTPCDIHooks

    ui, numbers = SparkUI(), count(1)

    def execute(hooks, connection, sql, parameters=None):
        node = "Scan csv" if sql == "failed run" else "DeltaScanTransformer"
        ui.add(execution(next(numbers), node, plan=sql))

    monkeypatch.setattr(share, "http_fetch", lambda url: ui)
    monkeypatch.setattr(PySparkTPCDIHooks, "prepare_session", lambda self, connection: None)
    monkeypatch.setattr(VeloxTPCDIHooks, "execute", execute)
    hooks = VeloxTPCDIHooks(SimpleNamespace(spark_ui_url="ui"))
    hooks.prepare_session(None)
    hooks.execute(None, "failed run")
    hooks.prepare_session(None)
    hooks.execute(None, "load")
    hooks.audit_starting(None)
    hooks.execute(None, "check")
    hooks.audit_finished(None)

    engine = hooks.observed_engine({})
    assert engine["observed_native_share"] == {
        "etl": 1.0,
        "audit": 1.0,
        "etl_native_delta_scans": 1,
        "etl_fallback_scans": 0,
        "audit_native_delta_scans": 1,
        "audit_fallback_scans": 0,
        "table_scans": 1.0,
    }
    result = {"platform": {"name": "velox", "execution_engine": engine}, "config": {"mode": "sql"}}
    assert not corpus_rule.tpcdi_native_scan_problems(result)


def test_two_results_that_differ_only_in_the_native_share_are_the_same_configuration():
    def bundle(value):
        receipt = {
            "requested": "auto",
            "applied": None,
            "applied_class": None,
            "resolution": "platform_default",
            "observed": "mixed",
            "observed_source": "runtime_state",
            "observed_native_share": {"etl": value, "audit": value},
        }
        return {"platform": {"name": "Velox", "execution_engine": receipt}, "config": {"mode": "sql"}}

    assert read_requested_variant(bundle(0.77)) == read_requested_variant(bundle(0.97))


_MEASURED = {
    "etl": 0.9,
    "audit": 0.9,
    "etl_native_delta_scans": 9,
    "etl_fallback_scans": 1,
    "audit_native_delta_scans": 90,
    "audit_fallback_scans": 0,
    "table_scans": 0.99,
}


@pytest.mark.parametrize(
    ("engine", "refused"),
    [
        ({"observed": "mixed", "observed_native_share": _MEASURED}, False),
        ({"observed": "mixed", "observed_native_share": {"etl": 0.9, "audit": 0.9}}, True),
        (
            {
                "observed": "mixed",
                "observed_native_share": {**_MEASURED, "etl_native_delta_scans": 0, "table_scans": 0.989},
            },
            True,
        ),
        (
            {
                "observed": "mixed",
                "observed_native_share": {**_MEASURED, "etl_native_delta_scans": 8, "table_scans": 0.9899},
            },
            True,
        ),
        ({"observed": "mixed", "observed_native_share": {**_MEASURED, "table_scans": 1}}, True),
        ({"observed": "mixed", "observed_native_share": {**_MEASURED, "audit": 1.1}}, True),
        ({"observed": "mixed", "observed_native_share": {**_MEASURED, "etl": float("nan")}}, True),
        ({"observed": "not_captured"}, True),
        ({"observed": "mixed", "observed_native_share": {"etl": 0.9, "audit": None}}, True),
        (
            {"observed": "mixed", "observed_source": "explain", "observed_native_share": {"etl": 0.9, "audit": 0.9}},
            True,
        ),
        ({"observed": "standard", "observed_native_share": {"etl": 0.0, "audit": 0.0}}, True),
    ],
)
def test_every_consumer_refuses_a_velox_tpcdi_result_without_a_measured_share(engine, refused):
    data = {
        "benchmark": {"id": "tpcdi", "tpcdi": {}},
        "platform": {"name": "Velox", "execution_engine": {"observed_source": "runtime_state", **engine}},
        "config": {"mode": "sql"},
    }
    bundle = ValidationResult("result.json")
    _validate_tpcdi_evidence(data, bundle)
    checks: list = []
    ResultIntegrityValidator()._check_tpcdi_evidence(data, checks)

    for problems in (
        bundle.errors,
        [check.message for check in checks],
        corpus_rule.facts_from_result(data).tpcdi_problems or (),
    ):
        assert any("share of operators" in problem for problem in problems) is refused


def _as_a_run_builds_it(saved, directory):
    benchmark = TPCDIBenchmark(scale_factor=saved.scale_factor, output_dir=directory)
    benchmark._staging_manifest = native_manifest(saved.scale_factor)
    benchmark._power_evidence = (saved.tpcdi, saved.tpcdi_metrics, "PASSED")
    return benchmark.create_enhanced_benchmark_result(
        platform=saved.platform,
        query_results=saved.query_results,
        execution_metadata={"mode": "sql"},
        platform_info=saved.platform_info,
        validation_status="PASSED",
    )


@pytest.mark.parametrize(("native_share", "validation"), [(_MEASURED, "passed"), (None, "NOT_VALIDATED")])
def test_a_complete_velox_result_is_valid_only_with_a_measured_share_when_built_and_reloaded(
    tmp_path, monkeypatch, native_share, validation
):
    open_tpcdi_status(monkeypatch)
    payload = as_engine(complete_payload(native=True), "Velox", "sql")
    measured = {"observed": "mixed", "observed_source": "runtime_state", "observed_native_share": native_share}
    unmeasured = {"observed": "not_captured", "observed_source": "not_captured"}
    payload["platform"]["execution_engine"] = {
        "requested": "auto",
        "applied": None,
        "applied_class": None,
        "resolution": "platform_default",
        **(measured if native_share else unmeasured),
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    reloaded, _ = load_result_file(path)
    rebuilt = replace(reloaded)
    written = build_result_payload(rebuilt)
    live = _as_a_run_builds_it(reloaded, tmp_path)

    assert [reloaded.validation_status, rebuilt.validation_status] == [validation, validation]
    assert (live.validation_status == "PASSED") is (native_share is not None)
    assert (written["summary"]["validation"] == "passed") is (native_share is not None)
    assert (corpus_rule.tpcdi_evidence_problems(written) == ()) is (native_share is not None)


def test_engines_without_a_native_scan_minimum_need_no_share():
    result = {"platform": {"name": "Trino"}, "config": {"mode": "sql"}}
    assert corpus_rule.tpcdi_native_scan_problems(result) == ()
