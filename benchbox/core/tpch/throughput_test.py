import concurrent.futures
import contextlib
import contextvars
import logging
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from benchbox.core.plan_capture_phase import (
    propagate_query_execution_metadata,
    propagate_row_count_validation,
)
from benchbox.core.result_receipt import cursor_result_count
from benchbox.core.results.fetch_mode import ConversionClock
from benchbox.core.results.platform_timing import throughput_stream_context
from benchbox.core.throughput.result import (
    ThroughputResult,
    ThroughputStreamResult,
    throughput_stream_ids,
    throughput_stream_numbering,
)
from benchbox.core.throughput.runner import (
    StreamRunner,
    clear_query_in_flight,
    mark_query_in_flight,
    stream_cancel_event,
    stream_stop_requested,
)
from benchbox.core.tpch.power_test import _parse_tpch_query_id
from benchbox.core.tpch.refresh import (
    TPCHRefreshUpdateSet,
    TPCHRF2Baseline,
    TPCHRF2Deletes,
    applied_counts,
    apply_rf1,
    apply_rf2,
    capture_rf2_baseline,
    check_rf1_applied,
    check_rf2_applied,
    generate_refresh_update_sets,
    record_refresh_applied,
    refresh_transactional,
    rf2_precount,
    verify_refresh_stream_totals,
    verify_rf2_reported,
)
from benchbox.core.validation.query_validation import (
    clear_data_refreshed_context,
    set_data_refreshed_context,
)
from benchbox.core.validation.stream_checks import QueryGeneration
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import BoundDatagenBackend, resolve_bound_backend
from benchbox.utils.run_deadline import TIMED_OUT_QUERY_STATUS, failed_query_status


@dataclass
class TPCHThroughputTestConfig:
    scale_factor: float = 1.0
    num_streams: int = 2
    base_seed: int = 42
    stream_timeout: int = 0
    max_workers: Optional[int] = None
    verbose: bool = False
    cancel_on_timeout: bool = False
    query_subset: Optional[list[str]] = None
    min_success_rate: float = 0.99
    refresh_functions: bool = False
    refresh_first_set: int = 1
    official: bool = False
    first_stream_id: int = 1
    run: int = 1


TPCHThroughputStreamResult = ThroughputStreamResult


@dataclass
class TPCHRefreshStreamResult:
    first_set: int
    pairs: list[dict[str, Any]] = field(default_factory=list)
    start_time: str | None = None
    end_time: str | None = None
    start_monotonic: float | None = None
    end_monotonic: float | None = None
    status: str = "PENDING"
    error: str | None = None

    @property
    def success(self) -> bool:
        return self.status == "COMPLETED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_set": self.first_set,
            "pair_count": len(self.pairs),
            "pairs": self.pairs,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "status": self.status,
            "error": self.error,
        }


def _derive_query_seed(seed: int, stream_id: int, position: int, *, official: bool = False) -> int:
    return seed if official else seed + stream_id * 1000 + position


def _stream_permutation(stream_id: int, query_subset: Optional[list[str]]) -> list[int]:
    from benchbox.core.tpch.streams import TPCHStreams

    permutation = list(TPCHStreams.PERMUTATION_MATRIX[stream_id % len(TPCHStreams.PERMUTATION_MATRIX)])
    if not isinstance(query_subset, (list, tuple)) or not query_subset:
        return permutation
    wanted = {_parse_tpch_query_id(query_id) for query_id in query_subset}
    unknown = sorted(wanted - set(permutation))
    if unknown:
        raise ValueError(f"Invalid TPC-H query ids in query_subset: {unknown} (expected 1-22)")
    return [query_id for query_id in permutation if query_id in wanted]


def _logical_stream_id(config: "TPCHThroughputTestConfig", stream_id: int) -> int:
    first_stream_id = config.first_stream_id if isinstance(config.first_stream_id, int) else 1
    return stream_id - first_stream_id + 1


@dataclass
class TPCHThroughputTestResult(ThroughputResult):
    config: TPCHThroughputTestConfig = field(kw_only=True)
    refresh_stream: TPCHRefreshStreamResult | None = None

    @property
    def scale_factor(self) -> float:
        return self.config.scale_factor


class TPCHThroughputTest:
    def __init__(
        self,
        benchmark: Any,
        connection_factory: Callable[[], Any],
        scale_factor: float = 1.0,
        num_streams: int = 2,
        verbose: bool = False,
        dialect: Optional[str] = None,
        refresh_enabled: bool = False,
        refresh_first_set: int = 1,
        refresh_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.benchmark = benchmark
        self.connection_factory = connection_factory
        self.target_dialect = dialect
        self.refresh_connection_factory = refresh_connection_factory
        self.config = TPCHThroughputTestConfig(
            scale_factor=scale_factor,
            num_streams=num_streams,
            verbose=verbose,
            refresh_functions=refresh_enabled,
            refresh_first_set=refresh_first_set,
        )

        self.logger = logging.getLogger(__name__)
        if verbose:
            self.logger.setLevel(logging.INFO)

        self.captured_items: list[tuple[str, str]] = []

        self._rf2_baselines: dict[int, TPCHRF2Baseline] = {}
        self._pregenerated_queries: Optional[dict[int, list[Any]]] = None

    def run(self, config: Optional[TPCHThroughputTestConfig] = None) -> TPCHThroughputTestResult:
        if config is None:
            config = self.config

        start_time = mono_time()
        result = TPCHThroughputTestResult(
            config=config,
            start_time=datetime.now().isoformat(),
            end_time="",
            total_time=0.0,
            throughput_at_size=0.0,
            streams_executed=0,
            streams_successful=0,
            query_throughput=0.0,
            stream_numbering=throughput_stream_numbering(config.first_stream_id),
        )
        refresh_temp_directory = None

        try:
            refresh_temp_directory, update_sets = self._prepare_refresh_sets(config, result)
            if config.verbose:
                self.logger.info("Starting TPC-H Throughput Test")
                self.logger.info(f"Number of streams: {config.num_streams}")
                self.logger.info(f"Scale factor: {config.scale_factor}")

            self._pregenerated_queries = self._pregenerate_stream_queries(config)
            baselines = self._capture_rf2_baselines(update_sets) if config.refresh_functions else {}
            self._rf2_baselines = baselines
            start_time = mono_time()
            result.start_time = datetime.now().isoformat()
            auxiliary_fn = None
            if config.refresh_functions:
                auxiliary_fn = lambda: self._execute_refresh_stream(
                    update_sets,
                    config.num_streams,
                    result.refresh_stream,
                    getattr(config, "_stream_cancel_events", {}).get(0),
                )

            StreamRunner.execute(self._execute_stream, config, result, self.logger, auxiliary_fn=auxiliary_fn)
            self._check_refresh_postconditions(update_sets, result, baselines)

            if result.refresh_stream is not None and result.refresh_stream.status == "PENDING":
                result.refresh_stream.status = "FAILED"
                result.refresh_stream.error = "refresh stream did not start"
                result.refresh_stream.end_time = datetime.now().isoformat()
                result.errors.append("Refresh stream failed: refresh stream did not start")

            result.success = StreamRunner.compute_metrics(result, config, start_time)

            if config.verbose:
                self.logger.info(f"Throughput Test completed in {result.total_time:.3f}s")
                self.logger.info(f"Successful streams: {result.streams_successful}/{config.num_streams}")
                if config.num_streams > 0:
                    success_rate = result.streams_successful / config.num_streams
                    self.logger.info(f"Stream success rate: {success_rate:.2%}")
                self.logger.info(f"Throughput@Size: {result.throughput_at_size:.2f}")
                self.logger.info(f"Query throughput: {result.query_throughput:.2f} queries/sec")

            return result

        except Exception as e:
            result.total_time = elapsed_seconds(start_time)
            result.end_time = datetime.now().isoformat()
            result.success = False
            result.errors.append(f"Throughput Test execution failed: {e}")
            if config.refresh_functions:
                if result.refresh_stream is None:
                    result.refresh_stream = TPCHRefreshStreamResult(first_set=max(1, config.refresh_first_set + 1))
                if result.refresh_stream.status == "PENDING":
                    result.refresh_stream.status = "FAILED"
                    result.refresh_stream.error = str(e)
                    result.refresh_stream.end_time = result.end_time

            if config.verbose:
                self.logger.error(f"Throughput Test failed: {e}")

            return result

        finally:
            if refresh_temp_directory is not None:
                outstanding_future = getattr(result, "_outstanding_futures", {}).get(0)
                if outstanding_future is not None and not outstanding_future.done():
                    outstanding_future.add_done_callback(lambda _future: refresh_temp_directory.cleanup())
                else:
                    refresh_temp_directory.cleanup()

    def _prepare_refresh_sets(
        self, config: TPCHThroughputTestConfig, result: TPCHThroughputTestResult
    ) -> tuple[tempfile.TemporaryDirectory[str] | None, dict[int, TPCHRefreshUpdateSet]]:
        if not config.refresh_functions:
            return None, {}
        if config.num_streams < 1:
            raise ValueError("TPC-H refresh throughput requires at least one query stream")
        if isinstance(config.refresh_first_set, bool) or not isinstance(config.refresh_first_set, int):
            raise TypeError("tpch_refresh_first_set must be an integer")
        if config.refresh_first_set < 1:
            raise ValueError(f"tpch_refresh_first_set must be positive, got {config.refresh_first_set}")
        if self.refresh_connection_factory is None:
            raise RuntimeError("TPC-H refresh throughput requires a separate connection factory")
        temporary = tempfile.TemporaryDirectory(prefix="benchbox-tpch-refresh-")
        refresh_first_set = config.refresh_first_set + 1
        try:
            update_sets = generate_refresh_update_sets(
                scale_factor=config.scale_factor,
                first_set=refresh_first_set,
                count=config.num_streams,
                output_dir=Path(temporary.name),
                backend=self._refresh_backend(),
            )
        except BaseException:
            temporary.cleanup()
            raise
        result.refresh_stream = TPCHRefreshStreamResult(first_set=refresh_first_set)
        return temporary, update_sets

    def _refresh_backend(self) -> BoundDatagenBackend:
        return resolve_bound_backend(self.benchmark)

    def _with_refresh_session(self, action: Callable[[Any], Any]) -> Any:
        if self.refresh_connection_factory is None:
            raise RuntimeError("TPC-H refresh stream requires a separate connection factory")
        connection = self.refresh_connection_factory()
        try:
            return action(connection)
        finally:
            with contextlib.suppress(Exception):
                connection.close()

    def _capture_rf2_baselines(self, update_sets: dict[int, TPCHRefreshUpdateSet]) -> dict[int, TPCHRF2Baseline]:
        return self._with_refresh_session(
            lambda connection: {
                set_id: capture_rf2_baseline(connection, update_set) for set_id, update_set in update_sets.items()
            }
        )

    def _check_refresh_postconditions(
        self,
        update_sets: dict[int, TPCHRefreshUpdateSet],
        result: TPCHThroughputTestResult,
        baselines: dict[int, TPCHRF2Baseline],
    ) -> None:
        refresh_stream = result.refresh_stream
        if refresh_stream is None or refresh_stream.status not in {"COMPLETED", "FAILED"}:
            return
        committed = [
            (pair, function_result)
            for pair in refresh_stream.pairs
            for function_result in pair["functions"]
            if function_result["status"] == "SUCCESS"
        ]
        if not committed:
            return
        stream_failed_before = refresh_stream.status == "FAILED"

        def check(connection: Any) -> None:
            for pair, function_result in committed:
                update_set_id = pair["update_set"]
                update_set = update_sets[update_set_id]
                function_result["check_status"] = "FAILED"
                try:
                    self._check_refresh_function(connection, function_result, update_set, baselines.get(update_set_id))
                except Exception as exc:
                    function_result["duration_ms"] = 0
                    function_result["status"] = "FAILED"
                    function_result["error"] = str(exc)
                    pair["status"] = "FAILED"
                    pair["error"] = str(exc)
                    if not stream_failed_before:
                        refresh_stream.error = (
                            f"refresh set {update_set_id} {function_result['function']} failed: {exc}"
                        )
                    refresh_stream.status = "FAILED"
                    return
                function_result["check_status"] = "PASSED"
            self._verify_refresh_totals(connection, baselines, update_sets, committed)

        try:
            self._with_refresh_session(check)
        except Exception as exc:
            refresh_stream.status = "FAILED"
            if not stream_failed_before:
                refresh_stream.error = f"refresh postcondition check failed: {exc}"
        if stream_failed_before:
            applied_sets = sorted({pair["update_set"] for pair, _ in committed})
            result.errors.append(
                f"Refresh stream: update sets {applied_sets} changed the database before the stream failed; "
                "the database needs a reload before they are applied again"
            )
        elif refresh_stream.status == "FAILED":
            result.errors.append(f"Refresh stream failed: {refresh_stream.error}")

    def _check_refresh_function(
        self,
        connection: Any,
        function_result: dict[str, Any],
        update_set: TPCHRefreshUpdateSet,
        baseline: TPCHRF2Baseline | None,
    ) -> None:
        if function_result["function"] == "RF1":
            check_rf1_applied(connection, update_set, function_result["rows_inserted"])
            return
        if baseline is None:
            raise RuntimeError(f"no RF2 baseline was captured for refresh set {update_set.set_id}")
        verify_rf2_reported(
            update_set,
            baseline,
            TPCHRF2Deletes(orders=function_result["orders_deleted"], lineitems=function_result["lineitems_deleted"]),
        )
        check_rf2_applied(connection, update_set, function_result["orders_deleted"])

    def _verify_refresh_totals(
        self,
        connection: Any,
        baselines: dict[int, TPCHRF2Baseline],
        update_sets: dict[int, TPCHRefreshUpdateSet],
        committed: list[tuple[dict[str, Any], dict[str, Any]]],
    ) -> None:
        verify_refresh_stream_totals(
            connection,
            next(iter(baselines.values())),
            [
                update_sets[pair["update_set"]]
                for pair, function_result in committed
                if function_result["function"] == "RF1"
            ],
            [
                baselines[pair["update_set"]]
                for pair, function_result in committed
                if function_result["function"] == "RF2"
            ],
        )

    def _record_refresh_applied(self, connection: Any) -> None:
        record_refresh_applied(connection)

    def _execute_refresh_stream(
        self,
        update_sets: dict[int, TPCHRefreshUpdateSet],
        num_streams: int,
        refresh_stream: TPCHRefreshStreamResult | None,
        cancel_event: threading.Event | None = None,
    ) -> TPCHRefreshStreamResult:
        if refresh_stream is None:
            raise RuntimeError("TPC-H refresh stream result was not initialized")

        refresh_stream.status = "RUNNING"
        connection = None
        try:
            if self.refresh_connection_factory is None:
                raise RuntimeError("TPC-H refresh stream requires a separate connection factory")
            connection = self.refresh_connection_factory()
            self._record_refresh_applied(connection)
            refresh_stream.start_monotonic = mono_time()
            refresh_stream.start_time = datetime.now().isoformat()
            for offset in range(num_streams):
                if stream_stop_requested(cancel_event):
                    refresh_stream.status = "FAILED"
                    refresh_stream.error = "refresh stream cancelled after timeout"
                    return refresh_stream
                update_set_id = refresh_stream.first_set + offset
                update_set = update_sets[update_set_id]
                pair = {"update_set": update_set_id, "functions": [], "status": "RUNNING", "error": None}
                refresh_stream.pairs.append(pair)
                for function in ("RF1", "RF2"):
                    function_result = self._execute_refresh_function(function, update_set, connection)
                    pair["functions"].append(function_result)
                    if function_result["status"] != "SUCCESS":
                        pair["status"] = "FAILED"
                        pair["error"] = function_result["error"]
                        refresh_stream.error = (
                            f"refresh set {update_set_id} {function} failed: {function_result['error']}"
                        )
                        refresh_stream.status = "FAILED"
                        return refresh_stream

                pair["status"] = "SUCCESS"

            refresh_stream.status = "COMPLETED"
            return refresh_stream
        except Exception as exc:
            refresh_stream.status = "FAILED"
            refresh_stream.error = str(exc)
            return refresh_stream
        finally:
            refresh_stream.end_monotonic = mono_time()
            refresh_stream.end_time = datetime.now().isoformat()
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

    def _execute_refresh_function(
        self,
        function: str,
        update_set: TPCHRefreshUpdateSet,
        connection: Any,
    ) -> dict[str, Any]:
        if function not in {"RF1", "RF2"}:
            raise ValueError(f"Unsupported TPC-H refresh function: {function}")

        counts: dict[str, int] = {"rows": 0}
        status = "FAILED"
        error = None
        duration_ms = 0
        try:
            precounted = (
                rf2_precount(connection, self._rf2_baselines.get(update_set.set_id)) if function == "RF2" else None
            )
            start_time = mono_time()
            if function == "RF1":
                applied = apply_rf1(connection, update_set)
            else:
                applied = apply_rf2(connection, update_set, precounted=precounted)
            duration_ms = max(1, round(elapsed_seconds(start_time) * 1000))
            counts = applied_counts(applied)
            status = "SUCCESS"
        except Exception as exc:
            error = str(exc)

        return {
            "function": function,
            "update_set": update_set.set_id,
            "transactional": refresh_transactional(connection),
            "duration_ms": duration_ms if status == "SUCCESS" else 0,
            **counts,
            "status": status,
            "check_status": "NOT_RUN",
            "error": error,
        }

    def _pregenerate_stream_queries(self, config: TPCHThroughputTestConfig) -> dict[int, list[Any]]:

        def _generate_one_stream(stream_id: int) -> tuple[int, list[Any]]:
            logical_id = _logical_stream_id(config, stream_id)
            seed = config.base_seed + logical_id
            query_permutation = _stream_permutation(logical_id, config.query_subset)
            sql_list: list[Any] = []
            for position, query_id in enumerate(query_permutation):
                stream_seed = _derive_query_seed(seed, logical_id, position, official=config.official)
                try:
                    sql_list.append(self._get_stream_query(query_id, stream_seed, logical_id, config.scale_factor))
                except Exception as exc:
                    sql_list.append(exc)
            return stream_id, sql_list

        stream_queries: dict[int, list[Any]] = {}
        if config.num_streams <= 0:
            return stream_queries

        max_workers = max(1, config.max_workers or config.num_streams)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures: list[concurrent.futures.Future[tuple[int, list[Any]]]] = [
                executor.submit(contextvars.copy_context().run, _generate_one_stream, sid)
                for sid in throughput_stream_ids(config.num_streams, config.first_stream_id)
            ]
            for future in concurrent.futures.as_completed(futures):
                stream_id, sql_list = future.result()
                stream_queries[stream_id] = sql_list

        return stream_queries

    def _get_stream_query(self, query_id: int, stream_seed: int, stream_id: int, scale_factor: float) -> str:
        from benchbox.core.tpch.streams import TPCHStreams

        return self.benchmark.get_query(
            query_id,
            seed=stream_seed,
            params={"stream_id": stream_id % len(TPCHStreams.PERMUTATION_MATRIX)},
            scale_factor=scale_factor,
            dialect=self.target_dialect,
        )

    def _resolve_query_text(
        self,
        pregenerated: Optional[list[Any]],
        position: int,
        stream_id: int,
        seed: int,
        query_id: int,
        config: TPCHThroughputTestConfig,
    ) -> str:
        if pregenerated is not None:
            pre = pregenerated[position]
            if isinstance(pre, BaseException):
                raise pre
            return pre

        stream_seed = _derive_query_seed(seed, stream_id, position, official=config.official)
        return self._get_stream_query(query_id, stream_seed, stream_id, config.scale_factor)

    def _resolve_cancel_event(self, config: TPCHThroughputTestConfig, stream_id: int) -> Optional[threading.Event]:
        return stream_cancel_event(config, stream_id)

    def _cooperative_cancel_requested(
        self,
        cancel_event: Optional[threading.Event],
        config: TPCHThroughputTestConfig,
        stream_id: int,
        position: int,
        total_queries: int,
    ) -> bool:
        if not stream_stop_requested(cancel_event):
            return False
        if config.verbose:
            self.logger.warning(
                f"Stream {stream_id} cooperative cancel signalled; stopping after {position}/{total_queries} queries"
            )
        return True

    def _finalize_stream_outcome(
        self, stream_result: TPCHThroughputStreamResult, cancelled: bool, total_queries: int
    ) -> None:
        if cancelled:
            stream_result.success = False
            stream_result.error = (
                f"Stream cancelled cooperatively after timeout "
                f"({stream_result.queries_executed}/{total_queries} queries completed)"
            )
        else:
            stream_result.success = stream_result.queries_failed == 0

    def _execute_stream(
        self, stream_id: int, seed: int, config: TPCHThroughputTestConfig
    ) -> TPCHThroughputStreamResult:
        with throughput_stream_context():
            return self._execute_stream_body(stream_id, seed, config)

    def _execute_stream_body(
        self, stream_id: int, seed: int, config: TPCHThroughputTestConfig
    ) -> TPCHThroughputStreamResult:
        logical_id = _logical_stream_id(config, stream_id)
        seed = config.base_seed + logical_id
        start_time = mono_time()

        stream_result = TPCHThroughputStreamResult(
            stream_id=stream_id,
            start_time=start_time,
            end_time=0.0,
            duration=0.0,
            queries_executed=0,
            queries_successful=0,
            queries_failed=0,
            start_wall_time=datetime.now().isoformat(),
        )

        connection = None
        try:
            if config.verbose:
                self.logger.info(f"Starting stream {stream_id} with seed {seed}")
            connection = self.connection_factory()
            stream_result.start_time = mono_time()
            stream_result.start_wall_time = datetime.now().isoformat()

            query_permutation = _stream_permutation(logical_id, config.query_subset)

            if config.verbose:
                self.logger.info(f"Stream {stream_id} using TPC-H permutation: {query_permutation}")

            pregenerated = self._pregenerated_queries.get(stream_id) if self._pregenerated_queries is not None else None

            cancel_event = self._resolve_cancel_event(config, stream_id)

            cancelled = False
            for position, query_id in enumerate(query_permutation):
                if self._cooperative_cancel_requested(
                    cancel_event, config, stream_id, position, len(query_permutation)
                ):
                    cancelled = True
                    break

                mark_query_in_flight(config, stream_id, query_id)
                query_start = mono_time()
                conversion_clock = ConversionClock().start()
                query_result: dict[str, Any] = {
                    "query_id": query_id,
                    "position": position + 1,
                    "stream_id": stream_id,
                    "execution_time_seconds": 0.0,
                    "success": False,
                    "error": None,
                    "result_count": 0,
                }

                try:
                    query_text = self._resolve_query_text(pregenerated, position, logical_id, seed, query_id, config)

                    label = f"Stream_{stream_id}_Position_{position + 1}_Query_{query_id}"
                    try:
                        if hasattr(connection, "set_query_context"):
                            connection.set_query_context(
                                query_id,
                                generation=QueryGeneration(
                                    seed=_derive_query_seed(seed, logical_id, position, official=config.official)
                                ),
                            )
                        set_data_refreshed_context(config.refresh_functions)

                        cursor = connection.execute(query_text)

                        if hasattr(cursor, "platform_result"):
                            result_dict = cursor.platform_result
                            propagate_row_count_validation(result_dict, query_result)
                            if result_dict.get("status") == "FAILED":
                                error_msg = result_dict.get(
                                    "error", result_dict.get("row_count_validation_error", "Query validation failed")
                                )
                                raise RuntimeError(error_msg)
                            propagate_query_execution_metadata(result_dict, query_result)

                        if hasattr(connection, "commit"):
                            connection.commit()
                    finally:
                        clear_data_refreshed_context()
                        if hasattr(self, "captured_items"):
                            self.captured_items.append((label, query_text))

                    result_count = cursor_result_count(cursor)
                    execution_time = max(0.0, elapsed_seconds(query_start) - conversion_clock.finish())

                    query_result.update(
                        {
                            "execution_time_seconds": execution_time,
                            "success": True,
                            "result_count": result_count,
                        }
                    )

                    stream_result.queries_successful += 1

                except Exception as e:
                    execution_time = elapsed_seconds(query_start)
                    timed_out = failed_query_status() == TIMED_OUT_QUERY_STATUS
                    query_result.update(
                        {
                            "execution_time_seconds": execution_time,
                            "success": False,
                            "timed_out": timed_out,
                            "error": str(e),
                        }
                    )

                    stream_result.queries_failed += 1

                    if config.verbose:
                        self.logger.error(f"Stream {stream_id} Query {query_id} failed: {e}")

                stream_result.query_results.append(query_result)
                stream_result.queries_executed += 1
                clear_query_in_flight(config, stream_id)

            self._finalize_stream_outcome(stream_result, cancelled, len(query_permutation))

            if config.verbose:
                self.logger.info(
                    f"Stream {stream_id} completed: "
                    f"{stream_result.queries_successful}/{stream_result.queries_executed} successful"
                )

        except Exception as e:
            stream_result.error = str(e)
            stream_result.success = False

            if config.verbose:
                self.logger.error(f"Stream {stream_id} failed: {e}")

        finally:
            stream_result.end_time = mono_time()
            stream_result.end_wall_time = datetime.now().isoformat()
            stream_result.duration = stream_result.end_time - stream_result.start_time

            if connection is not None:
                try:
                    connection.close()
                except Exception as close_error:
                    if config.verbose:
                        self.logger.warning(f"Failed to close connection for stream {stream_id}: {close_error}")

        return stream_result

    def validate_results(self, result: TPCHThroughputTestResult) -> bool:
        if not result.success:
            return False

        if result.streams_executed != result.config.num_streams:
            return False

        if result.streams_successful != result.config.num_streams:
            return False

        if result.errors or result.throughput_at_size is None or result.throughput_at_size <= 0:
            return False

        return all(
            stream_result.queries_executed
            == len(
                _stream_permutation(
                    _logical_stream_id(result.config, stream_result.stream_id), result.config.query_subset
                )
            )
            for stream_result in result.stream_results
        )
