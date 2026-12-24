from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.request
from typing import Any

import trino
from probe_trino_window_offset import OUT, STAGING, MemorySampler, connect, container, native_statement, server_evidence

from benchbox.utils.clock import mono_time, utc_now

SERVER = "http://localhost:18080"
QUERIES = OUT / "queries.json"
FINISHED = ("FINISHED", "FAILED")


def rest(path: str, method: str = "GET") -> Any:
    request = urllib.request.Request(f"{SERVER}{path}", headers={"X-Trino-User": "benchbox"}, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
    return json.loads(body) if body else None


def load_records() -> dict[str, dict[str, Any]]:
    return json.loads(QUERIES.read_text(encoding="utf-8")) if QUERIES.is_file() else {}


def summary(info: dict[str, Any]) -> dict[str, Any]:
    stats = info.get("queryStats", {})
    kept = (
        "elapsedTime",
        "executionTime",
        "rawInputPositions",
        "processedInputPositions",
        "outputPositions",
        "peakUserMemoryReservation",
        "peakTotalMemoryReservation",
    )
    return {"state": info.get("state"), "text": " ".join(info.get("query", "").split())[:400]} | {
        key: stats[key] for key in kept if key in stats
    }


def snapshot(records: dict[str, dict[str, Any]]) -> None:
    for basic in rest("/v1/query"):
        identifier = basic["queryId"]
        if basic.get("query", "").strip() == "SELECT 1" or records.get(identifier, {}).get("state") in FINISHED:
            continue
        try:
            records[identifier] = summary(rest(f"/v1/query/{identifier}"))
        except OSError:
            records[identifier] = summary(basic)
    QUERIES.write_text(json.dumps(records, indent=1), encoding="utf-8")


def poll(stopped: threading.Event) -> None:
    records = load_records()
    while not stopped.wait(20):
        try:
            snapshot(records)
        except OSError as error:
            print(f"POLL failed: {error}", flush=True)


def trace_statements() -> None:
    original = trino.dbapi.Cursor.execute

    def execute(cursor: Any, operation: str, params: Any = None) -> Any:
        head = operation.lstrip()
        if head.upper().startswith("CREATE") and STAGING.upper() in head.upper().split(" AS", 1)[0] and "__w0" in head:
            (OUT / "selfjoin.sql").write_text(operation, encoding="utf-8")
            session = cursor._request._client_session
            (OUT / "session.json").write_text(json.dumps([session.catalog, session.schema]), encoding="utf-8")
            operation = native_statement(operation)
            head = operation.lstrip()
        label = " ".join(head[:200].split())
        began = mono_time()
        print(f"SQL start {utc_now():%H:%M:%S} {label}", flush=True)
        outcome = "ok"
        try:
            return original(cursor, operation, params)
        except BaseException as error:
            outcome = type(error).__name__
            raise
        finally:
            print(f"SQL end {mono_time() - began:.1f}s {outcome}", flush=True)

    trino.dbapi.Cursor.execute = execute


def load() -> None:
    from benchbox.cli.app import main as cli
    from benchbox.core.tpcdi import platform_power

    trace_statements()
    original = platform_power.run_historical_load
    started = utc_now().timestamp()
    sampler = MemorySampler(container())
    stopped = threading.Event()
    poller = threading.Thread(target=poll, args=(stopped,), daemon=True)

    def timed(*args: Any, **kwargs: Any) -> Any:
        began = mono_time()
        outcome = "ok"
        try:
            with sampler:
                original(*args, **kwargs)
        except BaseException as error:
            outcome = f"ERROR {type(error).__name__}: {str(error)[:600]}"
        print(f"LOAD historical: {outcome} seconds={mono_time() - began:.1f} peak_bytes={sampler.peak}")
        stopped.set()
        poller.join()
        server_evidence("load", started)
        sys.stdout.flush()
        os._exit(0 if outcome == "ok" else 1)

    platform_power.run_historical_load = timed
    poller.start()
    sys.argv = [
        "benchbox",
        "run",
        "--platform",
        "trino",
        "--benchmark",
        "tpcdi",
        "--scale",
        "3",
        "--phases",
        "generate,load,power",
        "--platform-option",
        "port=18080",
        "--platform-option",
        "catalog=iceberg",
        "--platform-option",
        "source_catalog=hive",
        "--non-interactive",
        "--timeout",
        "7200",
    ]
    cli()
    raise SystemExit("the run ended without reaching the historical load")


def seconds(value: str) -> float:
    number, unit = re.fullmatch(r"([0-9.]+)([a-z]+)", value).groups()
    return float(number) * {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def report() -> None:
    records = load_records()
    snapshot(records)
    running = [key for key, record in records.items() if record.get("state") not in FINISHED]
    ranked = sorted(records, key=lambda key: seconds(records[key].get("elapsedTime", "0s")), reverse=True)
    for identifier in ranked[:8]:
        print(f"TOP {identifier} {json.dumps(records[identifier])}")
    longest = rest(f"/v1/query/{ranked[0]}")
    for identifier in running:
        rest(f"/v1/query/{identifier}", "DELETE")
    session = longest["session"]
    connection = connect(session["catalog"], session["schema"])

    def run(sql: str) -> list[list[Any]]:
        cursor = connection.cursor()
        cursor.execute(sql)
        return cursor.fetchall()

    columns = 'query_id, state, query, created, started, "end", queued_time_ms, planning_time_ms'
    history = [[str(value)[:400] for value in row] for row in run(f"SELECT {columns} FROM system.runtime.queries")]
    (OUT / "runtime_queries.json").write_text(json.dumps(history, indent=1), encoding="utf-8")
    text = longest["query"]
    (OUT / "longest.sql").write_text(text, encoding="utf-8")
    body = re.sub(r"^\s*CREATE\s+(OR\s+REPLACE\s+)?TABLE\s+\S+\s+(WITH\s*\([^)]*\)\s*)?AS\s+", "", text, flags=re.I)
    try:
        plan = "\n".join(row[0] for row in run(f"EXPLAIN {body}"))
        (OUT / "explain.log").write_text(plan, encoding="utf-8")
        for line in plan.splitlines()[:120]:
            print(f"PLAN {line[:240]}")
    except Exception as error:
        print(f"EXPLAIN failed: {str(error)[:400]}")
    for name in sorted({found.lower() for found in re.findall(r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w.]*)", text)}):
        try:
            print(f"INPUT {name}: {run(f'SELECT count(*) FROM {name}')[0][0]} rows")
        except Exception:
            continue


def selfjoin() -> None:
    source = OUT / "selfjoin.sql"
    if not source.is_file():
        print("SELFJOIN skipped: the load never reached market history")
        return
    catalog, schema = json.loads((OUT / "session.json").read_text(encoding="utf-8"))
    statement = re.sub(
        rf"\b{STAGING}\b", f"{STAGING}_selfjoin", source.read_text(encoding="utf-8"), count=1, flags=re.I
    )
    connection = trino.dbapi.connect(
        host="localhost",
        port=18080,
        user="benchbox",
        catalog=catalog,
        schema=schema,
        session_properties={"query_max_run_time": "20m"},
    )
    stopped = threading.Event()
    poller = threading.Thread(target=poll, args=(stopped,), daemon=True)
    poller.start()
    began = mono_time()
    outcome = "ok"
    with MemorySampler(container()) as sampler:
        try:
            cursor = connection.cursor()
            cursor.execute(statement)
            cursor.fetchall()
        except Exception as error:
            outcome = f"ERROR {str(error)[:400]}"
    stopped.set()
    poller.join()
    print(f"SELFJOIN {outcome} seconds={mono_time() - began:.1f} peak_bytes={sampler.peak}")
    server_evidence("selfjoin", utc_now().timestamp() - 1500)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    {"load": load, "report": report, "selfjoin": selfjoin}[sys.argv[1]]()
