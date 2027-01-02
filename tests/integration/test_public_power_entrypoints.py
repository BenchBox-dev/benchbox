from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pytest

from benchbox import TPCDS, TPCH
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.tpcds import power_test as tpcds_power
from benchbox.core.tpcds.benchmark import TPCDSBenchmark
from benchbox.core.tpch import power_test as tpch_power
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.core.validation.query_validation import get_validation_mode_context
from benchbox.platforms.base import client_region
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [
    pytest.mark.integration,
    pytest.mark.duckdb,
    pytest.mark.medium,
    pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]

SCALE_FACTOR = 0.01
GENERATION_SECONDS = 1000.0


@dataclass(frozen=True)
class Workload:
    name: str
    benchmark_class: Any
    driver_module: Any
    largest_table: str
    statements: int


WORKLOADS = {
    "tpch": Workload("tpch", TPCH, tpch_power, "lineitem", 22),
    "tpcds": Workload("tpcds", TPCDS, tpcds_power, "store_sales", 103),
}


@dataclass
class Loaded:
    workload: Workload
    directory: Path
    path: Path

    def benchmark(self) -> Any:
        return self.workload.benchmark_class(scale_factor=SCALE_FACTOR, output_dir=self.directory)


class Caller:
    def __init__(self, loaded: Loaded, monkeypatch: pytest.MonkeyPatch) -> None:
        self.table = loaded.workload.largest_table
        self.connection = duckdb.connect(str(loaded.path))
        self.connection.execute("CREATE TEMP TABLE caller_state AS SELECT 42 AS value")
        self.rows = self._count()
        self.adapter = DuckDBAdapter(database_path=str(loaded.path))
        self.adapter.connection = self.previous = object()
        monkeypatch.setattr(self.adapter, "create_connection", self._refuse)

    @staticmethod
    def _refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the run opened a connection of its own")

    def _count(self) -> int:
        return self.connection.execute(f"SELECT count(*) FROM {self.table}").fetchone()[0]

    def assert_session_intact(self) -> None:
        assert self.connection.execute("SELECT value FROM caller_state").fetchall() == [(42,)]
        assert self._count() == self.rows > 0
        assert self.adapter.connection is self.previous


@pytest.fixture(autouse=True)
def _no_cloud_metadata_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("cloud metadata service is not reachable from tests")

    monkeypatch.setattr(client_region, "_imds_open", unreachable)


def _load(workload: Workload, tmp_path_factory: pytest.TempPathFactory) -> Loaded:
    directory = tmp_path_factory.mktemp(f"{workload.name}_public_power")
    loaded = Loaded(workload, directory, directory / "bench.duckdb")
    benchmark = loaded.benchmark()
    benchmark.generate_data()
    adapter = DuckDBAdapter(database_path=str(loaded.path))
    connection = adapter.create_connection()
    adapter.create_schema(benchmark, connection)
    adapter.load_data(benchmark, connection, directory)
    connection.close()
    return loaded


@pytest.fixture(scope="module", params=sorted(WORKLOADS))
def loaded(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Loaded:
    return _load(WORKLOADS[request.param], tmp_path_factory)


@pytest.fixture
def caller(loaded: Loaded, monkeypatch: pytest.MonkeyPatch):
    caller = Caller(loaded, monkeypatch)
    yield caller
    caller.connection.close()


def _break_query(monkeypatch: pytest.MonkeyPatch, driver: Any, broken: str) -> None:
    def generate(original: Any) -> Any:
        def wrapped(self: Any, query_id: Any, *args: Any) -> str:
            return "SELECT * FROM no_such_table" if str(query_id) == broken else original(self, query_id, *args)

        return wrapped

    for name in ("TPCHPowerTest", "TPCDSPowerTest"):
        if hasattr(driver, name):
            test_class = getattr(driver, name)
            monkeypatch.setattr(test_class, "_generate_query", generate(test_class._generate_query))


def _geometric_mean(values: list[float]) -> float:
    return math.exp(sum(math.log(value) for value in values) / len(values))


class FixedClock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, driver: Any) -> None:
        self.now = 0.0
        self.durations: list[float] = []
        self._steps = itertools.cycle([1.0, 2.0, 8.0])
        monkeypatch.setattr(driver, "mono_time", lambda: self.now)
        monkeypatch.setattr(driver, "elapsed_seconds", lambda start: self.now - start)

    def charge_generation(self, monkeypatch: pytest.MonkeyPatch, benchmark: Any) -> None:
        generate = benchmark.get_query

        def charged(*args: Any, **kwargs: Any) -> str:
            self.now += GENERATION_SECONDS
            return generate(*args, **kwargs)

        monkeypatch.setattr(benchmark, "get_query", charged)

    def charge_execution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        execute_query = DuckDBAdapter.execute_query

        def charged(*args: Any, **kwargs: Any) -> Any:
            self.execute()
            return execute_query(*args, **kwargs)

        monkeypatch.setattr(DuckDBAdapter, "execute_query", charged)

    def execute(self) -> None:
        self.durations.append(next(self._steps))
        self.now += self.durations[-1]


class TestCallerOwnedConnection:
    def test_a_successful_run_leaves_the_connection_open(self, loaded: Loaded, caller: Caller) -> None:
        result = caller.adapter.run_power_test(loaded.benchmark(), connection=caller.connection, iterations=1)

        assert result["validation_status"] == "PASSED"
        assert result["total_queries"] == result["successful_queries"] == loaded.workload.statements
        assert result["power_at_size"] > 0
        caller.assert_session_intact()

    def test_a_failed_query_leaves_the_connection_open(
        self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _break_query(monkeypatch, loaded.workload.driver_module, "6")

        result = caller.adapter.run_power_test(
            loaded.benchmark(), connection=caller.connection, iterations=1, warm_up=False
        )

        assert result["failed_queries"] == 1
        assert result["successful_queries"] == loaded.workload.statements - 1
        assert not result["power_at_size"]
        assert result["validation_status"] != "PASSED"
        caller.assert_session_intact()

    @pytest.mark.parametrize("failing_step", ["_adopt_run_connection", "_execute_queries_by_type"])
    def test_an_exception_leaves_the_connection_open(
        self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch, failing_step: str
    ) -> None:
        raised = []

        def fail(*_args: Any, **_kwargs: Any) -> None:
            raised.append(failing_step)
            raise RuntimeError("forced failure")

        monkeypatch.setattr(caller.adapter, failing_step, fail)

        try:
            result = caller.adapter.run_power_test(loaded.benchmark(), connection=caller.connection)
        except RuntimeError as error:
            assert "forced failure" in str(error)
        else:
            assert result["validation_status"] != "PASSED"
            assert not result["power_at_size"]
        assert raised == [failing_step]
        caller.assert_session_intact()


class TestDatabaseThatDoesNotFitTheRun:
    @staticmethod
    def _assert_refused(caller: Caller, benchmark: Any, monkeypatch: pytest.MonkeyPatch, problem: str) -> None:
        executed = []
        monkeypatch.setattr(caller.adapter, "_execute_queries_by_type", lambda *_args, **_kw: executed.append(1))

        with pytest.raises(RuntimeError, match=problem):
            caller.adapter.run_power_test(benchmark, connection=caller.connection)

        assert executed == []
        caller.assert_session_intact()

    def test_data_of_another_scale_factor_is_refused(
        self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        benchmark = loaded.workload.benchmark_class(scale_factor=10.0, output_dir=loaded.directory)

        self._assert_refused(caller, benchmark, monkeypatch, f"{loaded.workload.largest_table}: expected")

    def test_a_missing_table_is_refused(self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch) -> None:
        caller.connection.execute("ALTER TABLE customer RENAME TO renamed_customer")
        try:
            self._assert_refused(caller, loaded.benchmark(), monkeypatch, "Missing tables: customer")
        finally:
            caller.connection.execute("ALTER TABLE renamed_customer RENAME TO customer")

    def test_data_changed_by_refresh_functions_is_refused(
        self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = TuningMetadataManager(caller.adapter, connection=caller.connection)
        manager.write_refresh_marker()
        try:
            self._assert_refused(caller, loaded.benchmark(), monkeypatch, "modified by refresh functions")
        finally:
            caller.connection.execute("DROP TABLE benchbox_tuning_metadata")


class TestRunsThatNeedMoreThanTheCallerSession:
    def test_an_open_transaction_is_refused_and_stays_open(self, loaded: Loaded, caller: Caller) -> None:
        caller.connection.execute("BEGIN")
        caller.connection.execute(f"DELETE FROM {caller.table}")

        with pytest.raises(RuntimeError, match="open transaction"):
            caller.adapter.run_power_test(loaded.benchmark(), connection=caller.connection)

        assert caller._count() == 0
        caller.connection.rollback()
        caller.assert_session_intact()

    @pytest.mark.parametrize("requested_on", ["option", "benchmark"])
    def test_refresh_functions_are_refused(self, loaded: Loaded, caller: Caller, requested_on: str) -> None:
        benchmark = loaded.benchmark()
        options = {"tpch_refresh_functions": True} if requested_on == "option" else {}
        if requested_on == "benchmark":
            benchmark.tpch_refresh_functions = True

        with pytest.raises(ValueError, match="refresh functions"):
            caller.adapter.run_power_test(benchmark, connection=caller.connection, **options)
        caller.assert_session_intact()

    @pytest.mark.parametrize("execution_type", ["throughput", "maintenance", "combined"])
    def test_runs_with_connections_of_their_own_are_refused(
        self, loaded: Loaded, caller: Caller, execution_type: str
    ) -> None:
        with pytest.raises(ValueError, match=f"{execution_type} run opens its own connections"):
            caller.adapter.run_benchmark(
                loaded.benchmark(), connection=caller.connection, test_execution_type=execution_type
            )
        caller.assert_session_intact()


class TestRecordedSettings:
    def test_the_result_records_the_settings_of_the_caller(self, loaded: Loaded, caller: Caller) -> None:
        caller.connection.execute("SET memory_limit = '2GB'")
        caller.connection.execute("SET threads TO 3")
        caller.adapter.thread_limit = 7
        memory_limit = caller.connection.execute("SELECT current_setting('memory_limit')").fetchone()[0]

        result = caller.adapter.run_power_test(
            loaded.benchmark(), connection=caller.connection, iterations=1, warm_up=False
        )

        configuration = result["platform_raw_config"]
        assert configuration["thread_limit"] == 3
        assert configuration["memory_limit"] == memory_limit
        assert caller.adapter.get_platform_info()["configuration"]["thread_limit"] == 7


class TestSameRunAsTheCommandLine:
    def test_scale_queries_timing_and_metric_match_a_power_phase_run(
        self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        FixedClock(monkeypatch, loaded.workload.driver_module).charge_execution(monkeypatch)
        public = caller.adapter.run_power_test(loaded.benchmark(), connection=caller.connection)
        caller.connection.close()
        monkeypatch.undo()
        FixedClock(monkeypatch, loaded.workload.driver_module).charge_execution(monkeypatch)

        command_line = run_benchmark_lifecycle(
            benchmark_config=BenchmarkConfig(
                name=loaded.workload.name,
                display_name=loaded.workload.name,
                scale_factor=SCALE_FACTOR,
                test_execution_type="power",
            ),
            database_config=DatabaseConfig(type="duckdb", name="duckdb"),
            system_profile=None,
            platform_config={"database_path": str(loaded.path)},
            phases=LifecyclePhases(generate=False, load=False, execute=True),
            output_root=str(loaded.directory),
            enable_resource_monitoring=False,
        ).__dict__

        for field in (
            "benchmark_name",
            "scale_factor",
            "test_execution_type",
            "timing_method",
            "power_stream_policy",
            "total_queries",
            "successful_queries",
        ):
            assert public[field] == command_line[field] is not None, field
        assert public["successful_queries"] == public["total_queries"]
        assert self._executions(public) == self._executions(command_line)
        assert len(self._executions(public)) == 4 * loaded.workload.statements
        assert public["power_at_size"] == pytest.approx(command_line["power_at_size"], rel=0.01)
        assert public["power_at_size"] > 0

    @staticmethod
    def _executions(result: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [
            (row["query_id"], row.get("stream_id"), row.get("iteration"), row.get("run_type"))
            for row in result["query_results"]
        ]


class TestFixedClock:
    def test_power_at_size_uses_the_geometric_mean_and_excludes_generation(
        self, loaded: Loaded, caller: Caller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FixedClock(monkeypatch, loaded.workload.driver_module)
        benchmark = loaded.benchmark()
        clock.charge_generation(monkeypatch, benchmark)
        clock.charge_execution(monkeypatch)

        result = caller.adapter.run_power_test(benchmark, connection=caller.connection, iterations=1, warm_up=False)

        assert len(clock.durations) == loaded.workload.statements
        assert clock.now >= GENERATION_SECONDS
        assert result["power_at_size"] == pytest.approx(
            3600 * SCALE_FACTOR / _geometric_mean(clock.durations), rel=0.01
        )


class TestOptions:
    @pytest.mark.parametrize(
        "option",
        [{"scale_factor": 10.0}, {"dialect": "sqlite"}, {"test_execution_type": "standard"}, {"official": True}],
    )
    def test_an_option_that_contradicts_the_run_is_refused(
        self, loaded: Loaded, caller: Caller, option: dict[str, Any]
    ) -> None:
        with pytest.raises(ValueError, match=next(iter(option))):
            caller.adapter.run_power_test(loaded.benchmark(), connection=caller.connection, **option)
        caller.assert_session_intact()

    def test_a_missing_connection_is_refused(self, loaded: Loaded, caller: Caller) -> None:
        with pytest.raises(ValueError, match="connection=None"):
            caller.adapter.run_power_test(loaded.benchmark(), connection=None)

    def test_warm_up_false_runs_measured_queries_only(self, loaded: Loaded, caller: Caller) -> None:
        result = caller.adapter.run_power_test(
            loaded.benchmark(), connection=caller.connection, iterations=1, warm_up=False, validation=False
        )

        assert len(result["query_results"]) == loaded.workload.statements
        assert {row["run_type"] for row in result["query_results"]} == {"measurement"}
        assert get_validation_mode_context() is None


class _ChargedConnection:
    def __init__(self, connection: Any, clock: FixedClock | None = None) -> None:
        self._connection = connection
        self._clock = clock

    def execute(self, sql: str) -> Any:
        if self._clock is not None and not re.fullmatch(r"SELECT COUNT\(\*\) FROM \w+", sql):
            self._clock.execute()
        return self._connection.execute(sql)

    def fetchall(self) -> Any:
        return self._connection.fetchall()

    def close(self) -> None:
        raise AssertionError("the run closed a connection it does not own")


@pytest.fixture(scope="module")
def tpcds_database(tmp_path_factory: pytest.TempPathFactory):
    loaded = _load(WORKLOADS["tpcds"], tmp_path_factory)
    connection = duckdb.connect(str(loaded.path))
    yield connection, loaded.directory
    connection.close()


class TestTPCDSBenchmarkPowerMethod:
    def test_fixed_clock_metric_excludes_generation(self, tpcds_database, monkeypatch: pytest.MonkeyPatch) -> None:
        connection, directory = tpcds_database
        benchmark = TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=directory)
        clock = FixedClock(monkeypatch, tpcds_power)
        clock.charge_generation(monkeypatch, benchmark)

        result = benchmark.run_power_test(_ChargedConnection(connection, clock), dialect="duckdb", warm_up=False)

        assert result["success"] is True, result["errors"]
        assert len(clock.durations) == len(result["query_results"]) == 103
        assert result["scale_factor"] == SCALE_FACTOR
        assert result["total_time"] == pytest.approx(sum(clock.durations))
        assert result["power_at_size"] == pytest.approx(
            3600 * SCALE_FACTOR / _geometric_mean(clock.durations), rel=0.01
        )
        assert connection.execute("SELECT 1").fetchall() == [(1,)]

    def test_data_of_another_scale_factor_is_refused(self, tpcds_database) -> None:
        connection, directory = tpcds_database

        result = TPCDSBenchmark(scale_factor=10.0, output_dir=directory).run_power_test(connection, dialect="duckdb")

        assert result["success"] is False
        assert result["power_at_size"] == 0.0
        assert result["query_results"] == {}
        assert "store_sales has" in result["errors"][0]

    def test_empty_tables_are_refused(self, tmp_path: Path) -> None:
        connection = duckdb.connect()
        DuckDBAdapter().create_schema(TPCDS(scale_factor=SCALE_FACTOR, output_dir=tmp_path), connection)

        result = TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=tmp_path).run_power_test(
            connection, dialect="duckdb"
        )

        assert result["success"] is False
        assert result["power_at_size"] == 0.0
        assert "item has 0 rows" in result["errors"][0]

    def test_a_query_left_out_of_the_stream_withholds_the_metric(
        self, tpcds_database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connection, directory = tpcds_database
        benchmark = TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=directory)
        queries = benchmark.get_queries()
        del queries["6"]
        monkeypatch.setattr(benchmark, "get_queries", lambda: queries)

        result = benchmark.run_power_test(connection, dialect="duckdb", warm_up=False)

        assert all(row["status"] == "success" for row in result["query_results"].values())
        assert result["success"] is False
        assert result["power_at_size"] == 0.0
        assert "did not run queries [6]" in result["errors"][0]

    def test_the_official_run_reports_the_same_metric(self, tpcds_database, monkeypatch: pytest.MonkeyPatch) -> None:
        connection, directory = tpcds_database
        benchmark = TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=directory)
        clock = FixedClock(monkeypatch, tpcds_power)

        result = benchmark.run_official_benchmark(
            _ChargedConnection(connection, clock), throughput_test=False, maintenance_test=False, dialect="duckdb"
        )

        measured = clock.durations[-103:]
        assert len(clock.durations) == 2 * 103
        assert result["power_at_size"] == pytest.approx(3600 * SCALE_FACTOR / _geometric_mean(measured), rel=0.01)

    def test_the_open_transaction_of_the_caller_stays_open(self, tpcds_database) -> None:
        connection, directory = tpcds_database
        connection.execute("BEGIN")
        connection.execute("CREATE TABLE uncommitted (value INTEGER)")

        result = TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=directory).run_power_test(
            connection, dialect="duckdb", warm_up=False
        )
        connection.rollback()

        assert result["success"] is True
        with pytest.raises(duckdb.CatalogException):
            connection.execute("SELECT * FROM uncommitted")

    def test_a_failed_query_and_an_exception_leave_the_connection_open(
        self, tpcds_database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connection, directory = tpcds_database
        benchmark = TPCDSBenchmark(scale_factor=SCALE_FACTOR, output_dir=directory)
        with monkeypatch.context() as patched:
            _break_query(patched, tpcds_power, "6")
            failed = benchmark.run_power_test(_ChargedConnection(connection), dialect="duckdb", warm_up=False)
        monkeypatch.setattr(benchmark, "get_query", lambda *args, **kwargs: 1 / 0)
        refused = benchmark.run_power_test(_ChargedConnection(connection), dialect="duckdb", warm_up=False)

        assert failed["query_results"][6]["status"] == "failed"
        assert sum(row["status"] == "failed" for row in failed["query_results"].values()) == 1
        for result in (failed, refused):
            assert result["success"] is False
            assert result["power_at_size"] == 0.0
            assert result["errors"]
        assert connection.execute("SELECT 1").fetchall() == [(1,)]
