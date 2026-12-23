#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
ROWS = 1_000_000
EXTRA = 100_000
MINIMUM_SWITCHES = 10
MAXIMUM_SWITCHES = 80
WANTED_OVERLAPS = 30
State = tuple[int, ...]


def reader_harness() -> Any:
    path = ROOT / "tests" / "integration" / "core" / "test_tpcdi_concurrent_reader_visibility.py"
    spec = importlib.util.spec_from_file_location("reader_visibility", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT))
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def fingerprint(table: str) -> str:
    return f"SELECT count(*), coalesce(sum(v), 0), min(ver), max(ver) FROM {table}"


def measure(
    harness: Any,
    write: Callable[[str], None],
    read: Callable[[str], State],
    table: str,
    statement: Callable[[int], list[str]],
    expected: Callable[[int], State],
) -> dict[str, Any]:
    flight = {"switching": False, "overlaps": 0, "done": 0}
    intervals: list[tuple[float, float]] = []

    def observed() -> State | str:
        before = flight["switching"]
        try:
            state: State | str = read(fingerprint(table))
        except Exception as error:
            state = f"{type(error).__name__}: {str(error)[:600]}"
        if before or flight["switching"]:
            flight["overlaps"] += 1
        return state

    def switch_many() -> None:
        for number in range(MAXIMUM_SWITCHES):
            if number >= MINIMUM_SWITCHES and flight["overlaps"] >= WANTED_OVERLAPS:
                return
            started = harness.mono_time()
            flight["switching"] = True
            try:
                for sql in statement(number):
                    write(sql)
            finally:
                flight["switching"] = False
                intervals.append((started, harness.mono_time()))
            flight["done"] += 1
            time.sleep(0.05)

    reads, _, failures = harness.run_reads(switch_many, observed, None, 0)
    switches = flight["done"]
    valid = {expected(number): number for number in range(switches + 2)}
    overlapping = [
        item for item in reads if any(item.started < end and item.finished > start for start, end in intervals)
    ]
    saw = Counter()
    for item in reads:
        crossed = [n for n, (start, end) in enumerate(intervals) if item.started < end and item.finished > start]
        if not crossed:
            continue
        if isinstance(item.state, str):
            saw["none"] += 1
        elif item.state == expected(crossed[0]):
            saw["old"] += 1
        elif item.state in {expected(n + 1) for n in crossed}:
            saw["new"] += 1
        elif item.state in valid:
            saw["whole_other_version"] += 1
        else:
            saw["mix"] += 1
    errors = Counter(item.state for item in reads if isinstance(item.state, str))
    other = Counter(item.state for item in reads if not isinstance(item.state, str) and item.state not in valid)
    seen = Counter(item.state for item in reads if not isinstance(item.state, str) and item.state in valid)
    try:
        final: State | str = read(fingerprint(table))
    except Exception as error:
        final = f"{type(error).__name__}: {str(error)[:600]}"
    return {
        "switches": switches,
        "reads": len(reads),
        "overlapping_reads": len(overlapping),
        "overlapping_whole": len([i for i in overlapping if not isinstance(i.state, str) and i.state in valid]),
        "overlapping_errors": len([i for i in overlapping if isinstance(i.state, str)]),
        "overlapping_partial": len([i for i in overlapping if not isinstance(i.state, str) and i.state not in valid]),
        "overlapping_saw": {name: saw[name] for name in ("old", "new", "mix", "none", "whole_other_version")},
        "distinct_whole_states_seen": len(seen),
        "errors": [{"count": count, "error": error} for error, count in errors.most_common(4)],
        "partial_states": [{"count": count, "state": state} for state, count in other.most_common(4)],
        "writer_error": str(failures[0])[:1500] if failures else None,
        "final_state": final,
    }


def merge_statement(table: str, source: str) -> str:
    return (
        f"MERGE INTO {table} AS t USING {source} AS s ON t.k = s.k "
        "WHEN MATCHED AND s.op = 'D' THEN DELETE "
        "WHEN MATCHED THEN UPDATE SET v = s.v, ver = s.ver "
        "WHEN NOT MATCHED AND s.op <> 'D' THEN INSERT (k, v, ver) VALUES (s.k, s.v, s.ver)"
    )


def probe(
    harness: Any,
    write: Callable[[str], None],
    read: Callable[[str], State],
    create: Callable[[str, str], None],
    methods: dict[str, Callable[[str, int], list[str]]],
    label: str,
    suffix: str = "",
    register: Callable[[str], None] = lambda table: None,
) -> None:
    whole = {0: read(fingerprint("src_a")), 1: read(fingerprint("src_b"))}
    delta = read(fingerprint("src_delta"))
    for name, statement in methods.items():
        table = f"target_{name}{suffix}"
        report: dict[str, Any] = {"label": label, "method": name}
        try:
            create(table, "SELECT * FROM src_a")
            register(table)
            if name == "append":

                def expected(number: int) -> State:
                    base = whole[0]
                    if number == 0:
                        return base
                    return (
                        base[0] + number * delta[0],
                        base[1] + number * delta[1],
                        min(base[2], delta[2]),
                        max(base[3], delta[3]),
                    )

            else:

                def expected(number: int) -> State:
                    return whole[number % 2]

            report["statement"] = statement(table, 0)
            report.update(measure(harness, write, read, table, lambda number: statement(table, number), expected))
        except Exception as error:
            report["setup_error"] = f"{type(error).__name__}: {str(error)[:1500]}"
        print("SWITCH-RESULT " + json.dumps(report, default=str), flush=True)


def target(number: int) -> str:
    return "src_b" if number % 2 == 0 else "src_a"


def merge_source(number: int) -> str:
    return "merge_b" if number % 2 == 0 else "merge_a"


def methods_for(replace: Callable[[str, str], list[str]]) -> dict[str, Callable[[str, int], list[str]]]:
    return {
        "replace": lambda table, number: replace(table, f"SELECT * FROM {target(number)}"),
        "insert_overwrite": lambda table, number: [f"INSERT OVERWRITE TABLE {table} SELECT * FROM {target(number)}"],
        "merge": lambda table, number: [merge_statement(table, merge_source(number))],
        "append": lambda table, number: [f"INSERT INTO {table} SELECT * FROM src_delta"],
    }


SOURCES = (
    ("src_a", "SELECT k, k AS v, 0 AS ver FROM keys_a"),
    ("src_b", "SELECT k, k + 1 AS v, 1 AS ver FROM keys_b"),
    ("src_delta", f"SELECT k + {ROWS * 10} AS k, k AS v, 0 AS ver FROM keys_delta"),
    ("merge_b", "SELECT k, v, ver, 'U' AS op FROM src_b"),
    (
        "merge_a",
        f"SELECT k, v, ver, 'U' AS op FROM src_a UNION ALL SELECT k, v, ver, 'D' AS op FROM src_b WHERE k >= {ROWS}",
    ),
)
KEY_SETS = (("keys_a", ROWS), ("keys_b", ROWS + EXTRA), ("keys_delta", EXTRA))


def trino_engine(harness: Any) -> None:
    import trino

    def connect() -> Any:
        return trino.dbapi.connect(host="localhost", port=18080, user="benchbox", catalog="iceberg", schema="probe")

    writer, reader = connect(), connect()

    def run(connection: Any, sql: str) -> list[list[Any]]:
        cursor = connection.cursor()
        cursor.execute(sql)
        return cursor.fetchall()

    def write(sql: str) -> None:
        run(writer, sql)

    def read(sql: str) -> State:
        return tuple(run(reader, sql)[0])

    def create(table: str, select: str) -> None:
        write(f"CREATE TABLE {table} AS {select}")

    write("CREATE SCHEMA IF NOT EXISTS iceberg.probe")
    print("SWITCH-VERSION " + str(run(writer, "SELECT version()")), flush=True)
    for name, count in KEY_SETS:
        create(
            name,
            f"SELECT a.x * 1000 + b.y AS k FROM UNNEST(sequence(0, {count // 1000 - 1})) a(x) "
            "CROSS JOIN UNNEST(sequence(0, 999)) b(y)",
        )
    for name, select in SOURCES:
        create(name, select)
    methods = methods_for(lambda table, select: [f"CREATE OR REPLACE TABLE {table} AS {select}"])
    methods["control_drop_create"] = lambda table, number: [
        f"DROP TABLE {table}",
        f"CREATE TABLE {table} AS SELECT * FROM {target(number)}",
    ]
    probe(harness, write, read, create, methods, "trino-iceberg-separate-connection")


def spark_sessions(engine: str, table_format: str, base: Path) -> tuple[Any, Any]:
    from pyspark.sql import SparkSession

    if engine == "lakesail":
        builder = SparkSession.builder.remote("sc://localhost:50051")
        writer = builder.create()
        independent = builder.create()
    else:
        builder = (
            SparkSession.builder.master("local[4]")
            .config("spark.driver.memory", "6g")
            .config("spark.sql.shuffle.partitions", "8")
            .config("spark.scheduler.mode", "FAIR")
        )
        if table_format == "delta":
            from delta import configure_spark_with_delta_pip

            builder = builder.config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension").config(
                "spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"
            )
            builder = builder.config("spark.sql.warehouse.dir", str(base / "warehouse"))
            writer = configure_spark_with_delta_pip(builder).getOrCreate()
        else:
            from pyspark import __version__ as version

            line = ".".join(version.split(".")[:2])
            writer = (
                builder.config("spark.jars.packages", f"org.apache.iceberg:iceberg-spark-runtime-{line}_2.13:1.12.0")
                .config("spark.sql.extensions", "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions")
                .config("spark.sql.catalog.ice", "org.apache.iceberg.spark.SparkCatalog")
                .config("spark.sql.catalog.ice.type", "hadoop")
                .config("spark.sql.catalog.ice.warehouse", str(base / "warehouse"))
                .config("spark.sql.catalog.ice.cache-enabled", "false")
                .config("spark.sql.defaultCatalog", "ice")
                .getOrCreate()
            )
            writer.sql("CREATE NAMESPACE IF NOT EXISTS probe")
            writer.sql("USE ice.probe")
        independent = writer.newSession()
        if table_format == "iceberg":
            independent.sql("USE ice.probe")
    return writer, independent


def location_for(engine: str, table_format: str, base: Path) -> Callable[[str], str]:
    needed = engine == "lakesail" and table_format == "iceberg"
    return lambda table: f"LOCATION '{base}/tables/{table}'" if needed else ""


def spark_engine(harness: Any, engine: str, table_format: str) -> None:
    base = Path(f"/tmp/switch-probe/{engine}-{table_format}")
    writer, independent = spark_sessions(engine, table_format, base)
    print(f"SWITCH-VERSION client {writer.version}", flush=True)

    using = f"USING {table_format}"
    properties = ""
    if engine == "lakesail" and table_format == "iceberg":
        properties = (
            "TBLPROPERTIES ('write.delete.mode'='merge-on-read', 'write.merge.mode'='merge-on-read', "
            "'write.update.mode'='merge-on-read')"
        )

    def write(sql: str) -> None:
        writer.sql(sql).collect()

    def reading(session: Any) -> Callable[[str], State]:
        return lambda sql: tuple(session.sql(sql).collect()[0])

    located_only = location_for(engine, table_format, base)

    def sources() -> None:
        for name, count in KEY_SETS:
            write(f"CREATE TABLE {name} {using} {located_only(name)} AS SELECT id AS k FROM range({count})")
        for name, select in SOURCES:
            write(f"CREATE TABLE {name} {using} {located_only(name)} AS {select}")

    def managed_create(table: str, select: str) -> None:
        write(f"CREATE TABLE {table} {using} {located_only(table)} {properties} AS {select}")

    def managed_replace(table: str, select: str) -> list[str]:
        return [f"CREATE OR REPLACE TABLE {table} {using} {located_only(table)} {properties} AS {select}"]

    def methods(replace: Callable[[str, str], list[str]]) -> dict[str, Callable[[str, int], list[str]]]:
        found = methods_for(replace)
        found["control_drop_create"] = lambda table, number: [
            f"DROP TABLE {table}",
            *[
                sql.replace("CREATE OR REPLACE TABLE", "CREATE TABLE")
                for sql in replace(table, f"SELECT * FROM {target(number)}")
            ],
        ]
        return found

    sources()
    if engine == "pyspark":
        label = f"pyspark-{table_format}-new-session"
        probe(harness, write, reading(independent), managed_create, methods(managed_replace), label)
        return

    label = f"lakesail-{table_format}-same-session-managed"
    probe(harness, write, reading(writer), managed_create, methods(managed_replace), label)
    if properties:

        def default_create(table: str, select: str) -> None:
            write(f"CREATE TABLE {table} {using} {located_only(table)} AS {select}")

        merge = {"merge": methods(managed_replace)["merge"]}
        label = f"lakesail-{table_format}-default-table-properties"
        probe(harness, write, reading(writer), default_create, merge, label, "_default")

    def location(table: str) -> str:
        return f"'{base}/location/{table}'"

    def located_create(table: str, select: str) -> None:
        write(f"CREATE TABLE {table} {using} LOCATION {location(table)} {properties} AS {select}")

    def register(table: str) -> None:
        independent.sql(f"CREATE TABLE {table} {using} LOCATION {location(table)}").collect()

    def located_replace(table: str, select: str) -> list[str]:
        return [f"CREATE OR REPLACE TABLE {table} {using} LOCATION {location(table)} {properties} AS {select}"]

    def located_read(sql: str) -> State:
        return reading(independent if "FROM target_" in sql else writer)(sql)

    label = f"lakesail-{table_format}-separate-session-location"
    probe(harness, write, located_read, located_create, methods(located_replace), label, "_located", register)


def main() -> None:
    harness = reader_harness()
    engine = sys.argv[1]
    if engine == "trino":
        trino_engine(harness)
    else:
        spark_engine(harness, engine, sys.argv[2])


if __name__ == "__main__":
    main()
