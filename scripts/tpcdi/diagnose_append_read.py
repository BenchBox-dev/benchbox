from __future__ import annotations

import argparse
import collections
import json
import multiprocessing
import sys
from collections.abc import Sequence
from typing import Any

from benchbox.utils.clock import elapsed_seconds, mono_time

SEED_ROWS = 8784
APPENDED_ROWS = 12
BUCKETS = 8
VERSIONS_PER_ROUND = 100
DEADLINE_SECONDS = 1200
TARGET_OVERLAPPING_READS = 80_000
TARGETED_QUERIES = ("A", "C")
READERS = ("A", "A", "C", "C", "F")
SAMPLES_PER_VERDICT = 10
ERRORS_BEFORE_A_READER_STOPS = 20
QUERIES = {
    "A": "SELECT count(*), max(batchid) FROM {table}",
    "C": "SELECT count(*), max(batchid), sum(batchid) FROM {table}",
    "F": "SELECT id, batchid FROM {table}",
}
PORT = 19030
DATABASE = "append_read_diagnostic"


def rows_at(version: int) -> int:
    return SEED_ROWS + APPENDED_ROWS * (version - 1)


def sum_at(version: int) -> int:
    return SEED_ROWS + APPENDED_ROWS * (version * (version + 1) // 2 - 1)


def version_of_count(count: int) -> int | None:
    appended = count - SEED_ROWS
    if appended < 0 or appended % APPENDED_ROWS:
        return None
    return 1 + appended // APPENDED_ROWS


def batch_of(identifier: int) -> int:
    return 1 if identifier < SEED_ROWS else 2 + (identifier - SEED_ROWS) // APPENDED_ROWS


def classify_aggregate(row: Sequence[Any], low: int, high: int) -> tuple[str, dict[str, Any]]:
    count, maximum = int(row[0]), int(row[1])
    version = version_of_count(count)
    detail: dict[str, Any] = {"count": count, "max": maximum, "version_of_count": version}
    if len(row) > 2:
        total = int(row[2])
        detail["sum"] = total
        detail["sum_expected_for_count"] = None if version is None else sum_at(version)
        detail["sum_expected_for_max"] = sum_at(maximum)
    if version is None:
        return "partial_version", detail
    if maximum != version:
        return "count_max_mismatch", detail
    if len(row) > 2 and detail["sum"] != sum_at(version):
        return "sum_mismatch", detail
    if not low <= version <= high:
        return "outside_window", detail
    return "clean", detail


def classify_rows(rows: Sequence[Sequence[Any]], low: int, high: int) -> tuple[str, dict[str, Any]]:
    found = sorted((int(identifier), int(batch)) for identifier, batch in rows)
    version = version_of_count(len(found))
    detail: dict[str, Any] = {
        "count": len(found),
        "version_of_count": version,
        "rows_per_batch": dict(sorted(collections.Counter(batch for _, batch in found).items())[-4:]),
    }
    wrong = [pair for position, pair in enumerate(found) if pair != (position, batch_of(position))]
    if wrong:
        detail["first_wrong_rows"] = wrong[:5]
        return "wrong_rows", detail
    if version is None:
        return "partial_version", detail
    if not low <= version <= high:
        return "outside_window", detail
    return "clean", detail


def classify(query: str, rows: Sequence[Sequence[Any]], low: int, high: int) -> tuple[str, dict[str, Any]]:
    if query == "F":
        return classify_rows(rows, low, high)
    (row,) = rows
    return classify_aggregate(row, low, high)


def connect() -> Any:
    import pymysql

    return pymysql.connect(
        host="127.0.0.1",
        port=PORT,
        user="root",
        password="",
        database=DATABASE,
        autocommit=True,
        connect_timeout=10,
        read_timeout=60,
        write_timeout=60,
    )


def create_database() -> None:
    import pymysql

    connection = pymysql.connect(host="127.0.0.1", port=PORT, user="root", password="", autocommit=True)
    try:
        fetch(connection, f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
    finally:
        connection.close()


def fetch(connection: Any, sql: str) -> Sequence[Sequence[Any]]:
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall()


def create_sql(table: str) -> str:
    return (
        f"CREATE TABLE {table} (id BIGINT NOT NULL, batchid INT NOT NULL) DUPLICATE KEY(id) "
        f'DISTRIBUTED BY HASH(id) BUCKETS {BUCKETS} PROPERTIES("replication_num" = "1")'
    )


def insert_sql(table: str, first: int, last: int, version: int) -> str:
    return f"INSERT INTO {table} SELECT generate_series, {version} FROM TABLE(generate_series({first}, {last}))"


def plan_kind(connection: Any, sql: str) -> tuple[str, str]:
    plan = "\n".join(str(row[0]) for row in fetch(connection, f"EXPLAIN {sql}"))
    upper = plan.upper()
    if "METASCAN" in upper.replace(" ", "").replace("_", ""):
        return "meta_scan", plan
    if "OLAPSCANNODE" in upper:
        return "row_scan", plan
    return "unknown", plan


def read(
    query: str,
    table: str,
    round_number: int,
    open_connection: Any,
    started: Any,
    committed: Any,
    ready: Any,
    stop: Any,
    results: Any,
) -> None:
    counts: collections.Counter[str] = collections.Counter()
    samples: list[dict[str, Any]] = []
    try:
        connection = open_connection()
    except Exception as error:
        results.put((query, {"error": 1}, [{"query": query, "verdict": "error", "error": repr(error)}]))
        ready.release()
        return
    ready.release()
    sql = QUERIES[query].format(table=table)
    while not stop.is_set() and counts["error"] < ERRORS_BEFORE_A_READER_STOPS:
        low = committed.value
        try:
            rows = fetch(connection, sql)
        except Exception as error:
            high = started.value
            verdict, detail = "error", {"error": repr(error)}
        else:
            high = started.value
            verdict, detail = classify(query, rows, low, high)
        counts[verdict] += 1
        counts["reads"] += 1
        if high > low:
            counts["overlapping"] += 1
            if verdict != "clean":
                counts["overlapping_anomalies"] += 1
        if verdict != "clean" and sum(sample["verdict"] == verdict for sample in samples) < SAMPLES_PER_VERDICT:
            samples.append(
                {
                    "query": query,
                    "verdict": verdict,
                    "round": round_number,
                    "committed_before_read": low,
                    "started_by_end_of_read": high,
                    **detail,
                }
            )
    connection.close()
    results.put((query, dict(counts), samples))


def run_round(
    round_number: int, writer: Any, open_connection: Any, begun: float, deadline_seconds: float
) -> dict[str, Any]:
    context = multiprocessing.get_context("fork")
    table = f"append_read_{round_number}"
    fetch(writer, f"DROP TABLE IF EXISTS {table}")
    fetch(writer, create_sql(table))
    fetch(writer, insert_sql(table, 0, SEED_ROWS - 1, 1))
    plans = {query: plan_kind(writer, QUERIES[query].format(table=table)) for query in QUERIES}
    started, committed = context.Value("i", 1), context.Value("i", 1)
    ready, stop, results = context.Semaphore(0), context.Event(), context.Queue()
    readers = [
        context.Process(
            target=read,
            args=(query, table, round_number, open_connection, started, committed, ready, stop, results),
        )
        for query in READERS
    ]
    for reader in readers:
        reader.start()
    writer_errors: list[str] = []
    collected: list[tuple[str, dict[str, int], list[dict[str, Any]]]] = []
    try:
        for _ in readers:
            if not ready.acquire(timeout=60):
                raise RuntimeError("a reader did not connect within 60 seconds")
        for version in range(2, VERSIONS_PER_ROUND + 2):
            if elapsed_seconds(begun) >= deadline_seconds:
                break
            started.value = version
            try:
                fetch(writer, insert_sql(table, rows_at(version - 1), rows_at(version) - 1, version))
            except Exception as error:
                writer_errors.append(f"round {round_number} version {version}: {error!r}")
                break
            committed.value = version
    finally:
        stop.set()
        for _ in readers:
            try:
                collected.append(results.get(timeout=90))
            except Exception as error:
                writer_errors.append(f"round {round_number}: a reader returned nothing: {error!r}")
                break
        for reader in readers:
            reader.join(timeout=10)
            if reader.is_alive():
                reader.kill()
                writer_errors.append(f"round {round_number}: a reader had to be killed")
    final: dict[str, Any] = {}
    if not writer_errors:
        verdict, detail = classify_rows(
            fetch(writer, f"SELECT id, batchid FROM {table}"), committed.value, committed.value
        )
        final = {"verdict": verdict, "version": committed.value, **detail}
        for query in QUERIES:
            plans[f"{query}_after"] = plan_kind(writer, QUERIES[query].format(table=table))
        fetch(writer, f"DROP TABLE {table}")
    return {
        "round": round_number,
        "appends": committed.value - 1,
        "readers": collected,
        "writer_errors": writer_errors,
        "plans": plans,
        "final": final,
    }


def expected_plan(name: str) -> str:
    return "meta_scan" if name.startswith("A") else "row_scan"


def plan_problems(plans: dict[str, tuple[str, str]]) -> list[str]:
    return [
        f"{name} planned as {kind}, expected {expected_plan(name)}"
        for name, (kind, _) in plans.items()
        if kind != expected_plan(name)
    ]


def diagnose(open_connection: Any, deadline_seconds: float, target: int) -> dict[str, Any]:
    begun = mono_time()
    writer = open_connection()
    totals: dict[str, collections.Counter[str]] = {query: collections.Counter() for query in QUERIES}
    samples: list[dict[str, Any]] = []
    writer_errors: list[str] = []
    problems: list[str] = []
    finals: list[dict[str, Any]] = []
    plans: list[dict[str, Any]] = []
    rounds = appends = 0
    while elapsed_seconds(begun) < deadline_seconds and any(
        totals[query]["overlapping"] < target for query in TARGETED_QUERIES
    ):
        rounds += 1
        outcome = run_round(rounds, writer, open_connection, begun, deadline_seconds)
        appends += outcome["appends"]
        for query, counts, found in outcome["readers"]:
            totals[query].update(counts)
            for sample in found:
                if sum((s["query"], s["verdict"]) == (query, sample["verdict"]) for s in samples) < SAMPLES_PER_VERDICT:
                    samples.append(sample)
        plans.extend(
            {"round": rounds, "query": name, "kind": kind, "plan": text}
            for name, (kind, text) in outcome["plans"].items()
        )
        problems.extend(f"round {rounds}: {problem}" for problem in plan_problems(outcome["plans"]))
        if outcome["final"] and outcome["final"]["verdict"] != "clean":
            finals.append(outcome["final"])
        writer_errors.extend(outcome["writer_errors"])
        if writer_errors or problems:
            break
        print(
            f"round {rounds}: appends={appends} "
            + " ".join(f"{q}={totals[q]['overlapping']}/{totals[q]['reads']}" for q in QUERIES),
            flush=True,
        )
    writer.close()
    return {
        "seconds": round(elapsed_seconds(begun)),
        "rounds": rounds,
        "appends": appends,
        "target_overlapping_reads": target,
        "totals": {query: dict(counts) for query, counts in totals.items()},
        "samples": samples,
        "writer_errors": writer_errors,
        "plan_problems": problems,
        "bad_final_tables": finals,
        "plans": plans,
    }


def exit_status(report: dict[str, Any]) -> tuple[int, str]:
    if report["plan_problems"]:
        return 2, "INVALID: a query did not take the plan the comparison needs"
    anomalies = sum(counts.get("reads", 0) - counts.get("clean", 0) for counts in report["totals"].values())
    if anomalies or report["writer_errors"] or report["bad_final_tables"]:
        return 1, "ANOMALY: at least one read, write or final table was not old-or-new"
    short = [
        query
        for query in TARGETED_QUERIES
        if report["totals"][query].get("overlapping", 0) < report["target_overlapping_reads"]
    ]
    if short:
        return 3, f"INCONCLUSIVE: no anomaly, but {short} stayed below the overlapping-read target"
    return 0, "CLEAN: no anomaly at the overlapping-read target"


def self_test() -> None:
    assert rows_at(1) == 8784 and rows_at(2) == 8796 and sum_at(2) == 8784 + 24
    assert classify_aggregate((8784, 1), 1, 2)[0] == "clean"
    assert classify_aggregate((8796, 2), 1, 2)[0] == "clean"
    assert classify_aggregate((8796, 2, sum_at(2)), 1, 2)[0] == "clean"
    assert classify_aggregate((8796, 1), 1, 2)[0] == "count_max_mismatch"
    assert classify_aggregate((8784, 2), 1, 2)[0] == "count_max_mismatch"
    assert classify_aggregate((8790, 2), 1, 2)[0] == "partial_version"
    assert classify_aggregate((8796, 2, sum_at(2) - 1), 1, 2)[0] == "sum_mismatch"
    assert classify_aggregate((8784, 1), 2, 3)[0] == "outside_window"
    assert classify_aggregate((8808, 3), 1, 2)[0] == "outside_window"
    good = [(identifier, batch_of(identifier)) for identifier in range(rows_at(3))]
    assert classify_rows(good, 3, 3)[0] == "clean"
    assert classify_rows(good[:-1], 2, 3)[0] == "partial_version"
    assert classify_rows(good[:-13] + good[-12:], 2, 3)[0] == "wrong_rows"
    assert classify_rows([*good, good[-1]], 2, 4)[0] == "wrong_rows"
    assert classify_rows([*good[:-1], (good[-1][0], 1)], 2, 3)[0] == "wrong_rows"
    assert classify_rows(good, 4, 4)[0] == "outside_window"
    clean = {"reads": 5, "clean": 5, "overlapping": 5}
    report = {
        "plan_problems": [],
        "writer_errors": [],
        "bad_final_tables": [],
        "target_overlapping_reads": 5,
        "totals": {"A": clean, "C": clean, "F": clean},
    }
    assert exit_status(report)[0] == 0
    assert exit_status({**report, "target_overlapping_reads": 6})[0] == 3
    assert exit_status({**report, "totals": {**report["totals"], "A": {**clean, "clean": 4}}})[0] == 1
    assert exit_status({**report, "writer_errors": ["x"]})[0] == 1
    assert exit_status({**report, "plan_problems": ["x"]})[0] == 2
    print("self-test passed")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--report", default="append-read-report.json")
    arguments = parser.parse_args(argv)
    if arguments.self_test:
        self_test()
        return 0
    create_database()
    writer = connect()
    version = fetch(writer, "SELECT current_version()")[0][0]
    writer.close()
    report = diagnose(connect, DEADLINE_SECONDS, TARGET_OVERLAPPING_READS)
    status, verdict = exit_status(report)
    report.update(server_version=version, verdict=verdict)
    with open(arguments.report, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=1)
    for entry in report["plans"]:
        if entry["round"] == 1 or entry["kind"] != expected_plan(entry["query"]):
            print(f"PLAN round={entry['round']} {entry['query']} {entry['kind']}\n{entry['plan']}")
    for sample in report["samples"]:
        print("SAMPLE", json.dumps(sample))
    print("TOTALS", json.dumps(report["totals"]))
    print(
        f"RESULT server={version} rounds={report['rounds']} appends={report['appends']} "
        f"seconds={report['seconds']} writer_errors={len(report['writer_errors'])} "
        f"plan_problems={len(report['plan_problems'])} bad_final_tables={len(report['bad_final_tables'])}"
    )
    for line in [*report["writer_errors"], *report["plan_problems"]]:
        print(line)
    print(verdict)
    return status


if __name__ == "__main__":
    sys.exit(main())
