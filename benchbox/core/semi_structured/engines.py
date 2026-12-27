from __future__ import annotations

import os
import signal
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from types import ModuleType

from benchbox.sql_compat.semi_structured import translate_variant_query
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.spark_local import failed_task_attempts, local_master

from .queries import external_queries

_MULTI_FILE_GAPS = {
    "datafusion": (
        "the binding cannot combine Variant columns from several files: UNION ALL of files with different "
        "physical shredding fails (Binary versus BinaryView Variant storage)"
    ),
}


def _load_datafusion() -> ModuleType:
    try:
        binding = import_module("benchbox_datafusion_variant")
    except ModuleNotFoundError as exc:
        if exc.name != "benchbox_datafusion_variant":
            raise
        raise RuntimeError("Install the optional binding from bindings/datafusion_variant") from exc
    if getattr(binding, "DATAFUSION_VERSION", None) != "56.0.0":
        raise RuntimeError("Rebuild the optional binding with DataFusion 56.0.0")
    return binding


def require_spark_variant(version: str) -> str:
    major = version.split(".", 1)[0]
    if not major.isdigit() or int(major) < 4:
        raise RuntimeError(f"Spark 4 or later is required for VARIANT; found {version}")
    return version


def _load_spark() -> ModuleType:
    try:
        spark = import_module("pyspark")
    except ModuleNotFoundError as exc:
        if exc.name != "pyspark":
            raise
        raise RuntimeError("Install the optional PySpark 4 package and configure Java") from exc
    require_spark_variant(spark.__version__)
    return spark


def query_gaps(engine: str, file_count: int) -> dict[str, str]:
    if engine not in {"datafusion", "spark"}:
        raise ValueError(f"Unsupported external engine: {engine}")
    reason = _MULTI_FILE_GAPS.get(engine) if file_count > 1 else None
    return {} if reason is None else dict.fromkeys(external_queries(), reason)


def engine_version(engine: str) -> str:
    if engine == "datafusion":
        return str(_load_datafusion().DATAFUSION_VERSION)
    if engine == "spark":
        return str(_load_spark().__version__)
    raise ValueError(f"Unsupported external engine: {engine}")


@contextmanager
def _spark_reader(
    paths: list[Path], threads: int, attempts: list[int | None]
) -> Iterator[Callable[[str], list[tuple]]]:
    spark = _load_spark()
    from pyspark.sql import SparkSession
    from pyspark.sql.types import VariantType

    from benchbox.platforms.spark import _ensure_compatible_java

    environment = os.environ.copy()
    interrupt_handler = signal.getsignal(signal.SIGINT)
    context = None
    session = None
    try:
        _ensure_compatible_java()
        config = spark.SparkConf().setMaster(local_master(threads)).setAppName("BenchBox Variant reader")
        config.set("spark.ui.enabled", "false")
        context = spark.SparkContext(conf=config)
        session = SparkSession(context)
        runtime_version = require_spark_variant(session.version)
        if runtime_version != spark.__version__:
            raise RuntimeError(f"PySpark {spark.__version__} does not match the Spark runtime {runtime_version}")
        session.conf.set("spark.sql.variant.allowReadingShredded", "true")
        session.conf.set("spark.sql.shuffle.partitions", str(threads))
        session.conf.set("spark.sql.session.timeZone", "UTC")
        for index, path in enumerate(paths):
            frame = session.read.parquet(str(path))
            if "data" not in frame.schema.names or not isinstance(frame.schema["data"].dataType, VariantType):
                raise ValueError(f"{path}: data must be a Parquet Variant column")
            frame.createOrReplaceTempView(f"event_file_{index}")

        def execute(sql: str) -> list[tuple]:
            return [tuple(row) for row in session.sql(sql).collect()]

        yield execute
    finally:
        try:
            if session is not None:
                attempts.append(failed_task_attempts(session, 0))
                session.stop()
            elif context is not None:
                context.stop()
        finally:
            if signal.getsignal(signal.SIGINT) is not interrupt_handler:
                signal.signal(signal.SIGINT, interrupt_handler)
            for key in set(os.environ) | set(environment):
                if key not in environment:
                    del os.environ[key]
                elif os.environ.get(key) != environment[key]:
                    os.environ[key] = environment[key]


def _execute(
    query: Callable[[str], list[tuple]],
    count: str,
    expected_rows: int,
    sql: dict[str, str],
    rounds: int,
    timings: MutableMapping[str, list[float]] | None,
    on_rows: Callable[[str, int, list[tuple]], None] | None,
) -> dict[str, list[tuple]]:
    count_rows = query(count)[0][0]
    if count_rows != expected_rows:
        raise ValueError(f"Read {count_rows} events; expected {expected_rows}")
    results = {}
    for round_index in range(rounds):
        for query_id, statement in sql.items():
            start = mono_time()
            rows = query(statement)
            seconds = elapsed_seconds(start)
            if timings is not None:
                timings.setdefault(query_id, []).append(seconds)
            if on_rows is not None:
                on_rows(query_id, round_index, rows)
            results[query_id] = rows
    return results


def read_external(
    engine: str,
    files: list[Path],
    query_ids: list[str],
    threads: int,
    *,
    expected_rows: int,
    rounds: int = 1,
    timings: MutableMapping[str, list[float]] | None = None,
    on_rows: Callable[[str, int, list[tuple]], None] | None = None,
    attempts: list[int | None] | None = None,
) -> dict[str, list[tuple]]:
    if engine not in {"datafusion", "spark"}:
        raise ValueError(f"Unsupported external engine: {engine}")
    requested = set(query_ids)
    if len(requested) != len(query_ids):
        raise ValueError("Duplicate external query IDs")
    canonical = external_queries()
    unknown = sorted(requested - canonical.keys())
    if unknown:
        raise ValueError(f"Unsupported external queries: {', '.join(unknown)}")
    gaps = query_gaps(engine, len(files))
    if blocked := sorted(requested & gaps.keys()):
        raise ValueError(f"{engine} cannot run {', '.join(blocked)}: {gaps[blocked[0]]}")
    if threads < 1 or rounds < 1 or not files:
        raise ValueError("A positive thread count and round count and at least one Parquet file are required")
    paths = [path.resolve(strict=True) for path in files]
    for path in paths:
        if not path.is_file():
            raise ValueError(f"Expected a Parquet file, not {path}")
    if not query_ids:
        return {}
    sql = {key: translate_variant_query(engine, canonical[key], len(paths)) for key in query_ids}
    count = translate_variant_query(engine, "SELECT count(*) FROM events", len(paths))
    if engine == "datafusion":
        session = _load_datafusion().Session([path.as_uri() for path in paths], threads)
        return _execute(session.query, count, expected_rows, sql, rounds, timings, on_rows)
    with _spark_reader(paths, threads, [] if attempts is None else attempts) as query:
        return _execute(query, count, expected_rows, sql, rounds, timings, on_rows)
