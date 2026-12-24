from __future__ import annotations

from typing import Any

from benchbox.platforms.base.data_loading import validate_sql_identifier

CACHE_STEPS = ("off", "off", "on", "on", "on", "off")
STATEMENT_TIMEOUT_MS = 60_000


class ProbeError(AssertionError):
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
    sql = f"SELECT SUM({column}) FROM {table}"
    _send(connection, f"SET statement_timeout TO {STATEMENT_TIMEOUT_MS}")
    steps: list[dict[str, Any]] = []
    for number, setting in enumerate(CACHE_STEPS, start=1):
        steps.append(_run_step(adapter, connection, sql, number, setting))
        if steps[-1]["answer"] != steps[0]["answer"]:
            raise ProbeError(f"step {number}: the answer changed during the probe")
        if len({step["query_id"] for step in steps}) != number:
            raise ProbeError(f"step {number}: query ID {steps[-1]['query_id']} was already used")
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
    timing = result.get("platform_timing") or {}
    request = (timing.get("requests") or [{}])[0]
    if not str(request.get("id") or "").isdigit():
        raise ProbeError(f"step {number}: no query history was matched: {timing.get('reason')}")

    query_id, hit = int(request["id"]), timing["cache_hit"]
    history = _fetch(
        connection, f"SELECT result_cache_hit, status, planning_time FROM sys_query_history WHERE query_id = {query_id}"
    )
    if len(history) != 1 or bool(history[0][0]) is not hit or history[0][1].strip() != "success":
        raise ProbeError(f"step {number}: BenchBox reported cache_hit={hit} but the history says {history}")
    if hit and setting == "off":
        raise ProbeError(f"step {number}: the cache was used while it was off")
    planning = request["fields"].get("planning_time")
    if planning != history[0][2]:
        raise ProbeError(
            f"step {number}: BenchBox reported {planning} microseconds of planning but the history says {history[0][2]}"
        )

    scanned = request["fields"].get("external_scan_bytes")
    detail = _fetch(
        connection,
        f"SELECT SUM(returned_bytes) FROM sys_external_query_detail WHERE query_id = {query_id} AND source_type = 'S3'",
    )[0][0]
    if not hit and (not scanned or scanned != detail):
        raise ProbeError(f"step {number}: BenchBox reported {scanned} scanned bytes but the scan detail says {detail}")
    return {
        "setting": setting,
        "query_id": query_id,
        "cache_hit": hit,
        "planning_us": planning,
        "scanned_bytes": scanned,
        "answer": result["first_row"],
    }
