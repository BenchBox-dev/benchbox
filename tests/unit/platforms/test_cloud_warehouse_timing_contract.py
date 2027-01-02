from __future__ import annotations

import functools
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

import duckdb
import pytest

from benchbox.core.results.fetch_mode import ConversionClock
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY
from benchbox.core.results.timing_fields import platform_timing_problems
from benchbox.platforms.redshift_history import HISTORY_COLUMNS

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SETUP_DELAY_SECONDS = 0.05
_scan_database = functools.cache(duckdb.connect)


class _SnowflakeCursor:
    def __init__(self, statement_ids, history_rows=(), slow_prefix="ALTER SESSION"):
        self.statement_ids = statement_ids
        self.history_rows = list(history_rows)
        self.slow_prefix = slow_prefix
        self.executed = []
        self.sfqid = None
        self._last = ""

    def execute(self, sql, *args, **kwargs):
        self._last = sql
        self.executed.append(sql)
        if sql.startswith(self.slow_prefix):
            time.sleep(SETUP_DELAY_SECONDS)
        self.sfqid = self.statement_ids.get(sql)

    def fetchall(self):
        if "QUERY_HISTORY" in self._last:
            return self.history_rows
        return [(1, "a"), (2, "b")]

    def fetchone(self):
        return None

    def close(self):
        pass


@pytest.fixture
def snowflake_adapter():
    with (
        patch("benchbox.platforms.snowflake.snowflake"),
        patch("benchbox.platforms.snowflake.check_platform_dependencies", return_value=(True, [])),
    ):
        from benchbox.platforms.snowflake import SnowflakeAdapter

        yield SnowflakeAdapter(account="acct", username="user", password="pw", compute_resource="WH", database="DB")


class TestSnowflakeTimingContract:
    def test_declares_method_two_and_history_source(self, snowflake_adapter):
        assert snowflake_adapter.timing_method == TIMING_METHOD_QUERY_ONLY
        assert snowflake_adapter.platform_timing_source == "snowflake.query_history"
        assert snowflake_adapter.platform_timing_definition == "server_complete"

    def test_tag_setup_is_outside_timer_and_history_is_by_statement_id(self, snowflake_adapter):
        history = [("sfqid-1", 1200, 200, 900, 50, 0, 0, 0, 4096, 2)]
        cursor = _SnowflakeCursor({"SELECT 1": "sfqid-1"}, history)
        connection = Mock()
        connection.cursor.return_value = cursor

        clock = ConversionClock().start()
        try:
            result = snowflake_adapter.execute_query(connection, "SELECT 1", "Q1")
        finally:
            excluded = clock.finish()

        assert result["status"] == "SUCCESS"
        assert result["execution_time_seconds"] < SETUP_DELAY_SECONDS
        assert excluded >= SETUP_DELAY_SECONDS
        assert result["request_count"] == 1
        assert result["result_bytes"] > 0
        lookups = [sql for sql in cursor.executed if "QUERY_HISTORY" in sql]
        assert lookups
        assert all("QUERY_ID IN ('sfqid-1')" in sql and "QUERY_TAG" not in sql for sql in lookups)
        timing = result["platform_timing"]
        assert timing["source"] == "snowflake.query_history"
        assert timing["status"] in {"valid", "suspect"}
        assert timing["platform_ms"] == 1200
        assert timing["queue_ms"] == 50
        assert timing["compile_ms"] == 200
        assert timing["exec_ms"] == 900
        assert timing["requests"][0]["id"] == "sfqid-1"
        assert timing["requests"][0]["fields"]["TOTAL_ELAPSED_TIME"] == 1200
        assert result["query_statistics"]["retrieval_attempts"] == 1 or "note" in result["query_statistics"]

    def test_a_statement_without_an_id_withholds_the_query_statistics(self, snowflake_adapter):
        history = [("id-2", 1200, 200, 900, 50, 0, 0, 0, 4096, 2)]
        connection = Mock()
        connection.cursor.return_value = _SnowflakeCursor({"SELECT 2": "id-2"}, history)

        result = snowflake_adapter.execute_query(connection, "SELECT 1; SELECT 2", "Q1")

        assert result["status"] == "SUCCESS"
        assert result["query_statistics"] == {"statements_without_statistics": 1}

    def test_explicit_transaction_records_begin_statements_and_commit(self, snowflake_adapter):
        ids = {"BEGIN": "id-b", "SELECT 1": "id-1", "SELECT 2": "id-2", "COMMIT": "id-c"}
        cursor = _SnowflakeCursor(ids, history_rows=[])
        connection = Mock()
        connection.cursor.return_value = cursor

        with patch.object(snowflake_adapter, "fetch_platform_timings", return_value={}):
            result = snowflake_adapter.execute_query(connection, "SELECT 1; SELECT 2", "Q2")

        assert result["status"] == "SUCCESS"
        assert result["request_count"] == 4
        kinds = [(entry["kind"], entry["id"]) for entry in result["platform_timing"]["requests"]]
        assert kinds == [("begin", "id-b"), ("query", "id-1"), ("query", "id-2"), ("commit", "id-c")]

    def test_history_lag_is_retried_within_bounded_budget(self, snowflake_adapter, monkeypatch):
        cursor = _SnowflakeCursor({})
        rows = [("sfqid-9", 10, 1, 2, 0, 0, 0, 0, 0, 0)]
        batches = iter([[], rows])
        cursor.fetchall = lambda: next(batches)
        connection = Mock()
        connection.cursor.return_value = cursor

        monkeypatch.setattr("benchbox.platforms.snowflake.SNOWFLAKE_HISTORY_RETRY_DELAY_SECONDS", 0.0)
        found = snowflake_adapter.fetch_platform_timings(connection, ["sfqid-9"])

        assert found["sfqid-9"].platform_ms == 10

    def test_unsafe_statement_ids_are_never_interpolated(self, snowflake_adapter):
        connection = Mock()
        assert snowflake_adapter.fetch_platform_timings(connection, ["x'; DROP TABLE t; --"]) == {}
        connection.cursor.assert_not_called()


class TestSnowparkConnectTimingContract:
    def test_declares_method_two_without_platform_source(self):
        with patch("benchbox.platforms.snowpark_connect.check_platform_dependencies", return_value=(True, [])):
            from benchbox.platforms.snowpark_connect import SnowparkConnectAdapter

            assert SnowparkConnectAdapter.timing_method == TIMING_METHOD_QUERY_ONLY
            assert SnowparkConnectAdapter.platform_timing_source is None

    def test_execute_counts_the_sql_and_collect_requests_and_result_bytes(self):
        with patch("benchbox.platforms.snowpark_connect.check_platform_dependencies", return_value=(True, [])):
            from benchbox.platforms.snowpark_connect import SnowparkConnectAdapter

            adapter = SnowparkConnectAdapter.__new__(SnowparkConnectAdapter)
            adapter._query_count = 0
            adapter._total_execution_time_seconds = 0.0
            adapter._session = None
            session = Mock()
            session.sql.return_value.collect.return_value = [(1, "a"), (2, "b")]
            with patch.object(
                SnowparkConnectAdapter,
                "_build_query_result_with_validation",
                side_effect=lambda **kwargs: {"status": "SUCCESS", **kwargs.get("timing_fields", {})},
            ):
                result = adapter.execute_query(session, "SELECT 1", "Q1")

        assert result["request_count"] == 2
        assert result["result_bytes"] > 0
        assert "platform_timing" not in result


@pytest.fixture
def bigquery_adapter():
    with (
        patch("benchbox.platforms.bigquery.bigquery", MagicMock()),
        patch("benchbox.platforms.bigquery.storage", MagicMock()),
        patch("benchbox.platforms.bigquery.service_account", MagicMock()),
        patch("benchbox.platforms.bigquery.google_auth", MagicMock()),
        patch("benchbox.platforms.bigquery.check_platform_dependencies", return_value=(True, [])),
    ):
        from benchbox.platforms.bigquery import BigQueryAdapter

        yield BigQueryAdapter(project_id="p", dataset_id="d")


def _bigquery_job(job_id="job-1", created=0.0, started=0.2, ended=1.5):
    def moment(seconds):
        return None if seconds is None else datetime.fromtimestamp(seconds, tz=timezone.utc)

    job = Mock()
    job.job_id = job_id
    job.created = moment(created)
    job.started = moment(started)
    job.ended = moment(ended)
    job.slot_millis = 4000
    job.total_bytes_processed = 1000
    job.total_bytes_billed = 10485760
    job.cache_hit = False
    return job


class TestBigQueryTimingContract:
    def test_declares_method_two_and_job_source(self, bigquery_adapter):
        assert bigquery_adapter.timing_method == TIMING_METHOD_QUERY_ONLY
        assert bigquery_adapter.platform_timing_source == "bigquery.jobs"
        assert bigquery_adapter.platform_timing_definition == "server_complete"

    def test_execute_records_job_id_and_job_lookup_by_id(self, bigquery_adapter):
        client = Mock()
        job = _bigquery_job()
        job.result.return_value = [(1, "a"), (2, "b")]
        client.query.return_value = job
        client.get_job.return_value = _bigquery_job()

        result = bigquery_adapter.execute_query(client, "SELECT 1", "Q1")

        assert result["status"] == "SUCCESS"
        assert result["request_count"] == 1
        assert result["result_bytes"] > 0
        client.get_job.assert_called_once_with("job-1")
        timing = result["platform_timing"]
        assert timing["platform_ms"] == pytest.approx(1500.0)
        assert timing["queue_ms"] == pytest.approx(200.0)
        assert timing["exec_ms"] == pytest.approx(1300.0)
        assert timing["cache_hit"] is False
        assert timing["requests"][0]["id"] == "job-1"
        assert timing["requests"][0]["fields"]["totalSlotMs"] == 4000
        assert timing["requests"][0]["fields"]["totalBytesBilled"] == 10485760

    def test_translation_is_outside_timer(self, bigquery_adapter):
        client = Mock()
        job = _bigquery_job()
        job.result.return_value = [(1,)]
        client.query.return_value = job
        client.get_job.return_value = _bigquery_job()

        def slow_translation(sql):
            time.sleep(SETUP_DELAY_SECONDS)
            return sql

        clock = ConversionClock().start()
        try:
            with patch.object(bigquery_adapter, "_apply_safe_division", side_effect=slow_translation):
                result = bigquery_adapter.execute_query(client, "SELECT 1", "Q1")
        finally:
            excluded = clock.finish()

        assert result["execution_time_seconds"] < SETUP_DELAY_SECONDS
        assert excluded >= SETUP_DELAY_SECONDS

    def test_unfinished_job_history_is_retried_then_raises_into_unavailable(self, bigquery_adapter, monkeypatch):
        client = Mock()
        client.get_job.return_value = _bigquery_job(ended=None)
        monkeypatch.setattr("benchbox.platforms.bigquery.BIGQUERY_JOB_STATS_RETRY_DELAY_SECONDS", 0.0)
        assert bigquery_adapter.fetch_platform_timings(client, ["job-1"]) == {}


@pytest.fixture
def redshift_adapter(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", MagicMock(), raising=False)
    from benchbox.platforms.redshift import RedshiftAdapter

    monkeypatch.setattr("benchbox.platforms.redshift.REDSHIFT_HISTORY_RETRY_DELAY_SECONDS", 0)
    return RedshiftAdapter(host="localhost", username="test", password="test")


class _RedshiftSession:
    autocommit = True

    def __init__(self, session_id=9001):
        self.session_id = session_id
        self.history = []
        self.lookups = []
        self.next_id = 500
        self.cached = set()
        self.hidden_lookups = 0
        self.scans = {}
        self.scan_lookups = []
        self.hidden_scans = 0
        self.arriving_segments = []
        self.fail_fetches = 0
        self.server_status = "success"
        self.scan_rows = {}
        self.lock_wait = 0
        self.deny_detail = False
        self.detail = ("", ())
        self._last = ""
        self.clock_offset = timedelta()
        self.history_text = lambda sql: sql.replace("\n", "\\n")[:4000]

    def cursor(self):
        return self

    def run_elsewhere(self, sql, *, session_id=None, ended_ago=None):
        self.next_id += 7
        hit = sql in self.cached
        elapsed = 1000 if hit else 250000
        started = datetime.now(timezone.utc).replace(tzinfo=None) + self.clock_offset
        if ended_ago is not None:
            started -= ended_ago + timedelta(microseconds=elapsed)
        values = {
            "query_id": self.next_id,
            "elapsed_time": elapsed,
            "queue_time": 10000,
            "compile_time": 20000,
            "planning_time": 5000,
            "execution_time": 200000,
            "lock_wait_time": self.lock_wait,
            "returned_rows": 2,
            "returned_bytes": 100,
            "result_cache_hit": hit,
            "status": self.server_status.ljust(10),
            "query_text": self.history_text(sql),
            "start_time": started,
        }
        self.history.append((session_id or self.session_id, values))

    def execute(self, sql, params=None):
        self._last = sql
        if "sys_query_history" in sql:
            self.lookups.append(params)
        elif "sys_external_query_detail" in sql:
            self.scan_lookups.append(sql)
        elif "sys_query_detail" in sql:
            self.detail = (sql, params or ())
            if self.deny_detail:
                raise RuntimeError("permission denied for relation sys_query_detail")
        elif "pg_backend_pid" not in sql:
            self.run_elsewhere(sql)

    def fetchone(self):
        return (self.session_id,) if "pg_backend_pid" in self._last else None

    def _scan_totals(self):
        db = _scan_database()
        db.execute(
            "CREATE OR REPLACE TABLE sys_external_query_detail "
            "(query_id BIGINT, source_type VARCHAR, returned_bytes BIGINT, "
            "returned_rows BIGINT, scanned_files BIGINT, total_partitions INTEGER, qualified_partitions INTEGER)"
        )
        visible = self.arriving_segments.pop(0) if self.arriving_segments else None
        for query_id, segments in self.scans.items():
            for segment in segments[:visible]:
                db.execute("INSERT INTO sys_external_query_detail VALUES (?, ?, ?, ?, ?, ?, ?)", (query_id, *segment))
        return db.execute(self._last).fetchall()

    def fetchall(self):
        if "sys_external_query_detail" in self._last:
            if self.hidden_scans:
                self.hidden_scans -= 1
                return []
            return self._scan_totals()
        if "sys_query_detail" in self._last:
            return [(query_id, self.scan_rows[query_id]) for query_id in self.detail[1] if query_id in self.scan_rows]
        if "sys_query_history" not in self._last:
            if self.fail_fetches:
                self.fail_fetches -= 1
                raise ConnectionError("fetch failed")
            return [(1,), (2,)]
        session_id, since = self.lookups[-1]
        rows = [
            tuple(values[column] for column in HISTORY_COLUMNS)
            for sid, values in self.history
            if sid == session_id and values["start_time"] >= since
        ]
        if self.hidden_lookups:
            self.hidden_lookups -= 1
            return rows[:-1]
        return rows

    def close(self):
        pass


class TestRedshiftTimingContract:
    def test_declares_method_two_and_includes_fetch(self, redshift_adapter):
        assert redshift_adapter.timing_method == TIMING_METHOD_QUERY_ONLY
        assert redshift_adapter.platform_timing_source == "redshift.sys_query_history"
        assert redshift_adapter.platform_timing_definition == "includes_fetch"

    @pytest.mark.parametrize("deployment_type", ["provisioned", "serverless", "unknown"])
    def test_every_deployment_reads_the_submitted_statement_from_sys_history(self, redshift_adapter, deployment_type):
        redshift_adapter.deployment_type = deployment_type
        session = _RedshiftSession()
        session.run_elsewhere("SELECT 1", session_id=7)

        result = redshift_adapter.execute_query(session, "SELECT 1", "Q1")

        assert result["status"] == "SUCCESS"
        assert result["request_count"] == 1
        assert result["result_bytes"] > 0
        assert session.lookups[0][0] == 9001
        timing = result["platform_timing"]
        assert timing["source"] == "redshift.sys_query_history"
        assert timing["platform_ms"] == 250.0
        assert timing["queue_ms"] == 10.0
        assert timing["compile_ms"] == 20.0
        assert timing["exec_ms"] == 200.0
        assert timing["cache_hit"] is False
        assert timing["requests"][0]["id"] == "514"
        assert timing["requests"][0]["fields"]["planning_time"] == 5000
        assert "bytes_scanned" not in result["resource_usage"]

    @pytest.mark.parametrize(
        "scan_rows, denied, expected", [({507: 6001215}, False, 6001215), ({}, False, None), ({507: 1}, True, None)]
    )
    def test_rows_read_come_from_table_scans_and_are_unknown_otherwise(
        self, redshift_adapter, scan_rows, denied, expected
    ):
        session = _RedshiftSession()
        session.scan_rows, session.deny_detail = scan_rows, denied

        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        assert timing["platform_ms"] == 250.0
        assert timing["requests"][0]["fields"].get("read_rows") == expected
        assert "input_rows" in session.detail[0] and "table_id > 0" in session.detail[0]
        assert session.detail[1] == (507,)

    def test_cached_repeat_is_not_given_the_previous_run(self, redshift_adapter):
        session = _RedshiftSession()
        first = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        session.cached.add("SELECT 1")
        second = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        assert (first["requests"][0]["id"], first["cache_hit"]) == ("507", False)
        assert (second["requests"][0]["id"], second["cache_hit"], second["platform_ms"]) == ("514", True, 1.0)

    def test_deferred_repeats_keep_submission_order_and_use_one_lookup(self, redshift_adapter):
        from benchbox.core.plan_capture_phase import propagate_query_execution_metadata
        from benchbox.core.results.platform_timing import deferred_platform_timing

        session = _RedshiftSession()
        results = [{} for _ in range(4)]
        with deferred_platform_timing() as deferred:
            for sql, recorded in zip(
                ("SELECT 1", "SELECT  2 -- '%%x'\n", "SELECT 1", "SELECT 1"), results, strict=True
            ):
                propagate_query_execution_metadata(redshift_adapter.execute_query(session, sql, "Q"), recorded)
            assert not session.lookups
        session.run_elsewhere("SELECT 'unrelated'")
        deferred.resolve()

        assert [r["platform_timing"]["requests"][0]["id"] for r in results] == ["507", "514", "521", "528"]
        assert len(session.lookups) == 1

    @pytest.mark.parametrize("server_status", ["success", "failed"])
    @pytest.mark.parametrize("hidden", [0, 1])
    def test_retry_after_a_failed_attempt_is_not_given_that_attempt(self, redshift_adapter, server_status, hidden):
        session = _RedshiftSession()
        session.fail_fetches, session.server_status = 1, server_status
        assert redshift_adapter.execute_query(session, "SELECT 1", "Q1")["status"] == "FAILED"

        session.server_status, session.hidden_lookups = "success", hidden
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["requests"][0]["id"] == "514"

    def test_unfinished_history_row_is_not_reported(self, redshift_adapter):
        session = _RedshiftSession()
        session.server_status = "returning"
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["status"] == "unavailable" and "status returning" in timing["reason"]
        assert len(session.lookups) == 3

    def test_late_history_row_is_awaited(self, redshift_adapter):
        session = _RedshiftSession()
        redshift_adapter.execute_query(session, "SELECT 1", "Q1")
        session.hidden_lookups = 2
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["requests"][0]["id"] == "514"

    @pytest.mark.parametrize(("hidden", "extra", "found"), [(99, False, 0), (0, True, 2)])
    def test_mismatched_history_is_unavailable_not_guessed(self, redshift_adapter, hidden, extra, found):
        session = _RedshiftSession()
        session.hidden_lookups = hidden
        if extra:
            session.run_elsewhere("SELECT 1")
        result = redshift_adapter.execute_query(session, "SELECT 1", "Q1")

        assert result["status"] == "SUCCESS"
        timing = result["platform_timing"]
        assert timing["status"] == "unavailable"
        assert f"holds {found} runs of this statement but 1 were submitted" in timing["reason"]
        assert "id" not in timing["requests"][0]
        assert "cache_hit" not in timing

    @pytest.mark.parametrize(
        ("submitted", "elsewhere"),
        [
            pytest.param("SELECT 'a b'", "SELECT 'ab'", id="space"),
            pytest.param("SELECT 'a  b'", "SELECT 'a b'", id="space-count"),
            pytest.param("SELECT 'a\nb'", "SELECT 'a b'", id="newline"),
            pytest.param("SELECT 'it''s x'", "SELECT 'it''sx'", id="doubled-quote"),
            pytest.param("SELECT 'it\\'s x'", "SELECT 'it\\'sx'", id="escaped-quote"),
            pytest.param("SELECT 'a' 'b'", "SELECT 'a''b'", id="adjacent-literals"),
            pytest.param("SELECT '%%x'", "SELECT '%x'", id="percent"),
            pytest.param('SELECT 1 AS "a b"', 'SELECT 1 AS "ab"', id="quoted-identifier"),
            pytest.param("SELECT 1 -- it's\n, 'a b'", "SELECT 1 -- it's\n, 'ab'", id="quote-in-line-comment"),
            pytest.param("SELECT 1 /* it's */, 'a b'", "SELECT 1 /* it's */, 'ab'", id="quote-in-block-comment"),
        ],
    )
    def test_statements_that_differ_inside_quotes_never_match(self, redshift_adapter, submitted, elsewhere):
        session = _RedshiftSession()
        session.run_elsewhere(elsewhere)
        session.hidden_lookups = 99

        timing = redshift_adapter.execute_query(session, submitted, "Q1")["platform_timing"]

        assert timing["status"] == "unavailable"
        assert "holds 0 runs of this statement but 1 were submitted" in timing["reason"]
        assert "id" not in timing["requests"][0]

    def test_a_literal_newline_and_its_escaped_form_are_never_told_apart_by_guessing(self, redshift_adapter):
        session = _RedshiftSession()
        redshift_adapter.execute_query(session, "SELECT 'a\nb'", "Q1")
        timing = redshift_adapter.execute_query(session, "SELECT 'a\\nb'", "Q2")["platform_timing"]
        assert timing["status"] == "unavailable" and "more than one submitted statement" in timing["reason"]

    @pytest.mark.parametrize("submitted", ["SELECT 'a  b', 'c\nd',\n\t\"x  y\" -- it's\nFROM t"])
    @pytest.mark.parametrize(
        "recorded",
        [
            "SELECT 'a  b', 'c\\nd',\\n\\t\"x  y\" -- it's\\nFROM t;",
            "SELECT 'a  b','c\\nd', \"x  y\"   --  it's\\n\\n  FROM   t",
        ],
    )
    def test_layout_outside_quotes_may_be_rewritten_by_the_history(self, redshift_adapter, submitted, recorded):
        session = _RedshiftSession()
        session.history_text = lambda _: recorded
        timing = redshift_adapter.execute_query(session, submitted, "Q1")["platform_timing"]
        assert timing["requests"][0]["id"] == "507"

    @pytest.mark.parametrize("cut", [3950, 3957, 3958, 3959, 3960, 3990])
    def test_history_cut_short_anywhere_still_matches_its_statement(self, redshift_adapter, cut):
        session = _RedshiftSession()
        session.history_text = lambda sql: sql.replace("\n", "\\n")[:cut].rstrip()
        sql = "SELECT " + "1 + " * 985 + "'it''s \n  a' \n || 'long  literal " + "x " * 200 + "'"
        assert redshift_adapter.execute_query(session, sql, "Q1")["platform_timing"]["requests"][0]["id"] == "507"

    @pytest.mark.parametrize("ended_ago", [0.5, 5, 300])
    def test_an_earlier_identical_run_is_never_credited(self, redshift_adapter, ended_ago):
        session = _RedshiftSession()
        session.run_elsewhere("SELECT 1", ended_ago=timedelta(seconds=ended_ago))
        session.hidden_lookups = 99
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        assert timing["status"] == "unavailable"
        assert "id" not in timing["requests"][0]
        assert "holds 0 runs of this statement but 1 were submitted" in timing["reason"]
        assert "1 ended before it was submitted" in timing["reason"]
        assert len(session.lookups) == 3

    @pytest.mark.parametrize("hidden", [0, 1, 2])
    def test_a_late_row_is_awaited_past_an_earlier_identical_run(self, redshift_adapter, hidden):
        session = _RedshiftSession()
        session.run_elsewhere("SELECT 1", ended_ago=timedelta(seconds=5))
        session.hidden_lookups = hidden
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["requests"][0]["id"] == "514"

    def test_a_run_between_two_submissions_is_not_given_to_the_second(self, redshift_adapter):
        session = _RedshiftSession()
        minute_ago = datetime.now(timezone.utc) - timedelta(seconds=60)
        session.clock_offset = timedelta(seconds=-60)
        with patch("benchbox.platforms.redshift.utc_now", return_value=minute_ago):
            first = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert first["requests"][0]["id"] == "507"
        session.clock_offset = timedelta()
        session.run_elsewhere("SELECT 1", ended_ago=timedelta(seconds=30))
        session.hidden_lookups = 99
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["status"] == "unavailable" and "ended before it was submitted" in timing["reason"]

    @pytest.mark.parametrize(("offset", "matched"), [(-0.4, True), (0.4, True), (-60, False)])
    def test_clock_differences_are_allowed_up_to_the_recorded_tolerance(self, redshift_adapter, offset, matched):
        session = _RedshiftSession()
        session.clock_offset = timedelta(seconds=offset)
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert (timing["requests"][0].get("id") == "507") is matched
        assert matched or "clocks" in timing["reason"]

    def test_a_statement_run_as_child_queries_is_reported_once(self, redshift_adapter):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 4096, 10, 2, 0, 0), ("S3", 1024, 5, 1, 0, 0)]}
        db = _scan_database()
        db.execute(
            "CREATE OR REPLACE TABLE sys_query_detail (query_id BIGINT, child_query_sequence INTEGER, "
            "metrics_level VARCHAR, step_name VARCHAR, table_id INTEGER, input_rows BIGINT)"
        )
        db.executemany(
            "INSERT INTO sys_query_detail VALUES (?, ?, ?, ?, ?, ?)",
            [
                (507, 1, "child query", None, None, 999),
                (507, 1, "step", "scan   ", 100, 40),
                (507, 2, "child query", None, None, 999),
                (507, 2, "step", "scan   ", 100, 2),
                (507, 2, "step", "scan   ", -1, 40),
            ],
        )
        fetchall = session.fetchall

        def fetch():
            if "sys_query_detail" in session._last:
                sql, ids = session.detail
                return db.execute(sql.replace("%s", "?"), list(ids)).fetchall()
            return fetchall()

        session.fetchall = fetch
        execute = session.execute

        def execute_as_children(sql, params=None):
            execute(sql, params)
            if sql.startswith("WITH"):
                session.run_elsewhere("CREATE TEMP TABLE volt_tt_1 AS SELECT 1")

        session.execute = execute_as_children
        timing = redshift_adapter.execute_query(session, "WITH t AS (SELECT 1) SELECT * FROM t", "Q1")[
            "platform_timing"
        ]

        assert [request["id"] for request in timing["requests"]] == ["507"]
        fields = timing["requests"][0]["fields"]
        assert (timing["platform_ms"], fields["read_rows"]) == (250.0, 42)
        assert (fields["external_scan_bytes"], fields["external_scan_rows"]) == (5120, 15)

    def test_long_statements_sharing_the_recorded_prefix_are_ambiguous(self, redshift_adapter):
        session = _RedshiftSession()
        shared = "SELECT " + "1 + " * 1100
        alone = redshift_adapter.execute_query(session, shared + "2", "Q1")["platform_timing"]
        clash = redshift_adapter.execute_query(session, shared + "3", "Q2")["platform_timing"]
        assert alone["requests"][0]["id"] == "507"
        assert clash["status"] == "unavailable" and "more than one submitted statement" in clash["reason"]

    def test_denied_history_keeps_the_query_result(self, redshift_adapter):
        session = _RedshiftSession()
        execute = session.execute

        def deny(sql, params=None):
            if "sys_query_history" in sql:
                raise PermissionError("denied")
            execute(sql, params)

        session.execute = deny
        result = redshift_adapter.execute_query(session, "SELECT 1", "Q1")
        assert result["status"] == "SUCCESS"
        assert result["platform_timing"]["reason"] == "platform history lookup failed: PermissionError"

    @pytest.mark.parametrize(
        ("segments", "scanned_bytes", "rows", "files"),
        [
            pytest.param([("S3", 4096, 10, 2, 3, 1), ("S3", 1024, 5, 1, 0, 0)], 5120, 15, 3, id="segments-summed"),
            pytest.param([("S3", 0, 0, 0, 3, 0)], 0, 0, 0, id="measured-zero"),
            pytest.param([("S3", 4096, 10, 2, 3, 1), ("S3", None, 5, 1, 0, 0)], None, 15, 3, id="partial"),
            pytest.param([("S3", 4096, 10, 2, 3, 1), ("PG", 77, 1, None, None, None)], 4096, 10, 2, id="federated"),
            pytest.param([("PG", 77, 1, None, None, None)], None, None, None, id="no-s3-scan-recorded"),
            pytest.param([], None, None, None, id="missing"),
        ],
    )
    def test_external_scan_figures_are_measured_or_unknown(
        self, redshift_adapter, segments, scanned_bytes, rows, files
    ):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: segments, 999: [("S3", 5, 5, 5, 5, 5)]}
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        fields = timing["requests"][0]["fields"]
        assert timing["status"] in {"valid", "suspect"}
        assert fields["external_scan_bytes"] == scanned_bytes
        assert fields["external_scan_rows"] == rows
        assert fields["external_scan_files"] == files
        assert ("external scan figures" in timing.get("reason", "")) is (None in (scanned_bytes, rows, files))
        assert (fields["returned_rows"], fields["returned_bytes"]) == (2, 100)
        assert platform_timing_problems(timing) == []

    def test_lock_wait_and_partitions_keep_their_units_and_sum_each_segment_once(self, redshift_adapter):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.lock_wait = 3000
        session.scans = {507: [("S3", 4096, 10, 2, 3, 1), ("S3", 1024, 5, 1, 4, 2)]}
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        fields = timing["requests"][0]["fields"]
        assert fields["lock_wait_time"] == 3000
        assert (fields["external_partitions"], fields["external_partitions_scanned"]) == (7, 3)
        assert (fields["external_scan_bytes"], fields["external_scan_rows"], fields["external_scan_files"]) == (
            5120,
            15,
            3,
        )

    def test_external_query_is_matched_by_the_text_that_was_sent(self, redshift_adapter):
        redshift_adapter.table_mode = "external"
        redshift_adapter.external_schema = "lake"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 4096, 10, 2, 3, 1)]}
        timing = redshift_adapter.execute_query(session, "SELECT COUNT(*) FROM orders", "Q1")["platform_timing"]

        assert any("lake" in str(row) and "orders" in str(row) for _, row in session.history)
        assert timing["requests"][0]["id"] == "507"
        assert timing["requests"][0]["fields"]["external_scan_bytes"] == 4096

    def test_late_scan_rows_are_awaited(self, redshift_adapter):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 4096, 10, 2, 3, 1)]}
        session.hidden_scans = 1
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["requests"][0]["fields"]["external_scan_bytes"] == 4096

    @pytest.mark.parametrize(
        ("arriving", "scanned_bytes"),
        [pytest.param([1], 10, id="settles"), pytest.param([1, 2, 3], None, id="still-growing")],
    )
    def test_partly_recorded_scan_is_never_reported_as_the_total(self, redshift_adapter, arriving, scanned_bytes):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 4, 1, 1, 1, 1), ("S3", 5, 1, 1, 1, 1), ("S3", 1, 1, 1, 1, 1)]}
        session.arriving_segments = arriving
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        assert timing["platform_ms"] == 250.0
        assert timing["requests"][0]["fields"]["external_scan_bytes"] == scanned_bytes

    def test_unknown_cache_state_still_reads_the_scan(self, redshift_adapter):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 4096, 10, 2, 3, 1)]}
        scans, _ = redshift_adapter._external_scans(session, [{"query_id": 507, "result_cache_hit": None}])
        assert scans[507]["external_scan_bytes"] == 4096

    def test_cached_and_native_queries_report_no_scan(self, redshift_adapter, caplog):
        session = _RedshiftSession()
        native = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        redshift_adapter.table_mode = "external"
        session.cached.add("SELECT 1")
        with caplog.at_level("WARNING"):
            cached = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]

        assert cached["cache_hit"] is True
        for timing in (native, cached):
            assert not any(name.startswith("external_") for name in timing["requests"][0]["fields"])
        assert session.scan_lookups == []
        assert "used the result cache although BenchBox turned it off" in caplog.text

    def test_denied_scan_lookup_keeps_timing_and_reports_unknown_scan(self, redshift_adapter):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        execute = session.execute

        def deny(sql, params=None):
            if "sys_external_query_detail" in sql:
                raise PermissionError("denied")
            execute(sql, params)

        session.execute = deny
        timing = redshift_adapter.execute_query(session, "SELECT 1", "Q1")["platform_timing"]
        assert timing["platform_ms"] == 250.0
        assert timing["requests"][0]["fields"]["external_scan_bytes"] is None

    @pytest.mark.parametrize("denied, native_rows", [(False, 40), (True, None)])
    def test_native_and_external_scan_figures_are_independent(self, redshift_adapter, denied, native_rows):
        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 10, 7, 1, 0, 0)]}
        session.scan_rows, session.deny_detail = {507: 40}, denied

        fields = redshift_adapter.execute_query(session, "SELECT 1", "Q")["platform_timing"]["requests"][0]["fields"]

        assert (fields["external_scan_bytes"], fields["external_scan_rows"]) == (10, 7)
        assert fields.get("read_rows") == native_rows

    def test_deferred_external_queries_share_one_scan_lookup(self, redshift_adapter):
        from benchbox.core.plan_capture_phase import propagate_query_execution_metadata
        from benchbox.core.results.platform_timing import deferred_platform_timing

        redshift_adapter.table_mode = "external"
        session = _RedshiftSession()
        session.scans = {507: [("S3", 10, 1, 1, 0, 0)], 514: [("S3", 20, 1, 1, 0, 0)]}
        results = [{}, {}]
        with deferred_platform_timing() as deferred:
            for sql, recorded in zip(("SELECT 1", "SELECT 2"), results, strict=True):
                propagate_query_execution_metadata(redshift_adapter.execute_query(session, sql, "Q"), recorded)
            assert session.scan_lookups == []
        deferred.resolve()

        assert [r["platform_timing"]["requests"][0]["fields"]["external_scan_bytes"] for r in results] == [10, 20]
        assert len(session.scan_lookups) == 2
        assert len(set(session.scan_lookups)) == 1

    def test_leader_only_link_probe_claims_no_server_timing(self, redshift_adapter):
        assert redshift_adapter.probe_statement_id(Mock()) is None

    def test_autocommit_off_records_implicit_begin(self, redshift_adapter):
        session = _RedshiftSession()
        session.autocommit = False
        session.get_transaction_status = lambda: 0

        result = redshift_adapter.execute_query(session, "SELECT 1", "Q1")

        assert result["request_count"] == 2
        assert [entry["kind"] for entry in result["platform_timing"]["requests"]] == ["begin", "query"]


@pytest.fixture
def athena_adapter():
    with patch.dict(
        "sys.modules",
        {"boto3": MagicMock(), "pyathena": MagicMock(), "pyathena.cursor": MagicMock()},
    ):
        from benchbox.platforms.athena import AthenaAdapter

        yield AthenaAdapter(s3_bucket="bucket", aws_access_key_id="t", aws_secret_access_key="t")


class TestAthenaTimingContract:
    def test_declares_method_two_and_server_complete(self, athena_adapter):
        assert athena_adapter.timing_method == TIMING_METHOD_QUERY_ONLY
        assert athena_adapter.platform_timing_source == "athena.get_query_execution"
        assert athena_adapter.platform_timing_definition == "server_complete"

    def test_execute_records_query_execution_id_and_statistics(self, athena_adapter):
        cursor = MagicMock()
        cursor.query_id = "exec-1"
        cursor.fetchall.return_value = [(1, "a"), (2, "b")]
        cursor.data_scanned_in_bytes = 2048
        connection = MagicMock()
        connection.cursor.return_value = cursor
        connection.client.get_query_execution.return_value = {
            "QueryExecution": {
                "Statistics": {
                    "TotalExecutionTimeInMillis": 900,
                    "QueryQueueTimeInMillis": 100,
                    "QueryPlanningTimeInMillis": 150,
                    "EngineExecutionTimeInMillis": 600,
                    "ServiceProcessingTimeInMillis": 40,
                    "ServicePreProcessingTimeInMillis": 10,
                    "DataScannedInBytes": 2048,
                    "ResultReuseInformation": {"ReusedPreviousResult": False},
                }
            }
        }

        result = athena_adapter.execute_query(connection, "SELECT 1", "Q1")

        assert result["status"] == "SUCCESS"
        assert result["request_count"] == 1
        assert result["result_bytes"] > 0
        connection.client.get_query_execution.assert_called_once_with(QueryExecutionId="exec-1")
        timing = result["platform_timing"]
        assert timing["platform_ms"] == 900.0
        assert timing["queue_ms"] == 100.0
        assert timing["compile_ms"] == 150.0
        assert timing["exec_ms"] == 600.0
        assert timing["cache_hit"] is False
        assert timing["requests"][0]["id"] == "exec-1"
        assert timing["requests"][0]["fields"]["ServiceProcessingTimeInMillis"] == 40

    def test_missing_statistics_total_yields_no_timing(self, athena_adapter):
        connection = MagicMock()
        connection.client.get_query_execution.return_value = {"QueryExecution": {"Statistics": {}}}
        assert athena_adapter.fetch_platform_timings(connection, ["exec-1"]) == {}
