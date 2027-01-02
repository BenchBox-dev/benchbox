from __future__ import annotations

import sqlite3
from unittest.mock import Mock

import pytest

duckdb = pytest.importorskip("duckdb")

from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.core.results.platform_timing import StatementTiming, throughput_stream_context
from benchbox.core.results.query_normalizer import normalize_query_results
from benchbox.core.results.result_digest import EMIT_RESULT_DIGEST_ENV, compute_result_digest
from benchbox.core.results.schema import build_result_payload
from benchbox.core.results.timer_scope import RequestLedger
from benchbox.core.results.timing_fields import THROUGHPUT_LOOKUP_SKIPPED
from benchbox.core.tpcds.throughput_test import TPCDSThroughputTest
from benchbox.platforms.base.sql_execution import execute_sql_query
from benchbox.platforms.base.timing_contract import TimingContractMixin
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SERVER_MS = 0.0001
SCALE_FACTOR = 0.02


class _HistoryAdapter(DuckDBAdapter):
    platform_timing_source = "mock.history"

    def __init__(self, **config):
        super().__init__(**config)
        self.lookups = []

    def fetch_request_timings(self, connection, requests):
        connection.execute("SELECT 1").fetchall()
        self.lookups.append(len(requests))
        return [StatementTiming("s", platform_ms=SERVER_MS) for _ in requests]


class _HistoryContract(TimingContractMixin):
    platform_timing_source = "mock.history"

    def __init__(self):
        self.lookups = 0

    def fetch_request_timings(self, connection, requests):
        self.lookups += 1
        return [StatementTiming("s", platform_ms=SERVER_MS) for _ in requests]


class _Benchmark:
    query_manager = None

    def get_queries(self):
        return {"1": "", "2": ""}

    def get_query(self, query_id, **kwargs):
        return f"SELECT {query_id} AS id, {kwargs['seed']} AS seed"


@pytest.fixture(autouse=True)
def emit_digests(monkeypatch):
    monkeypatch.setenv(EMIT_RESULT_DIGEST_ENV, "1")


@pytest.fixture
def adapter():
    return _HistoryAdapter(database_path=":memory:")


@pytest.fixture
def connection():
    with duckdb.connect() as native:
        yield native


def _run_tpcds_power(adapter, connection):
    return adapter._execute_tpcds_power_test(
        _Benchmark(), connection, {"iterations": 2, "warm_up_iterations": 1, "scale_factor": SCALE_FACTOR, "seed": 7}
    )


def _digest(row):
    return compute_result_digest([row])


def test_tpcds_power_rows_keep_digest_and_server_timing_on_every_generation_stream(adapter, connection):
    rows = _run_tpcds_power(adapter, connection)

    assert [(row["run_type"], row["stream_id"], row["query_id"]) for row in rows] == [
        ("warmup", 0, "1"),
        ("warmup", 0, "2"),
        ("measurement", 1, "1"),
        ("measurement", 1, "2"),
        ("measurement", 2, "1"),
        ("measurement", 2, "2"),
    ]
    assert all(row["result_digest"] for row in rows)
    assert len({row["result_digest"] for row in rows}) == len(rows)
    assert [row["platform_timing"]["status"] for row in rows] == ["valid"] * len(rows)
    assert adapter.lookups == [2, 2, 2]


def test_tpcds_power_digests_reach_the_result_bundle(adapter, connection):
    rows = _run_tpcds_power(adapter, connection)
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(name="TPC-DS", scale_factor=SCALE_FACTOR, benchmark_id="tpcds"),
        platform=PlatformInfoInput(name="DuckDB", platform_version="1", client_library_version="1"),
    )
    for query in normalize_query_results(rows):
        builder.add_query_result(query)
    exported = [
        query for query in build_result_payload(builder.build())["queries"] if query["run_type"] == "measurement"
    ]

    measured = [row for row in rows if row["run_type"] == "measurement"]
    assert [query["digest"] for query in exported] == [row["result_digest"] for row in measured]
    assert [query["platform_timing"]["platform_ms"] for query in exported] == [
        row["platform_timing"]["platform_ms"] for row in measured
    ]


@pytest.mark.parametrize("stream_id", [None, 0, 1, 7])
def test_duckdb_instrumentation_follows_the_phase_not_the_stream_id(adapter, connection, stream_id):
    power = adapter.execute_query(connection, "SELECT 42", "1", stream_id=stream_id)
    assert power["result_digest"] == _digest((42,))
    assert power["platform_timing"]["status"] == "valid"

    with throughput_stream_context():
        throughput = adapter.execute_query(connection, "SELECT 42", "1", stream_id=stream_id)
    assert "result_digest" not in throughput
    assert throughput["platform_timing"]["reason"] == THROUGHPUT_LOOKUP_SKIPPED
    assert adapter.lookups == [1]


@pytest.mark.parametrize("stream_id", [None, 0, 1, 7])
def test_shared_sql_path_instrumentation_follows_the_phase_not_the_stream_id(adapter, stream_id):
    contract = _HistoryContract()

    def run():
        return execute_sql_query(
            sqlite3.connect(":memory:"),
            "SELECT 42",
            "1",
            log_verbose=lambda _message: None,
            build_query_result_with_validation=adapter._build_query_result_with_validation,
            stream_id=stream_id,
            timing_fields_for=contract.timing_fields_for,
        )

    power = run()
    assert power["result_digest"] == _digest((42,))
    assert power["platform_timing"]["status"] == "valid"

    with throughput_stream_context():
        throughput = run()
    assert "result_digest" not in throughput
    assert throughput["platform_timing"]["reason"] == THROUGHPUT_LOOKUP_SKIPPED
    assert contract.lookups == 1


def test_tpcds_throughput_streams_skip_digest_and_server_timing(adapter, connection, monkeypatch):
    def run_stream(_test, stream_id, _seed, _config):
        return adapter.execute_query(connection, "SELECT 42", "1", stream_id=stream_id)

    monkeypatch.setattr(TPCDSThroughputTest, "_execute_stream_body", run_stream)

    row = TPCDSThroughputTest.__new__(TPCDSThroughputTest)._execute_stream(1, 7, Mock())

    assert "result_digest" not in row
    assert row["platform_timing"]["reason"] == THROUGHPUT_LOOKUP_SKIPPED
    assert adapter.lookups == []


@pytest.mark.parametrize("ambient", [False, True])
@pytest.mark.parametrize("is_throughput", [False, True])
def test_explicit_context_decides_server_timing_whatever_the_ambient_stream(ambient, is_throughput):
    contract = _HistoryContract()
    ledger = RequestLedger()
    ledger.add_request("query", "s")

    with throughput_stream_context(ambient):
        fields = contract.timing_fields_for(Mock(), ledger, elapsed_seconds=1.0, is_throughput=is_throughput)

    assert contract.lookups == (0 if is_throughput else 1)
    assert fields["platform_timing"]["status"] == ("unavailable" if is_throughput else "valid")


def test_server_timing_cannot_be_requested_without_an_execution_context():
    with pytest.raises(TypeError, match="is_throughput"):
        _HistoryContract().timing_fields_for(Mock(), RequestLedger())


def _athena_spark():
    from benchbox.platforms.aws.athena_spark_adapter import AthenaSparkAdapter

    adapter = AthenaSparkAdapter.__new__(AthenaSparkAdapter)
    adapter._query_count = 0
    adapter._total_execution_time_seconds = 0.0
    adapter._submit_calculation = lambda *_args, **_kwargs: ("s", "COMPLETED")
    adapter._get_calculation_result = lambda _calculation_id: [(42,)]
    return adapter


def _fabric_spark():
    from benchbox.platforms.azure.fabric_spark_adapter import FabricSparkAdapter

    def execute_measured(_query, ledger, **_kwargs):
        ledger.add_request()
        return {}, 1.0

    adapter = FabricSparkAdapter.__new__(FabricSparkAdapter)
    adapter._execute_statement_measured = execute_measured
    adapter._livy_sql_result = lambda *_args: (["id"], [(42,)])
    return adapter


@pytest.mark.parametrize("make_adapter", [_athena_spark, _fabric_spark])
def test_managed_spark_adapters_pass_the_phase_to_server_timing(make_adapter, monkeypatch):
    adapter = make_adapter()
    monkeypatch.setattr(type(adapter), "platform_timing_source", "mock.history")
    monkeypatch.setattr(type(adapter), "fetch_request_timings", _HistoryContract.fetch_request_timings)
    adapter.lookups = 0

    power = adapter.execute_query(Mock(), "SELECT 42", "1", stream_id=3)
    with throughput_stream_context():
        throughput = adapter.execute_query(Mock(), "SELECT 42", "1", stream_id=3)

    assert (power["status"], throughput["status"]) == ("SUCCESS", "SUCCESS")
    assert adapter.lookups == 1
    assert power["platform_timing"]["platform_ms"] == pytest.approx(SERVER_MS, abs=0.001)
    assert throughput["platform_timing"]["reason"] == THROUGHPUT_LOOKUP_SKIPPED
