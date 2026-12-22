from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from benchbox.utils.clock import elapsed_seconds, mono_time

BENCHMARK = "tpch"
SCALE = 0.01
PARTS = 4
RUNS_ROOT = Path.home() / "Developer" / "benchmark_runs"
DEFAULT_MASTER = "local-cluster[2,1,1024]"
MANIFEST = "_datagen_manifest.json"
ALWAYS = 99


def slice_task(items):
    import json
    import os
    import re
    import time
    from pathlib import Path

    from pyspark import TaskContext

    from benchbox.core import native_parts
    from benchbox.core.native_parts import PartSetError, generate_part_slice, parse_part_spec
    from benchbox.utils.part_publication import publish_json

    context = TaskContext.get()
    executor = re.search(r"executorId=([^&]+)", os.environ.get("SPARK_LOG_URL_STDERR", ""))
    for item in items:
        record = {
            "spec": item["spec"],
            "scale": item["scale"],
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "executor": executor.group(1) if executor else None,
            "stage": context.stageId(),
            "partition": context.partitionId(),
            "attempt": context.attemptNumber(),
            "task_attempt_id": context.taskAttemptId(),
            "started": time.time(),
        }
        with open(item["evidence"], "a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")
        fault = item.get("fault")
        if fault and context.attemptNumber() < fault["attempts"]:
            if fault["kind"] == "crash":

                def crash(directory, staging, target, previous, stamp, generated):
                    if previous is None:
                        publish_json(target, stamp)
                    os._exit(17)

                native_parts._publish_part = crash
            else:
                generate = native_parts._generate_missing

                def fail(*args):
                    generate(*args)
                    raise RuntimeError("injected failure after generation")

                native_parts._generate_missing = fail
        try:
            generate_part_slice("tpch", item["scale"], Path(item["dir"]), parse_part_spec(item["spec"]))
            record["status"] = "ok"
        except PartSetError as exc:
            record["status"] = "rejected"
            record["error"] = str(exc)
        yield record


def arrow_task_factory(table: str, parts: int, scale: float, evidence: str):
    def arrow_task(batches):
        import json
        import os
        import re
        from pathlib import Path

        import benchbox_datagen
        import pyarrow as pa
        from pyspark import TaskContext

        context = TaskContext.get()
        for _ in batches:
            pass
        part = context.partitionId() + 1
        reader = pa.RecordBatchReader.from_stream(benchbox_datagen.generate_table("tpch", table, scale, part, parts))
        rows = 0
        for batch in reader:
            rows += batch.num_rows
            yield batch
        executor = re.search(r"executorId=([^&]+)", os.environ.get("SPARK_LOG_URL_STDERR", ""))
        record = {
            "table": table,
            "part": part,
            "rows": rows,
            "pid": os.getpid(),
            "executor": executor.group(1) if executor else None,
            "attempt": context.attemptNumber(),
        }
        Path(evidence, f"{table}.{part}.json").write_text(json.dumps(record), encoding="utf-8")

    return arrow_task


class Report:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.evidence: dict[str, Any] = {}

    def check(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if detail is None else f": {detail}"), flush=True)
        return bool(ok)

    @property
    def passed(self) -> bool:
        return all(entry["ok"] for entry in self.checks)


def resolve_java_home(requested: str | None) -> str:
    home = requested or os.environ.get("JAVA_HOME")
    if not home:
        home = subprocess.run(
            ["/usr/libexec/java_home", "-v", "17"], capture_output=True, text=True, check=True
        ).stdout.strip()
    version = subprocess.run([f"{home}/bin/java", "-version"], capture_output=True, text=True, check=True).stderr
    if not re.search(r'version "17\.', version):
        raise SystemExit(f"Java 17 is required, found: {version.splitlines()[0]}")
    return home


def start_spark(master: str, root: Path, java_home: str):
    import pyspark
    from pyspark.sql import SparkSession

    os.environ["JAVA_HOME"] = java_home
    package = Path(pyspark.__file__).parent
    home = root / "spark-home"
    home.mkdir(parents=True)
    for entry in package.iterdir():
        if entry.name not in {"work", "logs"}:
            (home / entry.name).symlink_to(entry)
    os.environ["SPARK_HOME"] = str(home)
    os.environ["SPARK_LOCAL_DIRS"] = str(root / "spark-local")
    os.environ["PYSPARK_PYTHON"] = sys.executable
    os.environ["PYSPARK_DRIVER_PYTHON"] = sys.executable
    session = (
        SparkSession.builder.master(master)
        .appName("part-set-spark-qualification")
        .config("spark.driver.memory", "1g")
        .config("spark.driver.bindAddress", "127.0.0.1")
        .config("spark.driver.host", "127.0.0.1")
        .config("spark.ui.enabled", "false")
        .config("spark.python.worker.reuse", "false")
        .config("spark.task.maxFailures", "2")
        .config("spark.sql.shuffle.partitions", "2")
        .config("spark.sql.warehouse.dir", str(root / "warehouse"))
        .config("spark.local.dir", str(root / "spark-local"))
        .getOrCreate()
    )
    session.sparkContext.setLogLevel("ERROR")
    return session


def item(directory: Path, evidence: Path, spec: str, **extra: Any) -> dict[str, Any]:
    return {"dir": str(directory), "evidence": str(evidence), "spec": spec, "scale": SCALE, **extra}


def run_items(spark, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return spark.sparkContext.parallelize(items, len(items)).mapPartitions(slice_task).collect()


def attempts(evidence: Path) -> list[dict[str, Any]]:
    if not evidence.exists():
        return []
    return [json.loads(line) for line in evidence.read_text(encoding="utf-8").splitlines()]


def stamps_of(directory: Path) -> dict[str, Any]:
    from benchbox.core.native_parts import part_stamp_paths

    return {path.name: json.loads(path.read_text(encoding="utf-8")) for path in part_stamp_paths(directory)}


def listing(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if not path.name.startswith("."))


def debris(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name.startswith("."))


def file_state(directory: Path, names: list[str]) -> dict[str, tuple[int, int]]:
    return {name: ((directory / name).stat().st_mtime_ns, (directory / name).stat().st_size) for name in names}


def part_files(stamps: dict[str, Any], parts: set[int]) -> list[str]:
    return sorted(
        entry["file"] for stamp in stamps.values() if stamp["selected_parts"][0] in parts for entry in stamp["files"]
    )


def rejects_verification(report: Report, name: str, directory: Path, needle: str) -> None:
    from benchbox.core.native_parts import PartSetError, verify_part_set

    try:
        verify_part_set(directory)
    except PartSetError as exc:
        report.check(name, needle in str(exc), str(exc).splitlines()[-1][:200])
    else:
        report.check(name, False, "verification unexpectedly passed")


def matches_clean(report: Report, name: str, clean: Path, directory: Path) -> None:
    from benchbox.core.native_parts import part_stamps_digest, verify_part_set

    verify_part_set(directory)
    report.check(f"{name}: stamps identical to clean run", stamps_of(directory) == stamps_of(clean))
    report.check(
        f"{name}: stamps digest identical to clean run",
        part_stamps_digest(directory) == part_stamps_digest(clean),
        part_stamps_digest(directory)[:16],
    )
    report.check(f"{name}: published file set identical to clean run", listing(directory) == listing(clean))
    leftovers = debris(directory)
    report.check(
        f"{name}: only interrupted attempts may leave private staging",
        all(name in {"retry", "fault"} and path.startswith(".part-attempt-") for path in leftovers),
        leftovers,
    )


def range_problems(stamps: dict[str, Any]) -> list[str]:
    ranges: dict[str, list[tuple[int, int, int]]] = {}
    for stamp in stamps.values():
        for entry in stamp["files"]:
            ranges.setdefault(entry["table"], []).append((entry["part"], *entry["range"]))
    problems = []
    for table, spans in ranges.items():
        spans.sort()
        if spans[0][1] != 0 or any(later[1] != earlier[2] for earlier, later in zip(spans, spans[1:], strict=False)):
            problems.append(f"{table}: {spans}")
    return problems


def clean_run(report: Report, spark, root: Path) -> Path:
    directory, evidence = root / "clean" / BENCHMARK, root / "evidence" / "clean.jsonl"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    results = run_items(spark, [item(directory, evidence, f"{k}/{PARTS}") for k in range(1, PARTS + 1)])
    pids = [r["pid"] for r in results]
    report.check("clean: every task published", all(r["status"] == "ok" for r in results), len(results))
    report.check("clean: one independent python worker per part", len(set(pids)) == PARTS, sorted(pids))
    report.check("clean: no part generated in the driver process", os.getpid() not in pids, f"driver={os.getpid()}")
    report.check(
        "clean: tasks spread over executors",
        len({r["executor"] for r in results} - {None, "driver"}) >= 2,
        sorted({str(r["executor"]) for r in results}),
    )
    report.check(
        "clean: each task owns a distinct part",
        sorted(r["spec"] for r in results) == [f"{k}/{PARTS}" for k in range(1, PARTS + 1)],
    )
    stamps = stamps_of(directory)
    report.check(
        "clean: each stamp covers exactly its own part",
        sorted(s["selected_parts"][0] for s in stamps.values()) == list(range(1, PARTS + 1)),
    )
    report.check("clean: row ranges are contiguous and disjoint", not range_problems(stamps), range_problems(stamps))
    from benchbox.core.native_parts import require_verified_part_set, verify_part_set

    verify_part_set(directory)
    require_verified_part_set(directory)
    report.check("clean: verification published the full manifest", MANIFEST in listing(directory))
    report.evidence["clean_tasks"] = [
        {k: r[k] for k in ("spec", "pid", "ppid", "executor", "stage", "partition", "attempt", "task_attempt_id")}
        for r in results
    ]
    return directory


def duplicate_run(report: Report, spark, root: Path, clean: Path) -> None:
    directory, evidence = root / "duplicate" / BENCHMARK, root / "evidence" / "duplicate.jsonl"
    specs = ["1-2/4", "2/4", "3/4", "3/4", "4/4", "1/4"]
    results = run_items(spark, [item(directory, evidence, spec) for spec in specs])
    report.check(
        "duplicate: overlapping and repeated slices all succeed", all(r["status"] == "ok" for r in results), specs
    )
    report.check("duplicate: independent workers", len({r["pid"] for r in results}) == len(specs))
    matches_clean(report, "duplicate", clean, directory)


def missing_run(report: Report, spark, root: Path, clean: Path) -> None:
    directory, evidence = root / "missing" / BENCHMARK, root / "evidence" / "missing.jsonl"
    run_items(spark, [item(directory, evidence, f"{k}/{PARTS}") for k in (1, 2, 4)])
    rejects_verification(report, "missing: part 3 absent is refused", directory, "3")
    run_items(spark, [item(directory, evidence, f"3/{PARTS}")])
    matches_clean(report, "missing", clean, directory)


def mismatch_run(report: Report, spark, root: Path, clean: Path) -> None:
    directory, evidence = root / "mismatch" / BENCHMARK, root / "evidence" / "mismatch.jsonl"
    run_items(spark, [item(directory, evidence, f"1/{PARTS}")])
    before = (stamps_of(directory), listing(directory), file_state(directory, listing(directory)))
    wrong_parts = item(directory, evidence, "2/8")
    wrong_scale = {**item(directory, evidence, f"2/{PARTS}"), "scale": 0.02}
    results = run_items(spark, [wrong_parts, wrong_scale])
    report.check(
        "mismatch: wrong part count and wrong scale are rejected",
        all(r["status"] == "rejected" for r in results),
        [r.get("error", "")[:80] for r in results],
    )
    report.check(
        "mismatch: rejected tasks changed nothing",
        before == (stamps_of(directory), listing(directory), file_state(directory, before[1])),
    )
    run_items(spark, [item(directory, evidence, f"{k}/{PARTS}") for k in (2, 3, 4)])
    matches_clean(report, "mismatch", clean, directory)


def retry_run(report: Report, spark, root: Path, clean: Path) -> None:
    directory, evidence = root / "retry" / BENCHMARK, root / "evidence" / "retry.jsonl"
    faults = {2: {"kind": "crash", "attempts": 1}, 3: {"kind": "raise", "attempts": 1}}
    results = run_items(
        spark, [item(directory, evidence, f"{k}/{PARTS}", fault=faults.get(k)) for k in range(1, PARTS + 1)]
    )
    report.check("retry: Spark retried the failed tasks to success", all(r["status"] == "ok" for r in results))
    log = attempts(evidence)
    for part in (2, 3):
        tries = [a for a in log if a["spec"] == f"{part}/{PARTS}"]
        report.check(
            f"retry: part {part} ran twice in different python workers",
            len(tries) == 2 and len({a["pid"] for a in tries}) == 2 and sorted(a["attempt"] for a in tries) == [0, 1],
            [(a["attempt"], a["pid"]) for a in tries],
        )
    report.check(
        "retry: healthy parts ran once", all(len([a for a in log if a["spec"] == f"{p}/{PARTS}"]) == 1 for p in (1, 4))
    )
    matches_clean(report, "retry", clean, directory)


def fail_then_rerun(report: Report, spark, root: Path, clean: Path) -> None:
    directory, evidence = root / "fault" / BENCHMARK, root / "evidence" / "fault.jsonl"
    run_items(spark, [item(directory, evidence, f"{k}/{PARTS}") for k in (1, 4)])
    healthy = part_files(stamps_of(directory), {1, 4})
    before = file_state(directory, healthy)
    for part, kind in ((2, "crash"), (3, "raise")):
        try:
            run_items(spark, [item(directory, evidence, f"{part}/{PARTS}", fault={"kind": kind, "attempts": ALWAYS})])
        except Exception as exc:
            report.check(f"fault: {kind} on part {part} fails the job after bounded retries", True, type(exc).__name__)
        else:
            report.check(f"fault: {kind} on part {part} fails the job after bounded retries", False, "job succeeded")
        tries = [a for a in attempts(evidence) if a["spec"] == f"{part}/{PARTS}"]
        report.check(
            f"fault: part {part} attempted twice before the job failed",
            len(tries) == 2,
            [(a["attempt"], a["pid"]) for a in tries],
        )
    rejects_verification(report, "fault: failed parts leave an unverifiable set", directory, "failed verification")
    report.check("fault: healthy parts untouched by the failures", file_state(directory, healthy) == before)
    results = run_items(spark, [item(directory, evidence, f"{k}/{PARTS}") for k in range(1, PARTS + 1)])
    report.check("fault: rerun of all parts succeeds", all(r["status"] == "ok" for r in results))
    report.check("fault: rerun left healthy parts untouched", file_state(directory, healthy) == before)
    matches_clean(report, "fault", clean, directory)


def duckdb_type(arrow_type: Any) -> str:
    import pyarrow as pa

    if pa.types.is_integer(arrow_type):
        return "BIGINT"
    if pa.types.is_decimal(arrow_type):
        return f"DECIMAL({arrow_type.precision},{arrow_type.scale})"
    if pa.types.is_date(arrow_type):
        return "DATE"
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return "VARCHAR"
    raise SystemExit(f"Unsupported Arrow type {arrow_type}")


def table_schema(table: str):
    import benchbox_datagen
    import pyarrow as pa

    return pa.RecordBatchReader.from_stream(benchbox_datagen.generate_table(BENCHMARK, table, SCALE, 1, PARTS)).schema


def load_tbl(connection: Any, directory: Path, table: str, schema: Any) -> None:
    manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    paths = [str(directory / entry["path"]) for entry in manifest["tables"][table]["formats"]["tbl"]]
    columns = {field.name: duckdb_type(field.type) for field in schema}
    spec = "{" + ", ".join(f"'{name}': '{kind}'" for name, kind in columns.items()) + "}"
    connection.execute(
        f"CREATE TABLE {table} AS SELECT * FROM read_csv(?, delim='|', header=false, "
        f"auto_detect=false, quote='', escape='', columns={spec})",
        [paths],
    )


def arrow_parquet(report: Report, spark, root: Path, clean: Path) -> None:
    import duckdb
    from pyspark.sql.pandas.types import from_arrow_schema

    out, evidence = root / "parquet", root / "evidence" / "arrow"
    evidence.mkdir(parents=True, exist_ok=True)
    stamps = stamps_of(clean)
    connection = duckdb.connect()
    tables = sorted({entry["table"] for stamp in stamps.values() for entry in stamp["files"]})
    totals = {}
    for table in tables:
        schema = table_schema(table)
        frame = spark.range(0, PARTS, 1, PARTS).mapInArrow(
            arrow_task_factory(table, PARTS, SCALE, str(evidence)), from_arrow_schema(schema)
        )
        frame.write.mode("overwrite").parquet(str(out / table))
        records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(evidence.glob(f"{table}.*.json"))]
        report.check(
            f"arrow {table}: batches generated inside executor python workers",
            len(records) == PARTS
            and os.getpid() not in {r["pid"] for r in records}
            and len({r["pid"] for r in records}) == PARTS,
            sorted({str(r["executor"]) for r in records}),
        )
        load_tbl(connection, clean, table, schema)
        glob = str(out / table / "*.parquet")
        forward = connection.execute(
            f"SELECT count(*) FROM (SELECT * FROM {table} EXCEPT ALL SELECT * FROM read_parquet(?))", [glob]
        ).fetchone()[0]
        backward = connection.execute(
            f"SELECT count(*) FROM (SELECT * FROM read_parquet(?) EXCEPT ALL SELECT * FROM {table})", [glob]
        ).fetchone()[0]
        tbl_rows = connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        parquet_rows = connection.execute("SELECT count(*) FROM read_parquet(?)", [glob]).fetchone()[0]
        per_part = dict(
            connection.execute(
                "SELECT regexp_extract(filename, 'part-0*([0-9]+)-', 1)::INT + 1 AS part, count(*) "
                "FROM read_parquet(?, filename=true) GROUP BY 1",
                [glob],
            ).fetchall()
        )
        expected = {
            stamp["selected_parts"][0]: sum(e["rows"] for e in stamp["files"] if e["table"] == table)
            for stamp in stamps.values()
        }
        expected = {part: rows for part, rows in expected.items() if rows}
        report.check(
            f"arrow {table}: Parquet equals rust .tbl set loaded in DuckDB",
            forward == backward == 0 and tbl_rows == parquet_rows > 0,
            {"rows": parquet_rows, "only_tbl": forward, "only_parquet": backward},
        )
        report.check(f"arrow {table}: each Spark partition wrote its own part's rows", per_part == expected, per_part)
        totals[table] = parquet_rows
    report.evidence["parquet_rows"] = totals
    connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Qualify rust part sets generated by independent Spark workers")
    parser.add_argument("--java-home")
    parser.add_argument("--max-seconds", type=int, default=360)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="part-set-spark-", dir=RUNS_ROOT))

    def expire() -> None:
        print(f"FAIL: exceeded --max-seconds {args.max_seconds}", flush=True)
        shutil.rmtree(root, ignore_errors=True)
        os._exit(124)

    deadline = threading.Timer(args.max_seconds, expire)
    deadline.daemon = True
    deadline.start()
    report = Report()
    started = mono_time()
    spark = None
    try:
        java_home = resolve_java_home(args.java_home)
        spark = start_spark(DEFAULT_MASTER, root, java_home)
        report.evidence |= {
            "master": spark.sparkContext.master,
            "spark": spark.version,
            "driver_pid": os.getpid(),
            "driver_executor_id": spark.sparkContext._jvm.org.apache.spark.SparkEnv.get().executorId(),
            "java_home": java_home,
            "scratch": str(root),
        }
        clean = clean_run(report, spark, root)
        duplicate_run(report, spark, root, clean)
        missing_run(report, spark, root, clean)
        mismatch_run(report, spark, root, clean)
        retry_run(report, spark, root, clean)
        fail_then_rerun(report, spark, root, clean)
        arrow_parquet(report, spark, root, clean)
    finally:
        if spark is not None:
            gateway = spark.sparkContext._gateway
            spark.stop()
            if gateway.proc is not None:
                gateway.proc.stdin.close()
                gateway.proc.wait(timeout=30)
        deadline.cancel()
        report.evidence["seconds"] = round(elapsed_seconds(started), 1)
        if args.keep:
            print(f"kept scratch directory {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
    summary = {"passed": report.passed, "evidence": report.evidence, "checks": report.checks}
    if args.evidence:
        args.evidence.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(
        f"{'QUALIFIED' if report.passed else 'FAILED'}: {sum(c['ok'] for c in report.checks)}/{len(report.checks)} checks in {report.evidence['seconds']}s"
    )
    print(json.dumps(report.evidence, default=str))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
