from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from benchbox.core.tpcds.streams import official_query_streams
from benchbox.core.tpcds.throughput_test import (
    TPCDSThroughputStreamResult,
    TPCDSThroughputTest,
    TPCDSThroughputTestConfig,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class DummyConn:
    def __init__(self):
        self.closed = False

    def execute(self, _sql):
        return SimpleNamespace(fetchall=list)

    def commit(self):
        return None

    def close(self):
        self.closed = True


@dataclass
class DummyStreamQuery:
    query_id: int
    variant: str | None = None


def test_run_computes_metrics(monkeypatch):
    benchmark = SimpleNamespace(get_query=lambda *_args, **_kwargs: "SELECT 1")
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=1)

    monkeypatch.setattr(throughput, "_pregenerate_stream_queries", lambda _config: {})

    def fake_execute_stream(stream_id, seed, config):
        return TPCDSThroughputStreamResult(
            stream_id=stream_id,
            start_time=10.0,
            end_time=20.0,
            duration=10.0,
            queries_executed=5,
            queries_successful=5,
            queries_failed=0,
            success=True,
        )

    monkeypatch.setattr(throughput, "_execute_stream", fake_execute_stream)

    result = throughput.run(TPCDSThroughputTestConfig(scale_factor=2.0, num_streams=1))

    assert result.success is True
    assert result.total_time == 10.0
    assert result.streams_successful == 1
    assert result.throughput_at_size > 0
    assert result.query_throughput == pytest.approx(0.5)


def test_start_boundary_extends_the_measured_interval_and_lowers_the_score(monkeypatch):
    throughput = TPCDSThroughputTest(benchmark=SimpleNamespace(), connection_factory=DummyConn, num_streams=1)
    monkeypatch.setattr(throughput, "_pregenerate_stream_queries", lambda _config: {})
    monkeypatch.setattr(
        throughput,
        "_execute_stream",
        lambda stream_id, seed, config: TPCDSThroughputStreamResult(
            stream_id=stream_id,
            start_time=10.0,
            end_time=20.0,
            duration=10.0,
            queries_executed=5,
            queries_successful=5,
            queries_failed=0,
            success=True,
            start_wall_time="2026-10-04T10:00:10",
            end_wall_time="2026-10-04T10:00:20",
        ),
    )

    streams_only = throughput.run(TPCDSThroughputTestConfig(num_streams=1))
    bounded = throughput.run(TPCDSThroughputTestConfig(num_streams=1, start_boundary=(4.0, "2026-10-04T10:00:04")))

    assert (streams_only.total_time, streams_only.start_time) == (10.0, "2026-10-04T10:00:10")
    assert (bounded.total_time, bounded.start_time) == (16.0, "2026-10-04T10:00:04")
    assert bounded.end_time == "2026-10-04T10:00:20"
    assert bounded.started_at_maintenance_end is True
    assert streams_only.started_at_maintenance_end is False
    assert bounded.throughput_at_size == pytest.approx(streams_only.throughput_at_size * 10.0 / 16.0)
    assert bounded.stream_results[0].duration == 10.0


def test_throughput_at_size_scores_99_queries_per_stream_not_executed_statements(monkeypatch):
    benchmark = SimpleNamespace(get_query=lambda *_args, **_kwargs: "SELECT 1")
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=2)

    def fake_execute_stream(stream_id, seed, config):
        return TPCDSThroughputStreamResult(
            stream_id=stream_id,
            start_time=0.0,
            end_time=3600.0,
            duration=3600.0,
            queries_executed=103,
            queries_successful=103,
            queries_failed=0,
            success=True,
        )

    monkeypatch.setattr(throughput, "_execute_stream", fake_execute_stream)
    monkeypatch.setattr(throughput, "_pregenerate_stream_queries", lambda _config: {})

    result = throughput.run(TPCDSThroughputTestConfig(scale_factor=1.0, num_streams=2))

    assert result.success is True
    assert result.throughput_at_size == pytest.approx(99 * 2)
    assert result.query_throughput == pytest.approx(206 / 3600.0)


def test_validate_results_branches(monkeypatch):
    benchmark = SimpleNamespace(get_query=lambda *_args, **_kwargs: "SELECT 1")
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=1)
    monkeypatch.setattr("benchbox.core.tpcds.streams.generate_dsqgen_streams", lambda *_args, **_kwargs: {})

    good = throughput.run(TPCDSThroughputTestConfig(scale_factor=1.0, num_streams=1))
    assert throughput.validate_results(good) is False

    good.success = True
    good.streams_executed = 1
    good.streams_successful = 1
    good.config.num_streams = 1
    good.throughput_at_size = 10.0
    good.errors = []
    assert throughput.validate_results(good) is True


def test_pregenerate_stream_queries_reports_translation_failures(monkeypatch):
    class BadBenchmark:
        def translate_query_text(self, *_args, **_kwargs):
            raise RuntimeError("boom")

    throughput = TPCDSThroughputTest(benchmark=BadBenchmark(), connection_factory=DummyConn, num_streams=1)
    monkeypatch.setattr(
        "benchbox.core.tpcds.streams.generate_dsqgen_streams",
        lambda *_args, **_kwargs: {1: [DummyStreamQueryWithSql(query_id=1, sql="select 1;")]},
    )

    with pytest.raises(RuntimeError, match="preflight failed"):
        throughput._pregenerate_stream_queries(TPCDSThroughputTestConfig(num_streams=1, verbose=False))


def test_execute_stream_without_pregenerated_queries_fails():
    benchmark = SimpleNamespace(get_query=lambda *_args, **_kwargs: "SELECT 1")
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=1)

    result = throughput._execute_stream(0, 42, TPCDSThroughputTestConfig(num_streams=1))

    assert result.queries_executed == 0
    assert result.success is False


def test_execute_stream_runs_query_path():
    benchmark = SimpleNamespace(get_query=lambda *_args, **_kwargs: "SELECT 1")
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=1)
    throughput._pregenerated_queries = {0: [(DummyStreamQuery(query_id=1), "SELECT 1")]}

    result = throughput._execute_stream(0, 100, TPCDSThroughputTestConfig(num_streams=1))

    assert result.queries_executed == 1
    assert result.queries_successful == 1
    assert result.success is True


class DummyStreamQueryWithSql:
    def __init__(self, query_id, sql, variant=None):
        self.query_id = query_id
        self.variant = variant
        self.sql = sql


def test_pregenerate_stream_queries_routes_through_dsqgen_streams(monkeypatch):
    benchmark = SimpleNamespace(
        translate_query_text=lambda sql, _src, _tgt, *, query_id: f"TRANSLATED::{sql}",
        _apply_target_dialect_overrides=lambda _qid, sql, _tgt, *, variant: sql,
    )
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=2, dialect="duckdb")

    calls = []

    def _fake_generate_dsqgen_streams(*, num_streams, scale_factor, seed, native_generator):
        calls.append(
            {
                "num_streams": num_streams,
                "scale_factor": scale_factor,
                "seed": seed,
                "native_generator": native_generator,
            }
        )
        return {
            0: [DummyStreamQueryWithSql(query_id=9, sql="select 9;")],
            1: [DummyStreamQueryWithSql(query_id=1, sql="select 1;")],
            2: [DummyStreamQueryWithSql(query_id=2, sql="select 2;")],
        }

    monkeypatch.setattr(
        "benchbox.core.tpcds.streams.generate_dsqgen_streams",
        _fake_generate_dsqgen_streams,
    )

    config = TPCDSThroughputTestConfig(num_streams=2, base_seed=7, scale_factor=3.0)
    result = throughput._pregenerate_stream_queries(config)

    assert len(calls) == 1
    assert calls[0] == {"num_streams": 3, "scale_factor": 3.0, "seed": 7, "native_generator": None}

    assert sorted(result) == [1, 2]
    assert result[1][0][1] == "TRANSLATED::select 1;"
    assert result[2][0][1] == "TRANSLATED::select 2;"


def test_pregenerate_stream_queries_resolves_translation_from_wrapper_impl(monkeypatch):
    calls: list[tuple[str, object]] = []
    implementation = SimpleNamespace(
        translate_query_text=lambda sql, _src, _tgt, *, query_id: calls.append(("translate", query_id)) or f"T::{sql}",
        _apply_target_dialect_overrides=lambda qid, sql, _tgt, *, variant: (
            calls.append(("override", qid, variant)) or f"O::{sql}"
        ),
    )
    throughput = TPCDSThroughputTest(
        benchmark=SimpleNamespace(_impl=implementation),
        connection_factory=DummyConn,
        num_streams=1,
        dialect="duckdb",
    )
    monkeypatch.setattr(
        "benchbox.core.tpcds.streams.generate_dsqgen_streams",
        lambda **_kwargs: {
            1: [
                DummyStreamQueryWithSql(query_id=7, sql="select 7;"),
                DummyStreamQueryWithSql(query_id=14, sql="select 14;", variant="b"),
            ]
        },
    )

    result = throughput._pregenerate_stream_queries(TPCDSThroughputTestConfig(num_streams=1))

    assert [sql for _, sql in result[1]] == ["O::T::select 7;", "O::T::select 14;"]
    assert calls == [("translate", 7), ("override", 7, None), ("translate", 14), ("override", 14, "b")]


def test_pregenerate_stream_queries_wraps_dsqgen_failure(monkeypatch):
    from benchbox.core.tpcds.streams import DSQGenStreamsError

    benchmark = SimpleNamespace(get_query=lambda *_args, **_kwargs: "SELECT 1")
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=1)

    def _raise(*_args, **_kwargs):
        raise DSQGenStreamsError("boom")

    monkeypatch.setattr("benchbox.core.tpcds.streams.generate_dsqgen_streams", _raise)

    config = TPCDSThroughputTestConfig(num_streams=1)
    with pytest.raises(RuntimeError, match="dsqgen -STREAMS generation failed"):
        throughput._pregenerate_stream_queries(config)


def test_official_power_and_throughput_rounds_share_one_generation(monkeypatch):
    from benchbox.core.tpcds.platform_power import _official_power_stream

    calls = []

    def _fake_generate_dsqgen_streams(num_streams, *, scale_factor, seed, native_generator):
        calls.append((num_streams, scale_factor, seed))
        return {
            stream_id: [DummyStreamQueryWithSql(query_id=stream_id + 10, sql=f"select {stream_id};")]
            for stream_id in range(num_streams)
        }

    monkeypatch.setattr("benchbox.core.tpcds.streams.generate_dsqgen_streams", _fake_generate_dsqgen_streams)
    official_query_streams.cache_clear()
    benchmark = SimpleNamespace(translate_query_text=lambda sql, _src, _tgt, *, query_id: sql)
    throughput = TPCDSThroughputTest(benchmark=benchmark, connection_factory=DummyConn, num_streams=2)
    try:
        power_stream = _official_power_stream(benchmark, {"num_streams": 2}, 3.0, 7, "duckdb")
        first_round = throughput._pregenerate_stream_queries(
            TPCDSThroughputTestConfig(num_streams=2, base_seed=7, scale_factor=3.0, first_stream_id=1, official=True)
        )
        second_round = throughput._pregenerate_stream_queries(
            TPCDSThroughputTestConfig(num_streams=2, base_seed=7, scale_factor=3.0, first_stream_id=3, official=True)
        )
    finally:
        official_query_streams.cache_clear()

    assert calls == [(5, 3.0, 7)]
    assert [(query.query_id, sql) for query, sql in power_stream] == [(10, "select 0;")]
    assert {stream_id: entries[0][1] for stream_id, entries in first_round.items()} == {
        1: "select 1;",
        2: "select 2;",
    }
    assert {stream_id: entries[0][1] for stream_id, entries in second_round.items()} == {
        3: "select 3;",
        4: "select 4;",
    }
