from __future__ import annotations

import argparse
import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from benchbox.core.results.result_digest import compute_result_digest
from benchbox.platforms.clickhouse.delta_lake import quote_identifier
from benchbox.platforms.clickhouse.query_rewrites import SESSION_SETTINGS, rewrite_query_for_clickhouse

TRAILING_SETTINGS = re.compile(r"\s+SETTINGS\s+[^;]*;?\s*$", re.IGNORECASE)
ALGORITHM_LINE = re.compile(r"Algorithm:\s*(\w+)")
SECRET_SETTING = re.compile(r"password|passwd|secret|token|credential|api_?key|access_?key|private_?key|ssh_key", re.I)
JOIN_ORDER_SETTING = "query_plan_optimize_join_order_limit"
PREDICATE_SETTING = "enable_optimize_predicate_expression"
TRACKED_SETTINGS = (JOIN_ORDER_SETTING, "join_algorithm", "max_threads", "max_memory_usage", "max_execution_time")
CAPTURE_LIMITS = {"max_memory_usage": 8 * 2**30, "max_execution_time": 300}
CAPTURE_SESSION = {
    **SESSION_SETTINGS,
    **CAPTURE_LIMITS,
    "join_use_nulls": 1,
    "join_default_strictness": "ALL",
    "allow_experimental_correlated_subqueries": 1,
    "use_uncompressed_cache": 0,
    "use_query_cache": 0,
    "enable_reads_from_query_cache": 0,
    "enable_writes_to_query_cache": 0,
}
QUERY_LOG_COLUMNS = (
    "query_id, type, exception_code, exception, memory_usage, read_rows, query_duration_ms, "
    "Settings, ProfileEvents, query"
)

CANDIDATES: dict[str, dict[str, str | int]] = {
    "default": {},
    "join_order_0": {"query_plan_optimize_join_order_limit": 0},
    "join_order_16": {"query_plan_optimize_join_order_limit": 16},
    "hash": {"join_algorithm": "hash"},
    "parallel_hash": {"join_algorithm": "parallel_hash"},
    "grace_hash_8": {"join_algorithm": "grace_hash", "grace_hash_join_initial_buckets": 8},
    "grace_hash_32": {"join_algorithm": "grace_hash", "grace_hash_join_initial_buckets": 32},
    "partial_merge": {"join_algorithm": "partial_merge"},
    "full_sorting_merge": {"join_algorithm": "full_sorting_merge"},
    "auto": {"join_algorithm": "auto"},
    "hash_threads_2": {"join_algorithm": "hash", "max_threads": 2},
    "grace_hash_32_threads_2": {
        "join_algorithm": "grace_hash",
        "grace_hash_join_initial_buckets": 32,
        "max_threads": 2,
    },
    "grace_hash_32_spill": {
        "join_algorithm": "grace_hash",
        "grace_hash_join_initial_buckets": 32,
        "max_bytes_in_join": 1073741824,
        "max_bytes_before_external_group_by": 1073741824,
        "max_bytes_before_external_sort": 1073741824,
    },
    "partial_merge_spill": {
        "join_algorithm": "partial_merge",
        "max_bytes_in_join": 1073741824,
        "max_bytes_before_external_group_by": 1073741824,
        "max_bytes_before_external_sort": 1073741824,
    },
}


def strip_settings(sql: str) -> str:
    return TRAILING_SETTINGS.sub("", sql.strip().rstrip(";")).strip()


def coerce(value: Any) -> str | int:
    text = str(value)
    return int(text.partition(".")[0]) if re.fullmatch(r"-?\d+(?:\.0+)?", text) else text


def join_algorithms(plan_lines: Sequence[str]) -> list[str]:
    return sorted({match.group(1) for line in plan_lines for match in [ALGORITHM_LINE.search(line)] if match})


def scrub_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    return {str(name): value for name, value in settings.items() if not SECRET_SETTING.search(str(name))}


def setting_state(client: Any, names: Sequence[str]) -> dict[str, dict[str, Any]]:
    rows = client.execute(
        "SELECT name, value, changed FROM system.settings WHERE name IN %(names)s", {"names": tuple(sorted(set(names)))}
    )
    found = {name: {"available": True, "value": value, "changed": bool(changed)} for name, value, changed in rows}
    return {name: found.get(name, {"available": False, "value": None, "changed": False}) for name in sorted(set(names))}


def unavailable_settings(settings: Mapping[str, Any], state: Mapping[str, Mapping[str, Any]] | None) -> list[str]:
    if state is None:
        return []
    return sorted(name for name in settings if not state.get(name, {}).get("available", True))


def log_record(row: Sequence[Any]) -> dict[str, Any]:
    query_id, kind, code, exception, memory, read_rows, duration_ms, settings, events, query = row
    return {
        "query_id": query_id,
        "type": str(kind),
        "exception_code": code or None,
        "exception": (exception or "")[:2000] or None,
        "memory_usage_bytes": memory,
        "read_rows": read_rows,
        "duration_ms": duration_ms,
        "settings": scrub_settings(dict(settings)),
        "join_build_rows": events.get("JoinBuildTableRowCount", 0),
        "join_probe_rows": events.get("JoinProbeTableRowCount", 0),
        "query": query,
    }


def fetch_log(client: Any, query_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not query_ids:
        return {}
    client.execute("SYSTEM FLUSH LOGS")
    rows = client.execute(
        f"SELECT {QUERY_LOG_COLUMNS} FROM system.query_log WHERE type != 'QueryStart' AND query_id IN %(ids)s",
        {"ids": tuple(query_ids)},
    )
    records = {}
    for record in map(log_record, rows):
        query_id = record["query_id"]
        if query_id in records:
            raise ValueError(f"Ambiguous terminal query log for {query_id}")
        records[query_id] = record
    return records


def _execute_in_capture_session(
    client: Any,
    database: str,
    statement: str,
    settings: Mapping[str, Any],
    record: dict[str, Any],
) -> list[tuple[Any, ...]]:
    expected = {**CAPTURE_SESSION, **{name: coerce(value) for name, value in settings.items() if name != "database"}}
    try:
        if any(not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name) for name in expected):
            raise ValueError("Invalid setting name in capture replay")
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", database):
            raise ValueError("Invalid database name in capture replay")
        assignments = ", ".join(f"{quote_identifier(name)} = %(s{index})s" for index, name in enumerate(expected))
        parameters = {f"s{index}": value for index, value in enumerate(expected.values())}
        client.execute(f"USE {database}")
        client.execute(f"SET {assignments}", parameters)
        state = setting_state(client, tuple(expected))
        effective = {name: coerce(setting["value"]) for name, setting in state.items() if setting["available"]}
        if "database" in settings:
            expected["database"] = settings["database"]
            effective["database"] = client.execute("SELECT currentDatabase()")[0][0]
        record["effective_settings"] = effective
        if effective != expected:
            mismatches = {
                name: (value, effective.get(name)) for name, value in expected.items() if effective.get(name) != value
            }
            raise ValueError(f"Capture settings not applied (expected, effective): {mismatches}")
        return client.execute(statement, query_id=record["query_id"])
    finally:
        client.disconnect()


def explain_plan(client: Any, database: str, sql: str, settings: Mapping[str, Any], tag: str) -> dict[str, Any]:
    statement = rewrite_query_for_clickhouse(strip_settings(sql))
    query_id = f"cap-explain-{tag}-{uuid.uuid4().hex[:8]}"
    record: dict[str, Any] = {"query_id": query_id, "plan": None, "error": None, "effective_settings": None}
    try:
        rows = _execute_in_capture_session(client, database, f"EXPLAIN PLAN actions = 1 {statement}", settings, record)
        record["plan"] = "\n".join(str(row[0]) for row in rows) + "\n"
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"[:2000]
    entry = fetch_log(client, [query_id]).get(query_id)
    record["logged_settings"] = entry["settings"] if entry else None
    record["type"] = entry["type"] if entry else None
    record["exception_code"] = entry["exception_code"] if entry else None
    return record


def explain_algorithms(client: Any, database: str, sql: str, settings: Mapping[str, Any]) -> dict[str, Any]:
    record = explain_plan(client, database, sql, settings, "arm")
    plan = record["plan"]
    record["algorithms"] = join_algorithms(plan.splitlines()) if plan is not None else []
    return record


def failed_and_passing(payload: Mapping[str, Any], query: str) -> dict[str, list[dict[str, Any]]]:
    per_arm: dict[str, list[dict[str, Any]]] = {}
    for execution in payload["executions"]:
        if str(execution.get("query")) == query:
            per_arm.setdefault(execution["arm"], []).append(execution)
    return per_arm


def capture_arms(client: Any, payload: Mapping[str, Any], query: str) -> dict[str, Any]:
    arms: dict[str, Any] = {}
    for arm, executions in failed_and_passing(payload, query).items():
        ids = [execution["engine_query_id"] for execution in executions if execution.get("engine_query_id")]
        log = fetch_log(client, ids)
        records = []
        for execution in executions:
            entry = log.get(execution.get("engine_query_id") or "")
            records.append(
                {
                    "phase": execution["phase"],
                    "round": execution.get("round"),
                    "accepted": execution.get("accepted"),
                    "ok": execution["ok"],
                    "rows": execution.get("rows"),
                    "checksum": execution.get("checksum"),
                    "error": execution.get("error"),
                    "engine_query_id": execution.get("engine_query_id"),
                    "log": entry,
                }
            )
        sample = next((r["log"] for r in records if r["accepted"] and r["ok"] and r["log"]), None)
        database = payload["arms"][arm]["database"]
        arms[arm] = {
            "database": database,
            "executions": records,
            "passed": sum(1 for record in records if record["ok"]),
            "failed": sum(1 for record in records if not record["ok"]),
            "peak_memory_bytes": max((r["log"]["memory_usage_bytes"] for r in records if r["log"]), default=None),
            "join_algorithm_setting": sample["settings"].get("join_algorithm") if sample else None,
            "logged_settings": sample["settings"] if sample else None,
            "plan": explain_algorithms(client, database, sample["query"], sample["settings"]) if sample else None,
        }
    return arms


def sweep(
    client: Any,
    database: str,
    sql: str,
    candidates: Mapping[str, Mapping[str, str | int]],
    tag: str,
    state: Mapping[str, Mapping[str, Any]] | None = None,
    baseline: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    statement = rewrite_query_for_clickhouse(strip_settings(sql))
    for name, settings in candidates.items():
        query_id = f"cap-{tag}-{name}-{uuid.uuid4().hex[:8]}"
        record: dict[str, Any] = {
            "settings": dict(settings),
            "query_id": query_id,
            "skipped": None,
            "checksum": None,
            "effective_settings": None,
        }
        missing = unavailable_settings(settings, state)
        if missing:
            record.update(ok=None, rows=None, error=None, skipped=f"setting unavailable on this server: {missing}")
            results[name] = record
            continue
        try:
            rows = _execute_in_capture_session(client, database, statement, {**(baseline or {}), **settings}, record)
            record.update(ok=True, rows=len(rows), checksum=compute_result_digest(rows), error=None)
        except Exception as exc:
            record.update(ok=False, rows=None, error=f"{type(exc).__name__}: {exc}"[:2000])
        results[name] = record
    log = fetch_log(client, [record["query_id"] for record in results.values() if not record["skipped"]])
    for record in results.values():
        entry = log.get(record["query_id"])
        record["logged_settings"] = entry["settings"] if entry else None
        record["type"] = entry["type"] if entry else None
        record["peak_memory_bytes"] = entry["memory_usage_bytes"] if entry else None
        record["duration_ms"] = entry["duration_ms"] if entry else None
        record["exception_code"] = entry["exception_code"] if entry else None
    return results


def render(report: Mapping[str, Any]) -> str:
    baseline = report["arms"].get(report["baseline"], {})
    settings = baseline.get("logged_settings") or {}
    lines = [
        f"# Capture for {report['benchmark']} Q{report['query']} on ClickHouse {report['server_version']}",
        "",
        f"Commit {report['commit']}; harness output `{report['harness_json']}`.",
    ]
    if PREDICATE_SETTING in settings:
        lines += [
            "",
            f"The baseline logged `{PREDICATE_SETTING}={settings[PREDICATE_SETTING]}`; it is not an unforced baseline.",
        ]
    lines += [
        "",
        "## Harness arms",
        "",
        "| Arm | Passed | Failed | Peak memory (GiB) | Join setting | Plan join algorithms | Error |",
        "|---|---|---|---|---|---|---|",
    ]
    for arm, record in report["arms"].items():
        peak = record["peak_memory_bytes"]
        error = next((e["error"] for e in record["executions"] if e["error"]), None) or ""
        plan = (record["plan"] or {}).get("algorithms") or []
        lines.append(
            f"| {arm} | {record['passed']} | {record['failed']} | "
            f"{'' if peak is None else format(peak / 2**30, '.2f')} | {record['join_algorithm_setting']} | "
            f"{', '.join(plan)} | {error.replace('|', '/')[:300]} |"
        )
    lines += [
        "",
        "## Setting sweep (fresh client against notuning database)",
        "",
        "| Candidate | Settings | Result | Rows | Peak memory (GiB) | Seconds | Error |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, record in report["sweep"].items():
        peak = record["peak_memory_bytes"]
        seconds = record["duration_ms"]
        lines.append(
            f"| {name} | {json.dumps(record['settings'])} | {'skipped' if record['skipped'] else 'pass' if record['ok'] else 'fail'} | "
            f"{'' if record['rows'] is None else record['rows']} | "
            f"{'' if peak is None else format(peak / 2**30, '.2f')} | "
            f"{'' if seconds is None else format(seconds / 1000, '.1f')} | "
            f"{(record['skipped'] or record['error'] or '').replace('|', '/')[:200]} |"
        )
    return "\n".join(lines) + "\n"


def explain_join_order_plans(
    client: Any,
    database: str,
    sql: str,
    limits: Sequence[int],
    state: Mapping[str, Mapping[str, Any]] | None = None,
    baseline: Mapping[str, Any] | None = None,
) -> dict[int, dict[str, Any]]:
    plans: dict[int, dict[str, Any]] = {}
    for limit in limits:
        settings = {JOIN_ORDER_SETTING: limit}
        missing = unavailable_settings(settings, state)
        if missing:
            plans[limit] = {
                "query_id": None,
                "plan": None,
                "error": None,
                "logged_settings": None,
                "effective_settings": None,
                "skipped": f"setting unavailable on this server: {missing}",
            }
            continue
        replay = {**(baseline or {}), **settings}
        plans[limit] = {**explain_plan(client, database, sql, replay, f"order{limit}"), "skipped": None}
    return plans


def build_report(
    client: Any,
    payload: Mapping[str, Any],
    query: str,
    commit: str,
    harness_json: Path,
    *,
    benchmark: str = "TPC-H",
    candidates: Mapping[str, Mapping[str, str | int]] = CANDIDATES,
    explain_join_order: bool = False,
) -> dict[str, Any]:
    arms = capture_arms(client, payload, query)
    baseline = payload["config"]["baseline"]
    reference_arm = arms.get(baseline, {})
    sample = next(
        (r["log"] for r in reference_arm.get("executions", ()) if r["accepted"] and r["ok"] and r["log"]), None
    )
    reference_database = reference_arm.get("database")
    names = {*TRACKED_SETTINGS, *(name for settings in candidates.values() for name in settings)}
    state = setting_state(client, sorted(names))
    results = (
        sweep(client, reference_database, sample["query"], candidates, "q", state, sample["settings"])
        if sample and reference_database
        else {}
    )
    plans = (
        explain_join_order_plans(client, reference_database, sample["query"], (10, 0, 16), state, sample["settings"])
        if sample and reference_database and explain_join_order
        else {}
    )
    return {
        "benchmark": benchmark,
        "query": query,
        "commit": commit,
        "harness_json": str(harness_json),
        "server_version": client.execute("SELECT version()")[0][0],
        "settings": state,
        "candidates": list(candidates),
        "explain_join_order": explain_join_order,
        "arms": arms,
        "baseline": baseline,
        "sweep": results,
        "join_order_plans": plans,
    }


def main(argv: Sequence[str] | None = None) -> int:
    from clickhouse_driver import Client

    parser = argparse.ArgumentParser(prog="python -m scripts.tuning_evidence.capture")
    parser.add_argument("harness_json", type=Path)
    parser.add_argument("--query", default="21")
    parser.add_argument("--commit", required=True)
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--user", default="default")
    parser.add_argument("--password-env", default="CLICKHOUSE_PASSWORD")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--benchmark", default="TPC-H", help="benchmark label for the report title")
    parser.add_argument("--candidates", help="comma-separated candidate names to sweep (default: all)")
    parser.add_argument(
        "--explain-join-order", action="store_true", help="save EXPLAIN PLAN at join order limits 10 and 0"
    )
    args = parser.parse_args(argv)
    payload = json.loads(args.harness_json.read_text(encoding="utf-8"))
    client = Client(
        host=args.host,
        port=args.port,
        user=args.user,
        password=os.environ.get(args.password_env, ""),
        send_receive_timeout=600,
        disable_reconnect=True,
    )
    names = [name.strip() for name in args.candidates.split(",")] if args.candidates else list(CANDIDATES)
    report = build_report(
        client,
        payload,
        args.query,
        args.commit,
        args.harness_json,
        benchmark=args.benchmark,
        candidates={name: CANDIDATES[name] for name in names},
        explain_join_order=args.explain_join_order,
    )
    args.out.mkdir(parents=True, exist_ok=True)
    for limit, plan in report["join_order_plans"].items():
        text = plan["plan"] or plan["skipped"] or f"{plan['error']}\n"
        (args.out / f"q{args.query}-explain-plan-join-order-limit-{limit}.txt").write_text(text, encoding="utf-8")
    (args.out / "capture.json").write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    (args.out / "capture.md").write_text(render(report), encoding="utf-8")
    print(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
