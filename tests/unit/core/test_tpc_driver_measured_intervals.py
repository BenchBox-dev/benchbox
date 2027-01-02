from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.results import fetch_mode
from benchbox.core.results.metrics import TPCMetricsCalculator
from benchbox.core.results.timer_scope import outside_query_timer
from benchbox.core.tpcds.power_test import TPCDSPowerTest
from benchbox.core.tpcds.throughput_test import TPCDSThroughputTest, TPCDSThroughputTestConfig
from benchbox.core.tpch.power_test import TPCHPowerTest
from benchbox.core.tpch.throughput_test import TPCHThroughputTest, TPCHThroughputTestConfig
from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection
from benchbox.utils import clock as clock_module

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PREPARATION = 5.0
EXECUTION = 1.0
RECEIPT = 0.5
COMMIT = 2.0
STREAM_ID = 3


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(clock_module, "perf_counter", fake)
    return fake


class _Connection:
    def __init__(self, clock: _Clock | None = None, error: BaseException | None = None) -> None:
        self.clock = clock
        self.error = error
        self.closed = 0
        self.contexts: list[dict[str, Any]] = []

    def _advance(self, seconds: float) -> None:
        if self.clock is not None:
            self.clock.now += seconds

    def set_query_context(self, query_id: Any, **context: Any) -> None:
        self.contexts.append(context)

    def execute(self, _sql: str) -> Any:
        with outside_query_timer():
            self._advance(PREPARATION)
        if self.error is not None:
            raise self.error
        self._advance(EXECUTION)
        return SimpleNamespace(fetchall=self._fetchall)

    def _fetchall(self) -> list[tuple[int]]:
        self._advance(RECEIPT)
        return [(1,)]

    def commit(self) -> None:
        self._advance(COMMIT)

    def close(self) -> None:
        self.closed += 1


class _NativeConnection:
    def __init__(self, clock: _Clock) -> None:
        self._inner = _Connection(clock)
        self.execute = self._inner.execute
        self.close = self._inner.close


def _run_tpch_power(connection: Any) -> list[dict[str, Any]]:
    benchmark = SimpleNamespace(get_query=lambda query_id, **_kwargs: f"SELECT {query_id}")
    test = TPCHPowerTest(benchmark=benchmark, connection=connection, scale_factor=0.01, stream_id=STREAM_ID)
    test.config.validation = False
    result = SimpleNamespace(
        query_results=[], errors=[], queries_executed=0, queries_successful=0, stopped_at_time_limit=False
    )
    test._run_queries([1], result)
    return result.query_results


def _tpcds_power_test(connection: Any) -> TPCDSPowerTest:
    return TPCDSPowerTest(
        benchmark=SimpleNamespace(),
        connection_factory=lambda: connection,
        stream_id=STREAM_ID,
        official_stream=[(SimpleNamespace(query_id=1, variant=None), "SELECT 1")],
    )


def _run_tpcds_power(connection: Any) -> list[dict[str, Any]]:
    return _tpcds_power_test(connection).run().query_results


def _run_tpch_throughput(connection: Any) -> list[dict[str, Any]]:
    test = TPCHThroughputTest(benchmark=SimpleNamespace(), connection_factory=lambda: connection, num_streams=1)
    test._pregenerated_queries = {STREAM_ID: ["SELECT 1"]}
    config = TPCHThroughputTestConfig(num_streams=1, query_subset=["1"])
    return test._execute_stream(STREAM_ID, 42, config).query_results


def _run_tpcds_throughput(connection: Any) -> list[dict[str, Any]]:
    test = TPCDSThroughputTest(benchmark=SimpleNamespace(), connection_factory=lambda: connection, num_streams=1)
    test._pregenerated_queries = {STREAM_ID: [(SimpleNamespace(query_id=1, variant=None), "SELECT 1")]}
    return test._execute_stream(STREAM_ID, 42, TPCDSThroughputTestConfig(num_streams=1)).query_results


DRIVERS = [
    pytest.param(_run_tpch_power, id="tpch-power"),
    pytest.param(_run_tpcds_power, id="tpcds-power"),
    pytest.param(_run_tpch_throughput, id="tpch-throughput"),
    pytest.param(_run_tpcds_throughput, id="tpcds-throughput"),
]


@pytest.fixture
def active_clock():
    token = fetch_mode._ACTIVE_CONVERSION_CLOCK.set(None)
    yield fetch_mode._ACTIVE_CONVERSION_CLOCK.get
    fetch_mode._ACTIVE_CONVERSION_CLOCK.reset(token)


@pytest.mark.parametrize("run_driver", DRIVERS)
def test_failed_query_leaves_no_active_conversion_clock(run_driver, active_clock) -> None:
    (row,) = run_driver(_Connection(error=RuntimeError("query failed")))

    assert row["success"] is False
    assert row["error"] == "query failed"
    assert active_clock() is None


@pytest.mark.parametrize("run_driver", DRIVERS)
def test_interrupted_query_leaves_no_active_conversion_clock(run_driver, active_clock) -> None:
    with pytest.raises(KeyboardInterrupt):
        run_driver(_Connection(error=KeyboardInterrupt()))

    assert active_clock() is None


def test_tpch_throughput_generation_error_leaves_no_active_conversion_clock(active_clock) -> None:
    test = TPCHThroughputTest(benchmark=SimpleNamespace(), connection_factory=_Connection, num_streams=1)
    test._pregenerated_queries = {STREAM_ID: [RuntimeError("generation failed")]}

    stream = test._execute_stream(STREAM_ID, 42, TPCHThroughputTestConfig(num_streams=1, query_subset=["1"]))

    assert stream.query_results[0]["error"] == "generation failed"
    assert active_clock() is None


@pytest.mark.parametrize("run_driver", DRIVERS)
def test_query_interval_keeps_receipt_and_commit_and_drops_preparation(run_driver, clock, active_clock) -> None:
    (row,) = run_driver(_Connection(clock))

    assert row["success"] is True
    assert row["execution_time_seconds"] == pytest.approx(EXECUTION + RECEIPT + COMMIT)
    assert active_clock() is None


@pytest.mark.parametrize("run_driver", DRIVERS)
def test_native_connection_without_context_or_commit_is_timed(run_driver, clock) -> None:
    (row,) = run_driver(_NativeConnection(clock))

    assert row["success"] is True
    assert row["execution_time_seconds"] == pytest.approx(EXECUTION + RECEIPT)


@pytest.mark.parametrize("run_driver", DRIVERS)
def test_duckdb_text_rewrite_stays_out_of_the_driver_interval(run_driver, clock, monkeypatch) -> None:
    duckdb = pytest.importorskip("duckdb")
    from benchbox.platforms import duckdb as adapter_module

    def rewrite(query: str, _version: Any) -> str:
        clock.now += PREPARATION
        return query

    class Connection(PlatformAdapterConnection):
        def commit(self) -> None:
            clock.now += COMMIT

    monkeypatch.setattr(adapter_module, "duckdb_query_text", rewrite)
    connection = Connection(duckdb.connect(), adapter_module.DuckDBAdapter(database_path=":memory:"))

    (row,) = run_driver(connection)

    assert row["success"] is True, row["error"]
    assert row["execution_time_seconds"] == pytest.approx(COMMIT)


@pytest.mark.parametrize("run_driver", DRIVERS)
def test_every_driver_sends_its_stream_id(run_driver) -> None:
    connection = _Connection()

    run_driver(connection)

    assert [context["stream_id"] for context in connection.contexts] == [STREAM_ID]


def test_tpcds_power_phase_keeps_preparation_in_every_query_including_the_last(clock) -> None:
    from benchbox.platforms.base.result_capture import ResultCaptureMixin

    result = TPCDSPowerTest(
        benchmark=SimpleNamespace(),
        connection_factory=lambda: _Connection(clock),
        stream_id=STREAM_ID,
        official_stream=[(SimpleNamespace(query_id=number, variant=None), f"SELECT {number}") for number in (1, 2)],
    ).run()

    exporter = SimpleNamespace(_format_timestamp=lambda value: value)
    fields = ResultCaptureMixin._power_result_fields(exporter, result, "combined", {"benchmark_name": "tpcds"})
    duration_ms = fields["timing"][2]

    assert [row["execution_time_seconds"] for row in result.query_results] == [EXECUTION + RECEIPT + COMMIT] * 2
    assert duration_ms == int(2 * (PREPARATION + EXECUTION + RECEIPT + COMMIT) * 1000)


def test_tpcds_power_score_uses_the_query_intervals(clock) -> None:
    result = _tpcds_power_test(_Connection(clock)).run()

    expected = TPCMetricsCalculator.calculate_power_at_size([EXECUTION + RECEIPT + COMMIT], 1.0)
    assert result.power_at_size == pytest.approx(expected)


@pytest.mark.parametrize("error", [RuntimeError("metrics failed"), KeyboardInterrupt()])
def test_tpcds_power_closes_its_connection_when_the_run_raises(error, monkeypatch) -> None:
    connection = _Connection()
    test = _tpcds_power_test(connection)

    def fail(*_args: Any) -> None:
        raise error

    monkeypatch.setattr(test, "_finalize_power_metrics", fail)

    if isinstance(error, Exception):
        result = test.run()
        assert result.success is False
        assert result.errors == ["Power Test execution failed: metrics failed"]
    else:
        with pytest.raises(KeyboardInterrupt):
            test.run()

    assert connection.closed == 1


def test_tpcds_power_closes_its_connection_once_and_reports_a_failed_close() -> None:
    connection = _Connection()
    assert _tpcds_power_test(connection).run().success is True
    assert connection.closed == 1

    def close() -> None:
        raise RuntimeError("socket gone")

    connection.close = close
    result = _tpcds_power_test(connection).run()

    assert result.success is False
    assert result.errors == ["Power Test connection close failed: socket gone"]
