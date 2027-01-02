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


@pytest.fixture(scope="module")
def paired_benchmark(tmp_path_factory):
    return ReadPrimitivesBenchmark(
        scale_factor=0.01, output_dir=tmp_path_factory.mktemp("paired"), paired=True, quiet=True
    )


def _duckdb_connection():
    connection = duckdb.connect(":memory:", config={"threads": 1})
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


def _run(adapter, paired_benchmark, connection, dialect, **config):
    config = {"iterations": 1, "query_subset": [_CHALLENGE], "benchmark_name": "read_primitives", **config}
    queries = {
        query_id: paired_benchmark.translate_query_text(paired_benchmark.get_query(query_id), dialect)
        for query_id in (_REFERENCE, _CHALLENGE)
    }
    return run_paired_diagnostics(adapter, paired_benchmark, connection, queries, config)


def test_duckdb_reports_actual_counts_and_defaults_to_no_plans(paired_benchmark):
    connection = _duckdb_connection()
    expected = connection.execute("SELECT COUNT(*) FROM lineitem WHERE l_quantity > 25").fetchone()[0]
    report = _run(_duckdb_adapter(), paired_benchmark, connection, "duckdb")
    case = report["cases"][0]
    assert case["query_id"] == _CHALLENGE
    assert case["correctness"] == "match"
    assert case["warm_values"] == [expected, expected]
    assert case["reference"]["plan"] == {"static_elimination": "unknown", "runtime_avoidance": "unknown"}
    assert report["settings"]["capture_plans"] is False
    assert report["settings"]["analyze_plans"] is False
    assert report["settings"]["query_ids"] == [_CHALLENGE]
    assert report["settings"]["iterations"] == 1


def test_duckdb_plan_capture_analyzes_only_on_request(paired_benchmark):
    connection = _duckdb_connection()
    static_only = _run(_duckdb_adapter(capture_plans=True), paired_benchmark, connection, "duckdb")
    analyzed = _run(_duckdb_adapter(capture_plans=True, analyze_plans=True), paired_benchmark, connection, "duckdb")
    assert static_only["cases"][0]["challenge"]["plan"]["analyzed_status"] == "missing"
    assert analyzed["cases"][0]["challenge"]["plan"]["analyzed_status"] != "missing"
    assert analyzed["settings"]["analyze_plans"] is True


def test_sqlite_runs_without_plan_calls(paired_benchmark):
    adapter = _sqlite_adapter(capture_plans=True, analyze_plans=True)
    report = _run(adapter, paired_benchmark, _sqlite_connection(), "sqlite")
    case = report["cases"][0]
    assert case["correctness"] == "match"
    assert case["reference"]["plan"] == {"static_elimination": "unknown", "runtime_avoidance": "unknown"}


def test_platform_skipped_challenge_is_unsupported(paired_benchmark, monkeypatch):
    monkeypatch.setattr(paired_benchmark, "get_platform_skip_queries", lambda platform: [_CHALLENGE])
    adapter = _sqlite_adapter()
    report = _run(adapter, paired_benchmark, _sqlite_connection(), "sqlite")
    assert report["cases"][0]["correctness"] == "unsupported"


def test_selection_runs_only_requested_challenges(paired_benchmark):
    report = _run(
        _duckdb_adapter(), paired_benchmark, _duckdb_connection(), "duckdb", query_subset=[_CHALLENGE, "other"]
    )
    assert [case["query_id"] for case in report["cases"]] == [_CHALLENGE]
    assert _REFERENCE not in [case["query_id"] for case in report["cases"]]


def test_not_requested_returns_none(paired_benchmark, monkeypatch):
    monkeypatch.setattr(paired_benchmark, "paired", False)
    assert run_paired_diagnostics(None, paired_benchmark, None, {}, {}) is None


def test_dry_run_executes_nothing(paired_benchmark):
    adapter = SimpleNamespace(platform_name="DuckDB", is_dry_run=True, logger=logging.getLogger(__name__))
    assert run_paired_diagnostics(adapter, paired_benchmark, None, {}, {}) is None


def test_unsupported_engine_is_refused(paired_benchmark):
    adapter = SimpleNamespace(platform_name="DuckLakeAdapter")
    with pytest.raises(ValueError, match="not supported on DuckLakeAdapter"):
        validate_paired_request(adapter, paired_benchmark, {"iterations": 1})


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"iterations": 21}, "1 to 20 iterations"),
        ({"iterations": 1, "test_execution_type": "throughput"}, "standard or power"),
        ({"iterations": 1, "categories": ["x"]}, "categories are not supported"),
        ({"iterations": 1, "query_subset": ["unrelated"]}, "at least one challenge"),
    ],
)
def test_invalid_requests_fail_before_the_run(paired_benchmark, config, message):
    with pytest.raises(ValueError, match=message):
        validate_paired_request(SimpleNamespace(platform_name="DuckDB"), paired_benchmark, config)


@pytest.mark.parametrize("paired", [True, False])
def test_only_paired_runs_build_the_query_mapping_after_measurement(paired_benchmark, monkeypatch, paired):
    from benchbox.platforms import paired_sql

    adapter = _duckdb_adapter()
    built = []
    build = adapter._get_dialect_queries
    monkeypatch.setattr(
        adapter, "_get_dialect_queries", lambda *args, **kwargs: built.append(build(*args, **kwargs)) or built[-1]
    )
    received = []
    monkeypatch.setattr(paired_sql, "run_paired_diagnostics", lambda *args: received.append(args[3]) or {"version": 1})

    _, report = adapter._post_measurement_queries(
        paired_benchmark, _duckdb_connection(), {"benchmark_name": "read_primitives"}, paired
    )

    assert received == built
    assert len(built) == int(paired)
    assert report == ({"version": 1} if paired else None)
    if paired:
        assert {_CHALLENGE, _REFERENCE} <= set(received[0])
