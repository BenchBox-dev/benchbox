from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import duckdb
import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.platforms.paired_sql import run_paired_diagnostics, validate_paired_request

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_CHALLENGE = "optimizer_simplify_redundant_lower"
_REFERENCE = "optimizer_simplify_ref_quantity"
_COLUMNS = "l_quantity DOUBLE, l_discount DOUBLE, l_tax DOUBLE"


def _sqlite_adapter(**attrs):
    from benchbox.platforms.sqlite import SQLiteAdapter

    return SQLiteAdapter(**attrs)


def _benchmark(tmp_path, paired=True):
    return ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, paired=paired, quiet=True)


def _dialect_queries(benchmark, dialect):
    return benchmark.get_queries(dialect=dialect)


def _duckdb_connection():
    connection = duckdb.connect(":memory:")
    connection.execute(f"CREATE TABLE lineitem ({_COLUMNS})")
    connection.execute("INSERT INTO lineitem SELECT i % 50, (i % 10) / 100.0, (i % 8) / 100.0 FROM range(2000) t(i)")
    return connection


def _sqlite_connection():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE lineitem (l_quantity REAL, l_discount REAL, l_tax REAL)")
    connection.executemany(
        "INSERT INTO lineitem VALUES (?, ?, ?)", [(i % 50, (i % 10) / 100.0, (i % 8) / 100.0) for i in range(2000)]
    )
    return connection


def _duckdb_adapter(**attrs):
    from benchbox.platforms.duckdb import DuckDBAdapter

    return DuckDBAdapter(**attrs)


def _run(adapter, benchmark, connection, dialect, **config):
    config = {"iterations": 1, "query_subset": [_CHALLENGE], "benchmark_name": "read_primitives", **config}
    return run_paired_diagnostics(adapter, benchmark, connection, _dialect_queries(benchmark, dialect), config)


def test_duckdb_reports_actual_counts_and_defaults_to_no_plans(tmp_path):
    connection = _duckdb_connection()
    expected = connection.execute("SELECT COUNT(*) FROM lineitem WHERE l_quantity > 25").fetchone()[0]
    report = _run(_duckdb_adapter(), _benchmark(tmp_path), connection, "duckdb")
    case = report["cases"][0]
    assert case["query_id"] == _CHALLENGE
    assert case["correctness"] == "match"
    assert case["warm_values"] == [expected, expected]
    assert case["reference"]["plan"] == {"static_elimination": "unknown", "runtime_avoidance": "unknown"}
    assert report["settings"]["capture_plans"] is False
    assert report["settings"]["analyze_plans"] is False
    assert report["settings"]["query_ids"] == [_CHALLENGE]
    assert report["settings"]["iterations"] == 1


def test_duckdb_plan_capture_analyzes_only_on_request(tmp_path):
    connection = _duckdb_connection()
    static_only = _run(_duckdb_adapter(capture_plans=True), _benchmark(tmp_path), connection, "duckdb")
    analyzed = _run(_duckdb_adapter(capture_plans=True, analyze_plans=True), _benchmark(tmp_path), connection, "duckdb")
    assert static_only["cases"][0]["challenge"]["plan"]["analyzed_status"] == "missing"
    assert analyzed["cases"][0]["challenge"]["plan"]["analyzed_status"] != "missing"
    assert analyzed["settings"]["analyze_plans"] is True


def test_sqlite_runs_without_plan_calls(tmp_path):
    adapter = _sqlite_adapter(capture_plans=True, analyze_plans=True)
    report = _run(adapter, _benchmark(tmp_path), _sqlite_connection(), "sqlite")
    case = report["cases"][0]
    assert case["correctness"] == "match"
    assert case["reference"]["plan"] == {"static_elimination": "unknown", "runtime_avoidance": "unknown"}


def test_platform_skipped_challenge_is_unsupported(tmp_path):
    benchmark = _benchmark(tmp_path)
    benchmark.get_platform_skip_queries = lambda platform: [_CHALLENGE]
    adapter = _sqlite_adapter()
    report = _run(adapter, benchmark, _sqlite_connection(), "sqlite")
    assert report["cases"][0]["correctness"] == "unsupported"


def test_selection_runs_only_requested_challenges(tmp_path):
    report = _run(
        _duckdb_adapter(), _benchmark(tmp_path), _duckdb_connection(), "duckdb", query_subset=[_CHALLENGE, "other"]
    )
    assert [case["query_id"] for case in report["cases"]] == [_CHALLENGE]
    assert _REFERENCE not in [case["query_id"] for case in report["cases"]]


def test_not_requested_returns_none(tmp_path):
    benchmark = _benchmark(tmp_path, paired=False)
    assert _run(_duckdb_adapter(), benchmark, _duckdb_connection(), "duckdb") is None


def test_dry_run_executes_nothing(tmp_path):
    connection = SimpleNamespace(execute=lambda *args: pytest.fail("dry run must not execute"))
    adapter = _duckdb_adapter()
    adapter.dry_run_mode = True
    assert _run(adapter, _benchmark(tmp_path), connection, "duckdb") is None


def test_unsupported_engine_is_refused(tmp_path):
    adapter = SimpleNamespace(platform_name="DuckLakeAdapter")
    with pytest.raises(ValueError, match="not supported on DuckLakeAdapter"):
        validate_paired_request(adapter, _benchmark(tmp_path), {"iterations": 1})


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"iterations": 21}, "1 to 20 iterations"),
        ({"iterations": 1, "test_execution_type": "throughput"}, "standard or power"),
        ({"iterations": 1, "categories": ["x"]}, "categories are not supported"),
        ({"iterations": 1, "query_subset": ["unrelated"]}, "at least one challenge"),
    ],
)
def test_invalid_requests_fail_before_the_run(tmp_path, config, message):
    with pytest.raises(ValueError, match=message):
        validate_paired_request(_duckdb_adapter(), _benchmark(tmp_path), config)
