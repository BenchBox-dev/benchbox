import json
import re
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.cost.integration import add_cost_estimation_to_results
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import LifecyclePhases, ValidationOptions, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.redshift_history import HISTORY_COLUMNS
from benchbox.security.credentials import CredentialManager
from benchbox.validation.bundle import ValidationResult, _validate_bundle
from tests.integration.platforms._redshift_cache_probe import CACHE_STEPS, MissingEvidence, ProbeError, run_cache_probe
from tests.unit.platforms.test_redshift_external_tables import PARQUET_INPUT, FakeRedshift, make_adapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

__all__ = ["make_adapter"]

PASSWORD = "redshift-password-sentinel"
VERSION = "PostgreSQL 8.0.2 Redshift 1.0.99999"

SCAN_COLUMNS = "source_type, returned_bytes, returned_rows, scanned_files, total_partitions, qualified_partitions"


class RecordingRedshift(FakeRedshift):
    planning_drift = 0
    scan_rows_arrive = True
    scan_figures_change = False
    scan_reads = 0
    summary_drift = 0
    summary_rows_drift = 0
    drift_only_filtered = False
    summary_error: str | None = None

    def __init__(self, *, cached: bool = False, scan_error: str | None = None):
        super().__init__()
        self.cached = cached
        self.cache_setting = "off"
        self.seen: set[str] = set()
        self.scan_error = scan_error
        self.answers: list[tuple[str, list]] = []
        self.q6_ids: list[int] = []
        self.db.execute(
            "CREATE TABLE sys_external_query_detail (query_id BIGINT, source_type VARCHAR, returned_bytes BIGINT, "
            "returned_rows BIGINT, scanned_files BIGINT, total_partitions INTEGER, qualified_partitions INTEGER)"
        )
        self.db.execute(
            "CREATE TABLE sys_query_history (session_id INTEGER, query_id BIGINT, result_cache_hit BOOLEAN, "
            "status VARCHAR, planning_time BIGINT, query_text VARCHAR, start_time TIMESTAMP, "
            "transaction_id BIGINT, end_time TIMESTAMP)"
        )
        self.db.execute(
            "CREATE TABLE svl_s3query_summary (xid BIGINT, pid INTEGER, starttime TIMESTAMP, endtime TIMESTAMP, "
            "s3_scanned_bytes BIGINT, s3_scanned_rows BIGINT, s3query_returned_bytes BIGINT)"
        )
        self.history: list[tuple] = []

    def execute(self, sql, args: tuple = ()):
        if sql == "SELECT version()":
            self.rows = [(VERSION,)]
        elif "pg_backend_pid" in sql:
            self.rows = [(42,)]
        elif "svl_s3query_summary" in sql and self.summary_error:
            raise PermissionError(self.summary_error)
        elif "sys_query_history" in sql and not args:
            self.rows = self.db.execute(sql).fetchall()
        elif sql.startswith("SET enable_result_cache_for_session"):
            self.cache_setting = sql.split()[-1].lower()
        elif "current_setting('enable_result_cache_for_session')" in sql:
            self.rows = [(self.cache_setting,)]
        elif "sys_query_history" in sql:
            assert args[0] == 42
            self.rows = list(self.history)
        elif "sys_external_query_detail" in sql:
            if self.scan_error:
                raise PermissionError(self.scan_error)
            self.scan_reads += 1
            rows = self.db.execute(sql).fetchall() if self.scan_rows_arrive else []
            if self.scan_figures_change:
                rows = [(query_id, scanned + self.scan_reads, *rest) for query_id, scanned, *rest in rows]
            self.rows = rows
        else:
            super().execute(sql, args)
            self._record(sql)

    def _planning_time(self, query_id):
        return query_id - 990

    def _first_segment_bytes(self, query_id):
        return query_id

    def _record(self, sql):
        query_id = 1000 + len(self.history)
        planning = self._planning_time(query_id)
        text, started = sql.replace("\n", "\\n")[:4000], datetime.now(timezone.utc).replace(tzinfo=None)
        values = {
            **dict.fromkeys(HISTORY_COLUMNS, 0),
            "query_id": query_id,
            "elapsed_time": query_id,
            "planning_time": planning,
            "execution_time": 80,
            "result_cache_hit": self.cached,
            "status": "success   ",
            "query_text": text,
            "start_time": started,
        }
        self.history.append(tuple(values[column] for column in HISTORY_COLUMNS))
        self.db.execute(
            "INSERT INTO sys_query_history VALUES (42, ?, ?, 'success   ', ?, ?, ?, ?, ?)",
            [query_id, self.cached, planning + self.planning_drift, text, started, query_id, started],
        )
        if "l_discount" in sql.lower() and "limit 1" not in sql.lower():
            self.answers.append((sql, self.rows))
            self.q6_ids.append(query_id)
            if not self.cached:
                self.db.execute(
                    f"INSERT INTO sys_external_query_detail (query_id, {SCAN_COLUMNS}) "
                    f"VALUES ({query_id}, 'S3', {self._first_segment_bytes(query_id)}, 10, 2, 0, 0), "
                    f"({query_id}, 'S3', 1024, 5, 1, 0, 0)"
                )
                drifts = "_filtered" in sql or not self.drift_only_filtered
                scanned = self._first_segment_bytes(query_id) + 1024 + self.summary_drift * drifts
                self.db.execute(
                    "INSERT INTO svl_s3query_summary VALUES (?, 42, ?, ?, ?, ?, 7)",
                    [query_id, started, started, scanned, 15 + self.summary_rows_drift * drifts],
                )


ROWS = {
    "region": 5,
    "nation": 25,
    "supplier": 100,
    "customer": 1500,
    "part": 2000,
    "partsupp": 8000,
    "orders": 15000,
    "lineitem": 60175,
}
MATCHING_ROW = {
    "l_quantity": "1",
    "l_discount": "(i % 9 + 2) / 100.0",
    "l_shipdate": "make_date((1992 + i % 7)::INT, 6, 1)",
}


def _seed_tables(session):
    benchmark = TPCHBenchmark(scale_factor=0.01)
    for table, rows in ROWS.items():
        for schema, price in (("main", 1_000_000), ("lake", 100)):
            values = {**MATCHING_ROW, "l_extendedprice": str(price)}
            columns = ", ".join(
                f"{values.get(column['name'].lower(), 'NULL')} AS {column['name'].lower()}"
                for column in benchmark.get_schema()[table]["columns"]
            )
            sql = f"SELECT {columns} FROM range({rows}) t(i)"
            if schema == "main":
                session.db.execute(f"CREATE TABLE {table} AS {sql}")
            else:
                session.register(schema, table, f"s3://owner/{table}", PARQUET_INPUT, {}, sql)
    session.executed.clear()


def _run_q6(make_adapter, tmp_path, session, *, table_mode="external", **adapter_attributes):
    adapter = make_adapter(database="warehouse", password=PASSWORD, table_mode=table_mode)
    for name, value in adapter_attributes.items():
        setattr(adapter, name, value)
    benchmark = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path / "absent")
    _seed_tables(session)

    def connect(**_):
        adapter.database_was_reused = True
        return session

    with (
        patch.object(adapter, "create_connection", side_effect=connect),
        patch.object(adapter, "_check_validation_failure", return_value=False),
        patch.object(adapter, "_get_provisioned_metadata_api", return_value={}),
        patch.object(adapter, "_get_serverless_metadata_api", return_value={}),
    ):
        return run_benchmark_lifecycle(
            BenchmarkConfig(
                name="tpch",
                display_name="TPC-H",
                scale_factor=0.01,
                test_execution_type="power",
                queries=["6"],
                options={
                    "table_mode": table_mode,
                    "seed": 42,
                    **({"data_organization": {"parts": 2}} if table_mode == "external" else {}),
                },
            ),
            None,
            None,
            platform_adapter=adapter,
            benchmark_instance=benchmark,
            phases=LifecyclePhases(generate=table_mode == "external", load=table_mode == "external", execute=True),
            validation_opts=ValidationOptions(),
            enable_resource_monitoring=False,
        )


def _measured(results):
    timings = [query["platform_timing"] for query in results.query_results if query["run_type"] == "measurement"]
    assert len(timings) == 3
    return timings


@pytest.mark.parametrize(
    ("session_options", "cache_hit", "scanned"),
    [
        pytest.param({}, False, True, id="scanned"),
        pytest.param({"cached": True}, True, False, id="cached"),
        pytest.param({"scan_error": "permission denied"}, False, False, id="scan-view-denied"),
    ],
)
def test_external_run_keeps_its_evidence_through_export_and_reload(
    make_adapter, tmp_path, session_options, cache_hit, scanned
):
    session = RecordingRedshift(**session_options)
    result = _run_q6(make_adapter, tmp_path, session)

    assert (result.successful_queries, result.failed_queries) == (3, 0)
    assert session.writes == []
    unqualified = re.compile(rf'\b(?:FROM|JOIN)\s+"?(?:{"|".join(ROWS)})\b', re.IGNORECASE)
    assert [sql for sql in session.executed if unqualified.search(sql)] == []
    assert session.answers
    for sql, answer in session.answers:
        native = session.db.execute(sql.replace('"lake".', "")).fetchall()
        assert float(native[0][0]) == pytest.approx(float(answer[0][0]) * 10_000)

    exporter = ResultExporter(output_dir=tmp_path / "out", anonymize=False)
    first = exporter.export_result(result, formats=["json"])["json"]
    text = first.read_text(encoding="utf-8")
    reloaded, exported = load_result_file(first)
    again = ResultExporter(output_dir=tmp_path / "again", anonymize=False).export_result(reloaded, formats=["json"])
    copied, _ = load_result_file(again["json"])

    assert PASSWORD not in text
    assert '"external_schema": "lake"' in text
    assert exported["platform"]["compute"]["cache_control"]["settings"] == {"enable_result_cache_for_session": "off"}
    for loaded in (reloaded, copied):
        timings = _measured(loaded)
        requests = [timing["requests"][0] for timing in timings]
        assert len(session.q6_ids) == 4
        assert [request["id"] for request in requests] == [str(query_id) for query_id in session.q6_ids[-3:]]
        assert {timing["cache_hit"] for timing in timings} == {cache_hit}
        for request in requests:
            fields, query_id = request["fields"], int(request["id"])
            figures = tuple(fields.get(f"external_scan_{name}") for name in ("bytes", "rows", "files"))
            assert figures == ((query_id + 1024, 15, 3) if scanned else (None, None, None))
            assert (fields["elapsed_time"], fields["planning_time"]) == (query_id, query_id - 990)
        cluster = {"node_type": "ra3.4xlarge", "number_of_nodes": 2}
        loaded.platform_info = {**loaded.platform_info, "cluster_info": cluster}
        payload = build_result_payload(add_cost_estimation_to_results(loaded))
        assert (payload["config"]["table_mode"], payload["config"]["external_format"]) == ("external", "parquet")
        assert "total_usd" not in payload.get("cost", {})
        assert any("Redshift Spectrum" in reason for reason in payload["normalized_cost"]["unavailability_reasons"])


@pytest.mark.parametrize(
    ("session_options", "faults", "cause"),
    [
        pytest.param(
            {"scan_error": "permission denied for arn:aws:iam::123456789012:role/owner"},
            {},
            "could not be read (PermissionError)",
            id="unreadable",
        ),
        pytest.param({}, {"scan_rows_arrive": False}, "had no rows for the query in time", id="not-arrived"),
        pytest.param({}, {"scan_figures_change": True}, "figures were still changing", id="changing"),
        pytest.param({"cached": True}, {"scan_rows_arrive": False}, None, id="cache-hit"),
    ],
)
def test_written_result_says_why_external_scan_figures_are_missing(
    make_adapter, tmp_path, monkeypatch, session_options, faults, cause
):
    monkeypatch.setattr("benchbox.platforms.redshift.REDSHIFT_HISTORY_RETRY_DELAY_SECONDS", 0)
    session = RecordingRedshift(**session_options)
    for name, value in faults.items():
        setattr(session, name, value)
    result = _run_q6(make_adapter, tmp_path, session)
    monkeypatch.setenv("BENCHBOX_MACHINE_ID_SALT", "x" * 64)
    exporter = ResultExporter(output_dir=tmp_path / "out", anonymize=True)
    text = exporter.export_result(result, formats=["json"])["json"].read_text(encoding="utf-8")
    payload = json.loads(text)
    timings = [query["platform_timing"] for query in payload["queries"] if query["run_type"] == "measurement"]

    assert len(timings) == 3
    assert {timing["status"] for timing in timings} == {"valid"}
    assert all(timing["requests"][0]["id"] for timing in timings)
    assert "123456789012" not in text
    verdict = ValidationResult("run")
    _validate_bundle(payload, verdict)
    scan_errors = [error for error in verdict.errors if "have no scan figures" in error]
    if cause is None:
        assert [timing.get("reason") for timing in timings] == [None] * 3
        assert scan_errors == []
    else:
        assert all(cause in timing["reason"] for timing in timings)
        (message,) = scan_errors
        assert message.startswith("3 measured Redshift queries on external tables") and cause in message


class ClockedRedshift(RecordingRedshift):
    seconds = 0.0
    lookups = 0

    def execute(self, sql, args: tuple = ()):
        super().execute(sql, args)
        if "sys_" in sql:
            self.lookups += 1
            self.seconds += 100
        elif "l_discount" in sql.lower():
            self.seconds += 1


@pytest.mark.parametrize(
    ("adapter_attributes", "collects"),
    [
        pytest.param({}, True, id="deferred"),
        pytest.param({"platform_history_deferrable": False}, False, id="never-deferred"),
        pytest.param({"platform_timing_source": None}, False, id="no-platform-history"),
    ],
)
def test_power_phase_duration_leaves_out_evidence_collection(
    make_adapter, tmp_path, monkeypatch, adapter_attributes, collects
):
    session = ClockedRedshift()
    monkeypatch.setattr("benchbox.utils.clock.perf_counter", lambda: session.seconds)
    result = _run_q6(make_adapter, tmp_path, session, **adapter_attributes)

    payload = build_result_payload(result)
    assert len(session.q6_ids) == 4
    assert [query["ms"] for query in payload["queries"]] == [1000.0] * 4
    assert payload["phases"]["power_test"]["duration_ms"] == 4000
    assert (session.lookups > 0) is collects
    assert payload["run"]["total_duration_ms"] == 4000 + 100_000 * session.lookups


def _export_reload_export(result, tmp_path):
    first = ResultExporter(output_dir=tmp_path / "out", anonymize=False).export_result(result, formats=["json"])["json"]
    reloaded, _ = load_result_file(first)
    again = ResultExporter(output_dir=tmp_path / "again", anonymize=False).export_result(reloaded, formats=["json"])
    return reloaded, json.loads(again["json"].read_text(encoding="utf-8"))


def test_native_run_returns_the_native_answer_through_export_and_reload(make_adapter, tmp_path):
    session = RecordingRedshift()
    result = _run_q6(make_adapter, tmp_path, session, table_mode="native")
    reloaded, payload = _export_reload_export(result, tmp_path)

    assert (result.successful_queries, result.failed_queries) == (3, 0)
    assert session.writes == []
    assert len(session.answers) == 4
    for sql, answer in session.answers:
        external = session.db.execute(sql.replace('"lineitem"', '"lake"."lineitem"'))
        assert float(answer[0][0]) == pytest.approx(float(external.fetchone()[0]) * 10_000)
    assert "external_format" not in payload["config"]
    assert [str(query_id) for query_id in session.q6_ids[-3:]] == [
        timing["requests"][0]["id"] for timing in _measured(reloaded)
    ]


def test_cli_runs_external_tpch_on_the_external_data(make_adapter, tmp_path, monkeypatch):
    session = RecordingRedshift()
    _seed_tables(session)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "out"))
    saved = {"host": "test.redshift.amazonaws.com", "username": "reader", "password": PASSWORD}
    arguments = "run --platform redshift --benchmark tpch --scale 0.01 --phases load,power --queries 6"
    arguments += " --table-mode external --seed 42 --non-interactive --platform-option external_schema=lake"
    arguments += " --acknowledge-billable-platform"
    with (
        patch("benchbox.security.credentials.CredentialManager.get_platform_credentials", return_value=saved),
        patch.object(RedshiftAdapter, "create_connection", return_value=session),
        patch.object(RedshiftAdapter, "_get_provisioned_metadata_api", return_value={}),
        patch.object(RedshiftAdapter, "_get_serverless_metadata_api", return_value={}),
        patch("benchbox.core.platform_registry.PlatformRegistry.is_platform_available", return_value=True),
        patch("benchbox.utils.runtime_env._get_installed_version", return_value="2.1.0"),
    ):
        run = CliRunner().invoke(cli, arguments.split())

    assert run.exit_code == 0, run.output
    assert session.writes == []
    assert len(session.answers) == 4
    for sql, answer in session.answers:
        native = session.db.execute(sql.replace('"lake".', "")).fetchone()
        assert float(native[0]) == pytest.approx(float(answer[0][0]) * 10_000)

    exported = next((tmp_path / "out").rglob("tpch_*_redshift_*.json"))
    reloaded, payload = _export_reload_export(load_result_file(exported)[0], tmp_path / "copies")
    assert payload["platform"]["deployment"]["service_model"] == "provisioned"
    assert payload["platform"]["version"] == VERSION
    first = json.loads(exported.read_text(encoding="utf-8"))["config"]
    assert {key: first.get(key) for key in ("table_mode", "external_format", "seed")} == {
        "table_mode": "external",
        "external_format": "parquet",
        "seed": 42,
    }
    assert reloaded.platform_info["version"] == VERSION


def test_requested_live_probe_fails_when_no_driver_is_installed(monkeypatch, tmp_path):
    from tests.integration.platforms import test_redshift_external_live as live

    monkeypatch.setenv(live.PROBE_VARIABLE, "lake.lineitem.l_discount")
    monkeypatch.setattr(live, "_get_redshift_credentials", lambda: {"host": "h", "username": "u", "password": "p"})
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", None)
    monkeypatch.setattr("benchbox.platforms.redshift.psycopg", None, raising=False)
    monkeypatch.setattr(
        "benchbox.platforms.redshift.check_platform_dependencies", lambda *_: (False, ["redshift-connector"])
    )
    try:
        with pytest.raises(ImportError, match="redshift"):
            live.test_cache_and_scan_evidence_match_redshift_history(monkeypatch, tmp_path, None)
    except pytest.skip.Exception as skipped:
        pytest.fail(f"the requested probe skipped: {skipped}")


def test_live_probe_does_not_replace_the_saved_login(make_adapter, tmp_path, monkeypatch):
    from tests.integration.platforms import test_redshift_external_live as live

    saved = tmp_path / "home" / ".benchbox" / "credentials.yaml"
    saved.parent.mkdir(parents=True)
    saved.write_text(
        "redshift:\n  host: test.redshift.amazonaws.com\n  username: reader\n  password: kept\n", encoding="utf-8"
    )
    saved.chmod(0o600)
    original = saved.read_bytes()
    monkeypatch.setenv("HOME", str(saved.parents[1]))
    monkeypatch.setenv("USERPROFILE", str(saved.parents[1]))
    monkeypatch.setenv(live.PROBE_VARIABLE, "lake.lineitem.l_discount")
    session = CachingRedshift()
    session.register("lake", "lineitem", "s3://owner/lineitem", PARQUET_INPUT, {}, "SELECT 17 AS l_discount")

    def save_a_login(**_):
        manager = CredentialManager()
        manager.set_platform_credentials("redshift", {"host": "probe-host"})
        manager.save_credentials()
        return session

    temporary = tmp_path / "temporary"
    temporary.mkdir()
    disabled = SimpleNamespace(disabled=nullcontext)
    with patch.object(RedshiftAdapter, "create_connection", side_effect=save_a_login):
        live.test_cache_and_scan_evidence_match_redshift_history(monkeypatch, temporary, disabled)

    assert saved.read_bytes() == original
    assert (temporary / ".benchbox" / "credentials.yaml").exists()


def test_shared_results_hide_where_external_data_lives(make_adapter, tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHBOX_MACHINE_ID_SALT", "x" * 64)
    result = _run_q6(make_adapter, tmp_path, RecordingRedshift())
    result.platform_storage = {
        **result.platform_storage,
        "external_schema": "acme_lake",
        "iceberg_metadata_locations": {"orders": "s3://acme-bucket/finance/orders/metadata/1.metadata.json"},
    }

    private, public = (
        ResultExporter(output_dir=tmp_path / name, anonymize=anonymize)
        .export_result(result, formats=["json"])["json"]
        .read_text(encoding="utf-8")
        for name, anonymize in (("private", False), ("public", True))
    )

    assert "acme_lake" in private and "s3://acme-bucket" in private
    assert "acme" not in public
    assert '"table_format": "parquet"' in public


class CachingRedshift(RecordingRedshift):
    ignores_setting = False
    never_caches = False
    planned = True
    bytes_vary = False

    def _first_segment_bytes(self, query_id):
        return query_id if self.bytes_vary else 4096

    def _planning_time(self, query_id):
        return super()._planning_time(query_id) if self.planned else 0

    def _record(self, sql):
        enabled = self.ignores_setting or self.cache_setting == "on"
        self.cached = enabled and sql in self.seen and not self.never_caches
        self.seen.add(sql)
        super()._record(sql)


def _probe(make_adapter, session):
    session.register("lake", "lineitem", "s3://owner/lineitem", PARQUET_INPUT, {}, "SELECT 17 AS l_discount")
    return run_cache_probe(make_adapter(), session, "lineitem", "l_discount")


def test_cache_probe_confirms_hits_and_scans(make_adapter, capsys):
    session = CachingRedshift()
    steps = _probe(make_adapter, session)

    assert [step["setting"] for step in steps] == [*CACHE_STEPS, "off"]
    assert [step["cache_hit"] for step in steps] == [False, False, True, True, True, False, False]
    assert [step["scanned_bytes"] for step in steps] == [None if step["cache_hit"] else 5120 for step in steps]
    assert [step["scanned_rows"] for step in steps] == [None if step["cache_hit"] else 15 for step in steps]
    assert [step["planning_us"] for step in steps] == [step["query_id"] - 990 for step in steps]
    assert {step["answer"] for step in steps} == {(17,)}
    assert session.answers[-1][0].endswith("WHERE l_discount > 0")
    assert "NO second source" not in capsys.readouterr().out
    assert session.writes == []


def test_cache_probe_prints_a_filtered_row_difference_without_failing(make_adapter, capsys):
    session = CachingRedshift()
    session.drift_only_filtered, session.summary_rows_drift = True, 5

    assert len(_probe(make_adapter, session)) == 7
    output = capsys.readouterr().out
    assert "step 7: the filtered query's row counts differ" in output
    assert "reported 15 scanned rows and SVL_S3QUERY_SUMMARY says 20" in output


def test_cache_probe_says_when_serverless_has_no_second_source(make_adapter, capsys):
    session = CachingRedshift()
    session.summary_error = "SVL views are not available on Serverless"
    session.register("lake", "lineitem", "s3://owner/lineitem", PARQUET_INPUT, {}, "SELECT 17 AS l_discount")
    adapter = make_adapter(host="group.123456789012.us-east-1.redshift-serverless.amazonaws.com")

    assert len(run_cache_probe(adapter, session, "lineitem", "l_discount")) == 7
    assert "scan bytes and rows have NO second source" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ({"ignores_setting": True}, "cache was used while it was off"),
        ({"never_caches": True}, "no step with the cache on"),
        ({"scan_error": "permission denied"}, "permission denied"),
        ({"planning_drift": 1}, "microseconds of planning but the history says"),
        ({"planned": False}, "no planning time for any step"),
        ({"summary_drift": 1}, "SVL_S3QUERY_SUMMARY says 5121 bytes"),
        ({"summary_drift": 1, "drift_only_filtered": True}, "step 7: .*SVL_S3QUERY_SUMMARY says 5121 bytes"),
        ({"summary_rows_drift": 5}, "step 1: .*SVL_S3QUERY_SUMMARY says 5120 bytes and 20 rows"),
        ({"summary_error": "permission denied"}, r"SVL_S3QUERY_SUMMARY could not be read \(PermissionError\)"),
        ({"bytes_vary": True}, "scanned different byte totals"),
    ],
)
def test_cache_probe_stops_on_inconsistent_evidence(make_adapter, monkeypatch, fault, message):
    monkeypatch.setattr("tests.integration.platforms._redshift_cache_probe.HISTORY_WAIT_SECONDS", 0)
    session = CachingRedshift()
    for name, value in fault.items():
        setattr(session, name, value)
    with pytest.raises((ProbeError, PermissionError), match=message):
        _probe(make_adapter, session)


PROBE_RUNS = "FROM sys_query_history WHERE query_text LIKE '%l_discount%'"
NTH_RUN = f"query_id = (SELECT query_id {PROBE_RUNS} ORDER BY query_id LIMIT 1 OFFSET {{}})"


@pytest.mark.parametrize(
    ("contradiction", "error", "message"),
    [
        pytest.param(f"DELETE {PROBE_RUNS} AND {NTH_RUN.format(1)}", MissingEvidence, "holds 6 of the 7", id="missing"),
        pytest.param(
            f"INSERT INTO sys_query_history SELECT session_id, 1, result_cache_hit, status, planning_time, "
            f"query_text, start_time, transaction_id, end_time {PROBE_RUNS} AND {NTH_RUN.format(0)}",
            ProbeError,
            "holds 8 of the 7",
            id="extra",
        ),
        pytest.param(
            f"UPDATE sys_query_history SET session_id = 7 WHERE {NTH_RUN.format(5)}",
            MissingEvidence,
            "holds 6 of the 7",
            id="other-session",
        ),
        pytest.param(
            f"UPDATE sys_query_history SET query_id = 77 WHERE {NTH_RUN.format(2)}",
            ProbeError,
            r"step 3: BenchBox reported query \d+ but the session history says 77",
            id="wrong-id",
        ),
        pytest.param(
            f"UPDATE sys_query_history SET start_time = start_time + INTERVAL 1 DAY WHERE {NTH_RUN.format(0)}",
            ProbeError,
            "step 1: BenchBox reported query",
            id="wrong-order",
        ),
        pytest.param(
            f"UPDATE sys_query_history SET status = 'failed' WHERE {NTH_RUN.format(3)}",
            ProbeError,
            "step 4: the session history reports status failed",
            id="failed",
        ),
        pytest.param(
            f"UPDATE sys_query_history SET result_cache_hit = NULL WHERE {NTH_RUN.format(0)}",
            MissingEvidence,
            "step 1: the session history does not say whether the cache was used",
            id="unknown-cache-state",
        ),
        pytest.param(
            f"UPDATE sys_query_history SET result_cache_hit = NOT result_cache_hit WHERE {NTH_RUN.format(2)}",
            ProbeError,
            "step 3: BenchBox reported cache_hit=True but the session history says False",
            id="wrong-cache-state",
        ),
        pytest.param(
            f"INSERT INTO sys_external_query_detail SELECT query_id, 'S3', 512, 1, 1, 0, 0 {PROBE_RUNS} "
            f"AND {NTH_RUN.format(2)}",
            ProbeError,
            "step 3: a cache hit scanned 512 bytes",
            id="hit-with-scan",
        ),
        pytest.param(
            f"DELETE FROM sys_external_query_detail WHERE {NTH_RUN.format(1)}",
            MissingEvidence,
            "step 2: no scanned bytes were recorded for a cache miss",
            id="miss-without-scan",
        ),
        pytest.param(
            f"UPDATE sys_external_query_detail SET returned_bytes = returned_bytes + 1 WHERE {NTH_RUN.format(1)}",
            ProbeError,
            r"step 2: BenchBox reported \d+ scanned bytes but the scan detail says",
            id="wrong-scan",
        ),
        pytest.param(
            f"UPDATE sys_external_query_detail SET returned_rows = returned_rows + 1 WHERE {NTH_RUN.format(1)}",
            ProbeError,
            r"step 2: BenchBox reported 15 scanned rows but the scan detail says",
            id="wrong-scan-rows",
        ),
        pytest.param(
            "DELETE FROM svl_s3query_summary",
            MissingEvidence,
            "step 1: SVL_S3QUERY_SUMMARY holds no scan of this query",
            id="no-summary",
        ),
    ],
)
def test_cache_probe_reads_the_session_history_itself(make_adapter, monkeypatch, contradiction, error, message):
    monkeypatch.setattr("benchbox.platforms.redshift.REDSHIFT_HISTORY_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr("tests.integration.platforms._redshift_cache_probe.HISTORY_WAIT_SECONDS", 0)
    session = CachingRedshift()
    adapter = make_adapter()
    session.register("lake", "lineitem", "s3://owner/lineitem", PARQUET_INPUT, {}, "SELECT 17 AS l_discount")
    execute_query, runs = adapter.execute_query, []

    def contradict_after_the_last_step(connection, query, query_id):
        result = execute_query(connection, query, query_id)
        runs.append(result)
        if len(runs) == len(CACHE_STEPS) + 1:
            session.db.execute(contradiction)
        return result

    with (
        patch.object(adapter, "execute_query", side_effect=contradict_after_the_last_step),
        pytest.raises(ProbeError, match=message) as raised,
    ):
        run_cache_probe(adapter, session, "lineitem", "l_discount")
    assert type(raised.value) is error


@pytest.mark.parametrize(
    ("change", "error", "message"),
    [
        (lambda timing: timing["requests"][0]["fields"].update(external_scan_bytes=512), ProbeError, "hit scanned 512"),
        (lambda timing: timing.pop("cache_hit"), MissingEvidence, "BenchBox does not say whether the cache was used"),
        (lambda timing: timing["requests"][0].pop("id"), MissingEvidence, "BenchBox matched no query history"),
    ],
)
def test_cache_probe_checks_what_benchbox_reports_for_a_hit(make_adapter, change, error, message):
    session = CachingRedshift()
    adapter = make_adapter()
    session.register("lake", "lineitem", "s3://owner/lineitem", PARQUET_INPUT, {}, "SELECT 17 AS l_discount")
    execute_query = adapter.execute_query

    def misreport(connection, query, query_id):
        result = execute_query(connection, query, query_id)
        if result["platform_timing"].get("cache_hit"):
            change(result["platform_timing"])
        return result

    with (
        patch.object(adapter, "execute_query", side_effect=misreport),
        pytest.raises(ProbeError, match=message) as raised,
    ):
        run_cache_probe(adapter, session, "lineitem", "l_discount")
    assert type(raised.value) is error


def test_cache_probe_waits_for_late_history(make_adapter, monkeypatch):
    from tests.integration.platforms import _redshift_cache_probe as probe

    session = CachingRedshift()
    waits = []

    def arrive(seconds):
        waits.append(seconds)
        session.db.execute("INSERT INTO sys_query_history SELECT * FROM late")

    monkeypatch.setattr(probe, "time", SimpleNamespace(sleep=arrive))
    adapter = make_adapter()
    session.register("lake", "lineitem", "s3://owner/lineitem", PARQUET_INPUT, {}, "SELECT 17 AS l_discount")
    execute_query, runs = adapter.execute_query, []

    def hide_the_last_step(connection, query, query_id):
        runs.append(execute_query(connection, query, query_id))
        if len(runs) == len(CACHE_STEPS) + 1:
            session.db.execute(f"CREATE TABLE late AS SELECT * {PROBE_RUNS} AND {NTH_RUN.format(5)}")
            session.db.execute(f"DELETE {PROBE_RUNS} AND {NTH_RUN.format(5)}")
        return runs[-1]

    with patch.object(adapter, "execute_query", side_effect=hide_the_last_step):
        assert len(run_cache_probe(adapter, session, "lineitem", "l_discount")) == 7
    assert len(waits) == 1


def test_requested_live_probe_fails_without_credentials(monkeypatch):
    from tests.integration.platforms import test_redshift_external_live as live

    def no_credentials():
        pytest.skip("no credentials")

    monkeypatch.setattr(live, "_get_redshift_credentials", no_credentials)
    with pytest.raises(pytest.fail.Exception, match="cannot run: no credentials"):
        live.requested_credentials()
