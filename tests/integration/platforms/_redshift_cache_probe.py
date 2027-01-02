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
    statements = [(setting, sql) for setting in CACHE_STEPS]
    statements.append(("off", f"SELECT SUM({column}) AS {marker}_filtered FROM {table} WHERE {column} > 0"))
    second_source = adapter.deployment_type != "serverless"
    if not second_source:
        print(
            "SVL_S3QUERY_SUMMARY is not available on Redshift Serverless: scan bytes and rows have NO second source "
            "and were not cross-checked"
        )
    _send(connection, f"SET statement_timeout TO {STATEMENT_TIMEOUT_MS}")
    session_id = int(_fetch(connection, "SELECT pg_backend_pid()")[0][0])
    results = [
        _run_step(adapter, connection, statement, number, setting)
        for number, (setting, statement) in enumerate(statements, start=1)
    ]
    runs = _session_runs(connection, session_id, marker, len(statements))
    steps = [
        _reconcile(connection, number, setting, result, run)
        for number, ((setting, _), result, run) in enumerate(zip(statements, results, runs, strict=True), start=1)
    ]
    if second_source:
        for number, step in enumerate(steps, start=1):
            if not step["cache_hit"]:
                _reconcile_with_summary(connection, number, step, rows_must_match=number <= len(CACHE_STEPS))
    repeated = steps[: len(CACHE_STEPS)]
    totals = [step["scanned_bytes"] for step in repeated if not step["cache_hit"]]
    if len(set(totals)) > 1:
        raise ProbeError(f"the uncached runs of the same query scanned different byte totals: {totals}")
    if len({step["answer"] for step in repeated}) != 1:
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


def _session_runs(connection: Any, session_id: int, marker: str, expected: int) -> list[tuple]:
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
        if len(runs) >= expected:
            break
    if len(runs) != expected:
        error = MissingEvidence if len(runs) < expected else ProbeError
        raise error(f"the session history holds {len(runs)} of the {expected} probe statements")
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
    scanned_rows = request["fields"].get("external_scan_rows")
    detail, detail_rows = _fetch(
        connection,
        "SELECT SUM(returned_bytes), SUM(returned_rows) FROM sys_external_query_detail "
        f"WHERE query_id = {query_id} AND source_type = 'S3'",
    )[0]
    if hit and (scanned or detail):
        raise ProbeError(f"step {number}: a cache hit scanned {scanned or detail} bytes")
    if not hit and not (scanned and detail):
        raise MissingEvidence(f"step {number}: no scanned bytes were recorded for a cache miss")
    if not hit and scanned != detail:
        raise ProbeError(f"step {number}: BenchBox reported {scanned} scanned bytes but the scan detail says {detail}")
    if not hit and scanned_rows != detail_rows:
        raise ProbeError(
            f"step {number}: BenchBox reported {scanned_rows} scanned rows but the scan detail says {detail_rows}"
        )
    return {
        "setting": setting,
        "query_id": query_id,
        "cache_hit": hit,
        "planning_us": planning,
        "scanned_bytes": scanned,
        "scanned_rows": scanned_rows,
        "answer": result["first_row"],
    }


def _reconcile_with_summary(connection: Any, number: int, step: dict[str, Any], *, rows_must_match: bool) -> None:
    sql = (
        "SELECT SUM(s.s3_scanned_bytes), SUM(s.s3_scanned_rows) FROM sys_query_history AS h "
        "JOIN svl_s3query_summary AS s ON s.xid = h.transaction_id AND s.pid = h.session_id "
        "AND s.starttime >= h.start_time AND s.endtime <= h.end_time "
        f"WHERE h.query_id = {step['query_id']}"
    )
    expected = (step["scanned_bytes"], step["scanned_rows"])
    for attempt in range(HISTORY_ATTEMPTS):
        if attempt:
            time.sleep(HISTORY_WAIT_SECONDS)
        try:
            summary = tuple(_fetch(connection, sql)[0])
        except Exception as error:
            raise MissingEvidence(
                f"step {number}: SVL_S3QUERY_SUMMARY could not be read ({type(error).__name__}), so the scan figures "
                "were not cross-checked"
            ) from error
        if summary == expected or (not rows_must_match and summary[0] == expected[0]):
            break
    else:
        if summary[0] is None:
            raise MissingEvidence(f"step {number}: SVL_S3QUERY_SUMMARY holds no scan of this query")
        raise ProbeError(
            f"step {number}: BenchBox reported {expected[0]} scanned bytes and {expected[1]} rows but "
            f"SVL_S3QUERY_SUMMARY says {summary[0]} bytes and {summary[1]} rows"
        )
    if summary[1] != expected[1]:
        print(
            f"step {number}: the filtered query's row counts differ, which filter pushdown can explain: BenchBox "
            f"reported {expected[1]} scanned rows and SVL_S3QUERY_SUMMARY says {summary[1]}"
        )
