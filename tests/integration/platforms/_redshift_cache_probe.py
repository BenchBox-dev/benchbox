from __future__ import annotations

import time
from typing import Any
from uuid import uuid4

from benchbox.platforms.base.data_loading import validate_sql_identifier

CACHE_STEPS = ("off", "off", "on", "on", "on", "off")
STATEMENT_TIMEOUT_MS = 60_000
HISTORY_ATTEMPTS = 5
HISTORY_WAIT_SECONDS = 1.0


class ProbeError(AssertionError):
    pass


class MissingEvidence(ProbeError):
    pass


def _fetch(connection: Any, sql: str) -> list[tuple]:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return list(cursor.fetchall())
    finally:
        cursor.close()


def _send(connection: Any, sql: str) -> None:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
    finally:
        cursor.close()


def run_cache_probe(adapter: Any, connection: Any, table: str, column: str) -> list[dict[str, Any]]:
    table, column = (validate_sql_identifier(name, "probe name") for name in (table, column))
    marker = f"benchbox_probe_{uuid4().hex}"
    sql = f"SELECT SUM({column}) AS {marker} FROM {table}"
    _send(connection, f"SET statement_timeout TO {STATEMENT_TIMEOUT_MS}")
    session_id = int(_fetch(connection, "SELECT pg_backend_pid()")[0][0])
    results = [
        _run_step(adapter, connection, sql, number, setting) for number, setting in enumerate(CACHE_STEPS, start=1)
    ]
    runs = _session_runs(connection, session_id, marker)
    steps = [
        _reconcile(connection, number, setting, result, run)
        for number, (setting, result, run) in enumerate(zip(CACHE_STEPS, results, runs, strict=True), start=1)
    ]
    if len({step["answer"] for step in steps}) != 1:
        raise ProbeError("the answer changed during the probe")
    if not any(step["cache_hit"] for step in steps):
        raise ProbeError(
            "no step with the cache on was served from it. Redshift caches external results only for Iceberg tables, "
            "from patch 208"
        )
    if not any(step["planning_us"] for step in steps if not step["cache_hit"]):
        raise ProbeError("Redshift reported no planning time for any step that scanned the table")
    return steps


def _run_step(adapter: Any, connection: Any, sql: str, number: int, setting: str) -> dict[str, Any]:
    _send(connection, f"SET enable_result_cache_for_session TO {setting}")
    observed = _fetch(connection, "SELECT current_setting('enable_result_cache_for_session')")[0][0]
    if observed != setting:
        raise ProbeError(f"step {number}: the session cache is {observed}, not {setting}")
    result = adapter.execute_query(connection, sql, f"cache-probe-{number}")
    if result["status"] != "SUCCESS":
        raise ProbeError(f"step {number}: the query failed: {result.get('error')}")
    return result


def _session_runs(connection: Any, session_id: int, marker: str) -> list[tuple]:
    runs: list[tuple] = []
    for attempt in range(HISTORY_ATTEMPTS):
        if attempt:
            time.sleep(HISTORY_WAIT_SECONDS)
        rows = _fetch(
            connection,
            "SELECT query_id, result_cache_hit, status, planning_time, query_text FROM sys_query_history "
            f"WHERE session_id = {session_id} ORDER BY start_time, query_id",
        )
        runs = [row for row in rows if marker in row[4]]
        if len(runs) >= len(CACHE_STEPS):
            break
    if len(runs) != len(CACHE_STEPS):
        error = MissingEvidence if len(runs) < len(CACHE_STEPS) else ProbeError
        raise error(f"the session history holds {len(runs)} of the {len(CACHE_STEPS)} probe statements")
    if len({run[0] for run in runs}) != len(runs):
        raise ProbeError("the session history gives two probe statements the same query ID")
    return runs


def _reconcile(connection: Any, number: int, setting: str, result: dict[str, Any], run: tuple) -> dict[str, Any]:
    query_id, hit, status, planning = run[:4]
    if status.strip() != "success":
        raise ProbeError(f"step {number}: the session history reports status {status.strip()}")
    if hit is None:
        raise MissingEvidence(f"step {number}: the session history does not say whether the cache was used")

    timing = result.get("platform_timing") or {}
    request = (timing.get("requests") or [{}])[0]
    if not request.get("id"):
        raise MissingEvidence(f"step {number}: BenchBox matched no query history: {timing.get('reason')}")
    if request["id"] != str(query_id):
        raise ProbeError(
            f"step {number}: BenchBox reported query {request['id']} but the session history says {query_id}"
        )
    if timing.get("cache_hit") is None:
        raise MissingEvidence(f"step {number}: BenchBox does not say whether the cache was used")
    if timing["cache_hit"] is not bool(hit):
        raise ProbeError(
            f"step {number}: BenchBox reported cache_hit={timing['cache_hit']} but the session history says {hit}"
        )
    if hit and setting == "off":
        raise ProbeError(f"step {number}: the cache was used while it was off")
    reported_planning = request["fields"].get("planning_time")
    if reported_planning != planning:
        raise ProbeError(
            f"step {number}: BenchBox reported {reported_planning} microseconds of planning but the history says "
            f"{planning}"
        )

    scanned = request["fields"].get("external_scan_bytes")
    detail = _fetch(
        connection,
        f"SELECT SUM(returned_bytes) FROM sys_external_query_detail WHERE query_id = {query_id} AND source_type = 'S3'",
    )[0][0]
    if hit and (scanned or detail):
        raise ProbeError(f"step {number}: a cache hit scanned {scanned or detail} bytes")
    if not hit and not (scanned and detail):
        raise MissingEvidence(f"step {number}: no scanned bytes were recorded for a cache miss")
    if not hit and scanned != detail:
        raise ProbeError(f"step {number}: BenchBox reported {scanned} scanned bytes but the scan detail says {detail}")
    return {
        "setting": setting,
        "query_id": query_id,
        "cache_hit": hit,
        "planning_us": planning,
        "scanned_bytes": scanned,
        "answer": result["first_row"],
    }
