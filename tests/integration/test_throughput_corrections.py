from __future__ import annotations

import time
from threading import Lock
from unittest.mock import Mock, patch

import pytest

from benchbox.core.tpcds.throughput_test import (
    TPCDSThroughputTest,
    TPCDSThroughputTestConfig,
)
from benchbox.core.tpch.throughput_test import (
    TPCHThroughputTest,
    TPCHThroughputTestConfig,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


def _tpcds_benchmark(translate=None) -> Mock:
    benchmark = Mock()
    benchmark.translate_query_text = translate or (lambda sql, _source, _target, *, query_id: sql)
    benchmark._apply_target_dialect_overrides = lambda _query_id, sql, _target, *, variant: sql
    return benchmark


def _dsqgen_streams(query_count: int):
    def generate(*_args, num_streams: int, **_kwargs):
        return {
            stream_id: [
                Mock(query_id=query_id, variant=None, sql=f"SELECT {query_id}")
                for query_id in range(1, query_count + 1)
            ]
            for stream_id in range(num_streams)
        }

    return patch("benchbox.core.tpcds.streams.generate_dsqgen_streams", side_effect=generate)


class TestTimingMeasurementAccuracy:
    def test_tpch_ttt_excludes_setup_overhead(self):

        execution_times = []
        execution_lock = Lock()

        def mock_get_query(*args, **kwargs):
            with execution_lock:
                execution_times.append(time.time())
            return "SELECT 1"

        benchmark = Mock()
        benchmark.get_query = mock_get_query

        connection_creation_times = []
        connection_lock = Lock()

        def connection_factory():
            with connection_lock:
                connection_creation_times.append(time.time())

            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []
            conn.execute.return_value = cursor
            conn.close.return_value = None
            return conn

        config = TPCHThroughputTestConfig(
            scale_factor=1.0,
            num_streams=2,
            stream_timeout=10,
            verbose=False,
        )

        test = TPCHThroughputTest(
            benchmark=benchmark,
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        test_start = time.time()
        result = test.run(config)
        test_end = time.time()

        assert result.success
        assert result.streams_executed == 2
        assert len(result.stream_results) == 2

        wall_clock_time = test_end - test_start
        measured_ttt = result.total_time

        assert measured_ttt > 0
        assert measured_ttt <= wall_clock_time

        max_stream_duration = max(sr.duration for sr in result.stream_results)

        assert abs(measured_ttt - max_stream_duration) < 0.5

    def test_tpcds_ttt_excludes_setup_overhead(self):

        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []
            conn.execute.return_value = cursor
            conn.close.return_value = None
            conn.commit.return_value = None
            return conn

        config = TPCDSThroughputTestConfig(
            scale_factor=1.0,
            num_streams=2,
            stream_timeout=10,
            verbose=False,
            queries_per_stream=2,
        )

        test = TPCDSThroughputTest(
            benchmark=_tpcds_benchmark(),
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        with _dsqgen_streams(2):
            test_start = time.time()
            result = test.run(config)
            test_end = time.time()

        assert result.success
        assert result.streams_executed == 2

        wall_clock_time = test_end - test_start
        measured_ttt = result.total_time

        assert measured_ttt > 0
        assert measured_ttt <= wall_clock_time

        if result.stream_results:
            max_stream_duration = max(sr.duration for sr in result.stream_results)
            assert abs(measured_ttt - max_stream_duration) < 0.5


class TestGenerationExcludedFromTiming:
    GENERATION_SLEEP = 0.3

    def test_tpch_generation_time_excluded_from_timing(self):

        def slow_get_query(*args, **kwargs):
            time.sleep(self.GENERATION_SLEEP)
            return "SELECT 1"

        benchmark = Mock()
        benchmark.get_query = slow_get_query

        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []
            conn.execute.return_value = cursor
            conn.close.return_value = None
            return conn

        config = TPCHThroughputTestConfig(
            scale_factor=0.01,
            num_streams=1,
            stream_timeout=30,
            verbose=False,
        )

        test = TPCHThroughputTest(
            benchmark=benchmark,
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        result = test.run(config)

        assert result.success
        assert result.stream_results[0].queries_executed == 22

        total_generation_time = 22 * self.GENERATION_SLEEP
        assert result.total_time < total_generation_time
        for query_result in result.stream_results[0].query_results:
            assert query_result["execution_time_seconds"] < self.GENERATION_SLEEP

    def test_tpcds_generation_time_excluded_from_timing(self):

        def slow_translate(sql, _source, _target, *, query_id):
            time.sleep(self.GENERATION_SLEEP)
            return sql

        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []
            conn.execute.return_value = cursor
            conn.close.return_value = None
            conn.commit.return_value = None
            return conn

        config = TPCDSThroughputTestConfig(
            scale_factor=1.0,
            num_streams=1,
            stream_timeout=30,
            verbose=False,
            queries_per_stream=3,
        )

        test = TPCDSThroughputTest(
            benchmark=_tpcds_benchmark(slow_translate),
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        with _dsqgen_streams(3):
            result = test.run(config)

        assert result.success
        assert result.stream_results[0].queries_executed == 3

        total_generation_time = 3 * self.GENERATION_SLEEP
        assert result.total_time < total_generation_time
        for query_result in result.stream_results[0].query_results:
            assert query_result["execution_time_seconds"] < self.GENERATION_SLEEP


class TestConnectionCleanup:
    def test_tpch_connection_closed_on_query_failure(self):

        connections_created = []
        connections_closed = []
        creation_lock = Lock()
        close_lock = Lock()

        def connection_factory():
            conn = Mock()

            with creation_lock:
                connections_created.append(conn)

            original_close = conn.close

            def tracked_close():
                with close_lock:
                    connections_closed.append(conn)
                return original_close()

            conn.close = tracked_close

            def failing_execute(*args, **kwargs):
                raise RuntimeError("Simulated query failure")

            conn.execute = failing_execute

            return conn

        benchmark = Mock()
        benchmark.get_query.return_value = "SELECT 1"

        config = TPCHThroughputTestConfig(
            scale_factor=1.0,
            num_streams=2,
            stream_timeout=5,
            verbose=False,
        )

        test = TPCHThroughputTest(
            benchmark=benchmark,
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        result = test.run(config)

        assert not result.success

        assert len(connections_created) == 2

        deadline = time.time() + 0.5
        while len(connections_closed) < 2 and time.time() < deadline:
            time.sleep(0.01)

        assert len(connections_closed) == 2

        assert set(connections_created) == set(connections_closed)

    def test_tpcds_connection_closed_on_stream_failure(self):

        connections_created = []
        connections_closed = []
        creation_lock = Lock()
        close_lock = Lock()

        def connection_factory():
            conn = Mock()

            with creation_lock:
                connections_created.append(conn)

            original_close = conn.close

            def tracked_close():
                with close_lock:
                    connections_closed.append(conn)
                return original_close()

            conn.close = tracked_close

            def failing_execute(*args, **kwargs):
                raise RuntimeError("Simulated failure")

            conn.execute = failing_execute
            conn.commit = Mock()

            return conn

        config = TPCDSThroughputTestConfig(
            scale_factor=1.0,
            num_streams=2,
            stream_timeout=5,
            verbose=False,
            queries_per_stream=1,
        )

        test = TPCDSThroughputTest(
            benchmark=_tpcds_benchmark(),
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        with _dsqgen_streams(1):
            result = test.run(config)

        assert result.streams_executed == 2

        assert len(connections_created) == 2

        deadline = time.time() + 0.5
        while len(connections_closed) < 2 and time.time() < deadline:
            time.sleep(0.01)

        assert len(connections_closed) == 2
        assert set(connections_created) == set(connections_closed)


class TestTimeoutDetectionAndCooperativeCancellation:
    def test_tpch_timed_out_stream_is_surfaced_as_leaked(self):

        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []
            call_count = {"n": 0}

            def slow_execute(_query_text):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    time.sleep(1.5)
                return cursor

            conn.execute.side_effect = slow_execute
            conn.close.return_value = None
            return conn

        benchmark = Mock()
        benchmark.get_query.return_value = "SELECT 1"

        config = TPCHThroughputTestConfig(scale_factor=0.01, num_streams=1, stream_timeout=1, verbose=False)
        test = TPCHThroughputTest(
            benchmark=benchmark,
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        result = test.run(config)

        assert result.success is False
        assert result.streams_executed == 1
        assert result.streams_successful == 0
        assert any("timed out" in e.lower() and "leaked" in e.lower() for e in result.errors)

    def test_tpch_cooperative_cancel_stops_a_hung_stream_promptly(self):
        executed_queries: list[str] = []
        lock = Lock()

        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []

            def slow_execute(query_text):
                with lock:
                    executed_queries.append(query_text)
                time.sleep(0.3)
                return cursor

            conn.execute.side_effect = slow_execute
            conn.close.return_value = None
            return conn

        benchmark = Mock()
        benchmark.get_query.return_value = "SELECT 1"

        config = TPCHThroughputTestConfig(
            scale_factor=0.01,
            num_streams=1,
            stream_timeout=1,
            cancel_on_timeout=True,
            verbose=False,
        )
        test = TPCHThroughputTest(
            benchmark=benchmark,
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        start = time.time()
        result = test.run(config)
        elapsed = time.time() - start

        assert elapsed < 3.0
        assert len(executed_queries) < 22
        assert result.success is False

    def test_tpcds_timed_out_stream_is_surfaced_as_leaked(self):
        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []

            def slow_execute(_query_text):
                time.sleep(1.5)
                return cursor

            conn.execute.side_effect = slow_execute
            conn.close.return_value = None
            conn.commit.return_value = None
            return conn

        config = TPCDSThroughputTestConfig(
            scale_factor=1.0,
            num_streams=1,
            stream_timeout=1,
            verbose=False,
            queries_per_stream=1,
        )

        test = TPCDSThroughputTest(
            benchmark=_tpcds_benchmark(),
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        with _dsqgen_streams(1):
            result = test.run(config)

        assert result.success is False
        assert result.streams_executed == 1
        assert result.streams_successful == 0
        assert any("timed out" in e.lower() and "leaked" in e.lower() for e in result.errors)

    def test_tpcds_cooperative_cancel_stops_a_hung_stream_promptly(self):
        executed_queries: list[str] = []
        lock = Lock()

        def connection_factory():
            conn = Mock()
            cursor = Mock()
            cursor.fetchall.return_value = []

            def slow_execute(query_text):
                with lock:
                    executed_queries.append(query_text)
                time.sleep(0.3)
                return cursor

            conn.execute.side_effect = slow_execute
            conn.close.return_value = None
            conn.commit.return_value = None
            return conn

        config = TPCDSThroughputTestConfig(
            scale_factor=1.0,
            num_streams=1,
            stream_timeout=1,
            cancel_on_timeout=True,
            verbose=False,
            queries_per_stream=10,
        )

        test = TPCDSThroughputTest(
            benchmark=_tpcds_benchmark(),
            connection_factory=connection_factory,
            scale_factor=config.scale_factor,
            num_streams=config.num_streams,
            verbose=config.verbose,
        )

        with _dsqgen_streams(10):
            start = time.time()
            result = test.run(config)
            elapsed = time.time() - start

        assert elapsed < 3.0
        assert len(executed_queries) < 10
        assert result.success is False
