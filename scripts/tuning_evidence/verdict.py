from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from benchbox.core.results.query_status import qualification_failed
from benchbox.core.results.status import CLI_FAILURE_VALIDATION_STATUSES, normalize_validation_status
from benchbox.core.tuning.interface import CLICKHOUSE_PERFORMANCE_SETTINGS
from scripts.tuning_evidence import stats
from scripts.tuning_evidence.capture import (
    CANDIDATES,
    CAPTURE_LIMITS,
    CAPTURE_SESSION,
    JOIN_ORDER_SETTING,
    PREDICATE_SETTING,
    coerce,
)
from scripts.tuning_evidence.harness import PHASE_TIMED, PHASE_WARMUP, _arm_blockers, round_samples

JOIN_ORDER_LIMITS = ("10", "0", "16")
JOIN_CORRECTNESS = {"join_default_strictness": "ALL", "join_use_nulls": 1}
Q5_PINS = {
    "25.8.33.6": "ghcr.io/benchbox-dev/clickhouse@sha256:0152dd511befe6a2c2ef53e930726179669b08116da78500b37c51c96ff5ee77",
    "26.8.46.6": "ghcr.io/benchbox-dev/clickhouse@sha256:e49863ded96abdc0545bcd0320c1b99c979c18f27915eb6519a5546760d24cb9",
    "26.10.30.10": "ghcr.io/benchbox-dev/clickhouse@sha256:0423b6d76626fe2868e8bfbeda848131464d65507978264fbed2bebca3649005",
}
UAT_FIELDS = ("platform", "benchmark", "scale", "status", "exit_code", "elapsed_s")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _clip(text: Any, limit: int = 300) -> str:
    return " ".join(str(text).split())[:limit]


def check_settings(
    label: str, logged: Mapping[str, Any] | None, expected: Mapping[str, Any], unset: Sequence[str]
) -> list[str]:
    if logged is None:
        return [f"{label}: no query-log settings were captured"]
    problems = [
        f"{label}: logged setting {name} is {logged.get(name)!r}, expected {value!r}"
        for name, value in expected.items()
        if name not in logged or coerce(logged[name]) != coerce(value)
    ]
    problems += [
        f"{label}: setting {name} is set to {logged[name]!r}, expected unset" for name in unset if name in logged
    ]
    return problems


def _valid_duration(seconds: Any) -> bool:
    return type(seconds) in (int, float) and 0 < seconds < math.inf


def _execution_problem(record: Mapping[str, Any]) -> str | None:
    if not record["ok"]:
        return f"failed: {_clip(record.get('error'))}"
    if type(record.get("rows")) is not int or record["rows"] < 0:
        return "recorded no valid row count"
    if not isinstance(record.get("checksum"), str) or not record["checksum"]:
        return "recorded no answer digest"
    if record["phase"] == PHASE_TIMED and not _valid_duration(record.get("elapsed_seconds")):
        return "recorded an invalid duration"
    return None


def check_harness(
    payload: Mapping[str, Any], *, queries: Sequence[str], rounds: int, warmups: int, arms: Sequence[str] = ()
) -> list[str]:
    problems: list[str] = []
    if payload.get("status") != "completed":
        problems.append(f"harness run {payload.get('status')}: {payload.get('abort_reason') or payload.get('error')}")
    problems += [
        f"harness evidence blocker: {blocker}" for blocker in (payload.get("evidence") or {}).get("blockers", [])
    ]
    results = payload.get("results", {})
    if (results.get("calibration") or {}).get("passed") is not True:
        problems.append("A/A calibration did not pass")
    if results.get("error") or results.get("sql_differs"):
        problems.append(f"harness could not compare equivalent SQL: {results.get('error') or results['sql_differs']}")
    mismatches = (results.get("correctness") or {}).get("mismatched_queries", {})
    for arm, reported_queries in mismatches.items():
        required = sorted(set(queries).intersection(reported_queries))
        if required:
            problems.append(f"arm {arm}: answer mismatch for queries {', '.join(required)}")
    arm_names = list(arms) or [arm["name"] for arm in payload.get("config", {}).get("arms", [])]
    if not arm_names:
        arm_names = list(payload.get("arms", {}))
    if not arm_names:
        problems.append("harness recorded no arms")
    problems += _arm_blockers(payload, arm_names)
    executions = [e for e in payload.get("executions", []) if e.get("accepted")]
    config = payload.get("config") or {}
    if sorted(config.get("queries") or []) != sorted(queries) or sorted(payload.get("queries", [])) != sorted(queries):
        problems.append("configured and recorded workloads must match the requested queries")
    if any(
        e["arm"] not in arm_names or e["query"] not in queries or e["phase"] not in (PHASE_WARMUP, PHASE_TIMED)
        for e in executions
    ):
        problems.append("accepted execution outside the requested workload")
    for query in queries:
        answers = {(e.get("rows"), e.get("checksum")) for e in executions if e["ok"] and str(e["query"]) == query}
        if len(answers) > 1:
            problems.append(f"Q{query}: accepted executions returned different answers")
    for arm in arm_names:
        if arm not in payload.get("arms", {}):
            problems.append(f"arm {arm} has no record")
        else:
            problems += _check_rounds(executions, arm, queries, rounds, warmups)
    problems += _calibration_problems(payload, queries, rounds, arm_names, samples_valid=not problems)
    return problems


def _check_rounds(
    executions: Sequence[Mapping[str, Any]], arm: str, queries: Sequence[str], rounds: int, warmups: int
) -> list[str]:
    problems = []
    for query in queries:
        for phase, expected in ((PHASE_WARMUP, warmups), (PHASE_TIMED, rounds)):
            records = [e for e in executions if e["arm"] == arm and e["query"] == query and e["phase"] == phase]
            label = f"arm {arm} Q{query} {phase}"
            if len(records) != expected or {e["round"] for e in records} != set(range(expected)):
                problems.append(f"{label}: {len(records)} accepted records, expected {expected}")
            for record in records:
                if problem := _execution_problem(record):
                    problems.append(f"{label} round {record['round']} {problem}")
    return problems


def _calibration_problems(
    payload: Mapping[str, Any],
    queries: Sequence[str],
    rounds: int,
    arms: Sequence[str],
    *,
    samples_valid: bool,
) -> list[str]:
    config = payload.get("config") or {}
    thresholds = stats.RuleThresholds()
    policy = {
        "thresholds": asdict(thresholds),
        "resamples": stats.DEFAULT_RESAMPLES,
        "confidence": stats.DEFAULT_CONFIDENCE,
        "calibration_file": None,
    }
    baseline, calibration = config.get("baseline"), config.get("calibration_arm")
    if (
        any(config.get(key) != value for key, value in policy.items())
        or type(config.get("seed")) is not int
        or baseline == calibration
        or baseline not in arms
        or calibration not in arms
    ):
        return ["incompatible in-run A/A calibration policy"]
    if not samples_valid:
        return []
    executions = payload["executions"]
    comparison = stats.compare(
        baseline,
        round_samples(executions, baseline, queries, range(rounds)),
        calibration,
        round_samples(executions, calibration, queries, range(rounds)),
        seed=config["seed"],
    )
    checked = stats.calibration_check(comparison, thresholds)
    return [f"recomputed A/A calibration: {reason}" for reason in checked.reasons]


def _setting_absent(report: Mapping[str, Any], settings: Mapping[str, Any]) -> bool:
    state = report.get("settings") or {}
    return any(state.get(name, {}).get("available") is False for name in settings)


def _finished(record: Mapping[str, Any]) -> bool:
    code = record.get("exception_code")
    return (
        record.get("type") == "QueryFinish"
        and "exception_code" in record
        and (code is None or type(code) is int and code == 0)
    )


def _historical_predicate_override(payload: Mapping[str, Any], dispatch_commit: str | None) -> dict[str, int]:
    source = payload.get("environment", {}).get("git", {}).get("commit")
    if not dispatch_commit or source == dispatch_commit:
        return {}
    sessions = [arm.get("session_settings") or {} for arm in payload.get("arms", {}).values()]
    if sessions and all(coerce(session.get(PREDICATE_SETTING)) == 1 for session in sessions):
        return {PREDICATE_SETTING: 1}
    return {}


def _baseline_problems(
    label: str, settings: Mapping[str, Any], expected: Mapping[str, Any], allowed: Sequence[str] = ()
) -> list[str]:
    controls = {**{key: value for key, value in CAPTURE_SESSION.items() if key not in CAPTURE_LIMITS}, **expected}
    present = {key: value for key, value in controls.items() if key in settings or key in expected}
    unexpected = sorted(CLICKHOUSE_PERFORMANCE_SETTINGS.intersection(settings).difference(expected, allowed))
    return check_settings(label, settings, present, unexpected)


def _reference_settings(arm: Mapping[str, Any]) -> Mapping[str, Any]:
    return next(
        (
            e["log"]["settings"]
            for e in arm.get("executions", [])
            if e.get("accepted") and e.get("ok") and (e.get("log") or {}).get("settings") is not None
        ),
        {},
    )


def _check_readback(label: str, record: Mapping[str, Any], replay: Mapping[str, Any]) -> list[str]:
    expected = {**CAPTURE_SESSION, **replay}
    effective = record.get("effective_settings")
    problems = check_settings(label, effective, expected, ())
    if effective is not None and set(effective) != set(expected):
        problems.append(f"{label}: readback must cover exactly the replayed settings")
    if not _finished(record):
        problems.append(f"{label}: server did not confirm query completion")
    logged = record.get("logged_settings")
    if logged is None:
        problems.append(f"{label}: no query-log settings were captured")
    else:
        terminal = {key: value for key, value in expected.items() if key in replay or key in logged}
        unexpected = sorted(CLICKHOUSE_PERFORMANCE_SETTINGS.intersection(logged).difference(replay))
        problems += check_settings(label, logged, terminal, unexpected)
    return problems


def check_sweep(report: Mapping[str, Any], required: Sequence[str]) -> list[str]:
    problems: list[str] = []
    sweep = report.get("sweep") or {}
    baseline = report.get("arms", {}).get(report.get("baseline"), {})
    source = _reference_settings(baseline)
    answers = {
        (entry.get("rows"), entry.get("checksum"))
        for entry in baseline.get("executions", [])
        if entry.get("accepted") and entry["ok"]
    }
    for name in required:
        record = sweep.get(name)
        if record is None:
            problems.append(f"sweep candidate {name} has no record")
        elif record.get("skipped"):
            if not _setting_absent(report, CANDIDATES[name]):
                problems.append(f"sweep candidate {name} was skipped although its settings exist: {record['skipped']}")
        elif _setting_absent(report, CANDIDATES[name]):
            problems.append(f"sweep candidate {name} ran despite an unavailable setting")
        elif not record.get("ok"):
            problems.append(f"sweep candidate {name} failed: {_clip(record.get('error'))}")
        elif record.get("logged_settings") is None:
            problems.append(f"sweep candidate {name}: client settings were not captured")
        else:
            answer = (record.get("rows"), record.get("checksum"))
            if not answer[1] or answer[0] is None or answers != {answer}:
                problems.append(f"sweep candidate {name}: answer differs from the verified baseline")
            expected = CANDIDATES[name]
            if record.get("settings") != expected:
                problems.append(f"sweep candidate {name}: wrong requested settings")
            problems += _check_readback(f"sweep candidate {name}", record, {**source, **expected})
    return problems


def check_join_order_plans(report: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    plans = report.get("join_order_plans") or {}
    baseline = _reference_settings(report.get("arms", {}).get(report.get("baseline"), {}))
    for limit in JOIN_ORDER_LIMITS:
        plan = plans.get(limit)
        label = f"EXPLAIN at join order limit {limit}"
        if plan is None:
            problems.append(f"{label} has no record")
        elif plan.get("skipped"):
            if not _setting_absent(report, {JOIN_ORDER_SETTING: limit}):
                problems.append(f"{label} was skipped although the setting exists")
        elif _setting_absent(report, {JOIN_ORDER_SETTING: limit}):
            problems.append(f"{label} ran despite an unavailable setting")
        elif plan.get("error"):
            problems.append(f"{label} failed: {_clip(plan['error'])}")
        elif not plan.get("plan"):
            problems.append(f"{label} returned no plan")
        elif plan.get("logged_settings") is None:
            problems.append(f"{label}: client settings were not captured")
        else:
            problems += _check_readback(label, plan, {**baseline, JOIN_ORDER_SETTING: limit})
    return problems


def check_capture(
    report: Mapping[str, Any],
    *,
    required_candidates: Sequence[str] = (),
    explain_join_order: bool = False,
    expected: Mapping[str, str] | None = None,
    unset: Sequence[str] = (),
    historical_predicate: Mapping[str, int] | None = None,
) -> list[str]:
    problems: list[str] = []
    if not report.get("server_version"):
        problems.append("capture recorded no server version")
    arms = report.get("arms") or {}
    if not arms:
        problems.append("capture recorded no arms")
    sql = set()
    required = {**(expected or {}), "join_use_nulls": 1, **(historical_predicate or {})}
    for arm, record in arms.items():
        accepted = [e for e in record.get("executions", []) if e.get("accepted")]
        if not accepted:
            problems.append(f"capture arm {arm}: no accepted executions")
        for entry in accepted:
            log = entry.get("log") or {}
            sql.add(log.get("query"))
            label = f"capture arm {arm} execution {entry.get('engine_query_id')}"
            logged = log.get("settings")
            if logged is None:
                problems.append(f"{label}: no query-log settings were captured")
            else:
                problems += _baseline_problems(label, logged, required)
                problems += check_settings(label, logged, {}, unset)
                if "database" in logged and logged["database"] != record.get("database"):
                    problems.append(f"{label}: logged database differs from the captured arm")
                for name in CAPTURE_LIMITS.keys() - logged.keys() - required.keys():
                    problems.append(f"{label}: missing measured resource limit {name}")
            if not _finished(log) or not entry.get("ok"):
                problems.append(f"{label}: execution did not finish successfully")
            if not entry.get("engine_query_id") or log.get("query_id") != entry["engine_query_id"]:
                problems.append(f"{label}: query log does not match execution")
        plan = record.get("plan")
        if plan is None:
            problems.append(f"capture arm {arm}: no query-log record to plan from")
        elif plan.get("error"):
            problems.append(f"capture arm {arm}: EXPLAIN failed: {_clip(plan['error'])}")
        elif not (plan.get("plan") or "").strip():
            problems.append(f"capture arm {arm}: EXPLAIN returned no plan")
        elif plan.get("logged_settings") is None:
            problems.append(f"capture arm {arm}: EXPLAIN client settings were not captured")
        else:
            problems += _check_readback(f"capture arm {arm}: EXPLAIN", plan, _reference_settings(record))
    if len(sql) != 1 or not all(sql):
        problems.append("capture requires identical executed SQL for every accepted execution")
    problems += check_sweep(report, required_candidates)
    if explain_join_order:
        problems += check_join_order_plans(report)
    return problems


def parse_cell_record(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    found = None
    for match in re.finditer(r"^\{", text, re.MULTILINE):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and "status" in value and "platform" in value:
            found = value
    return found


def result_rows(path: str | None, *, platform: str, benchmark: str) -> list[dict[str, Any]] | None:
    if not path:
        return None
    try:
        data = load_json(Path(path))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    platform_info = data.get("platform")
    deployment = platform.removeprefix("clickhouse-").title()
    if not isinstance(platform_info, dict) or platform_info.get("name") not in (
        f"ClickHouse {deployment}",
        f"ClickHouse ({deployment})",
    ):
        return None
    benchmark_info = data.get("benchmark")
    if not isinstance(benchmark_info, dict) or benchmark_info.get("id") != benchmark:
        return None
    scale = benchmark_info.get("scale_factor")
    if type(scale) not in (int, float) or scale != 1:
        return None
    summary = data.get("summary")
    if not isinstance(summary, dict) or qualification_failed(data.get("validation")):
        return None
    status = normalize_validation_status(summary.get("validation"))
    if status in CLI_FAILURE_VALIDATION_STATUSES or status == "invalid":
        return None
    rows = data.get("queries")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    measured = sum(row.get("run_type") == "measurement" for row in rows)
    counts = summary.get("queries")
    if not isinstance(counts, dict) or counts.get("failed") != 0 or counts.get("skipped", 0) != 0:
        return None
    return rows if counts.get("total") == counts.get("passed") == measured else None


def _retained_result(root: Path, filename: object) -> str | None:
    if not isinstance(filename, str) or Path(filename).name != filename or Path(filename).suffix != ".json":
        return None
    path = root / filename
    try:
        if path.resolve() == path and path.is_file():
            return str(path)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _uat_queries(benchmark: str, platform: str) -> set[str]:
    if benchmark == "tpch":
        return {str(i) for i in range(1, 23)}
    if benchmark == "datavault":
        from benchbox.core.datavault.queries import DataVaultQueryManager

        return {str(query) for query in DataVaultQueryManager.QUERY_TEMPLATES}

    from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark
    from benchbox.core.tpchavoc.queries import TPCHavocQueryManager

    return {
        f"{query}_v{variant}"
        for query, variants in TPCHavocQueryManager().variant_generators.items()
        for variant in variants
    } - set(object.__new__(TPCHavocBenchmark).get_platform_skip_queries(platform))


def _check_power_rows(rows: list[dict[str, Any]], queries: set[str], label: str) -> list[str]:
    phases = {0: "warmup", 1: "measurement", 2: "measurement", 3: "measurement"}
    seen: dict[int, set[str]] = {iteration: set() for iteration in phases}
    problems = []
    for row in rows:
        phase, iteration, query = row.get("run_type"), row.get("iter"), row.get("id")
        if (
            not isinstance(query, str)
            or query not in queries
            or type(iteration) is not int
            or iteration not in phases
            or phase != phases[iteration]
            or row.get("test_type") != "power"
        ):
            problems.append(f"{label}: unexpected power record {query!r} ({phase!r}, iteration {iteration!r})")
            continue
        if query in seen[iteration]:
            problems.append(f"{label}: duplicate query {query} in {phase} iteration {iteration}")
        seen[iteration].add(query)
        elapsed = row.get("ms")
        if row.get("status") != "SUCCESS":
            problems.append(f"{label}: query {query} status {row.get('status')} in {phase} iteration {iteration}")
        elif (row.get("row_count_validation") or {}).get("status") in {"FAILED", "ERROR"}:
            problems.append(f"{label}: query {query} failed row-count validation in {phase} iteration {iteration}")
        elif phase == "measurement" and (type(elapsed) not in (int, float) or not 0 <= elapsed < math.inf):
            problems.append(f"{label}: query {query} has no valid timing in measurement iteration {iteration}")
    for iteration, phase in phases.items():
        if missing := queries - seen[iteration]:
            problems.append(f"{label}: {phase} iteration {iteration} missing queries: {', '.join(sorted(missing))}")
    return problems


def check_uat_cell(directory: Path, cell: str) -> tuple[dict[str, Any], list[str]]:
    platform, _, benchmark = cell.partition(":")
    row: dict[str, Any] = {"platform": platform, "benchmark": benchmark, "status": "missing", "elapsed_s": None}
    if platform not in {"clickhouse-local", "clickhouse-server"} or benchmark not in {"tpch", "tpchavoc", "datavault"}:
        return row, [f"{cell}: unsupported UAT cell"]
    stem = f"{platform}-{benchmark}"
    out = directory / f"{stem}.out"
    if out.is_symlink() or not out.is_file():
        return row, [f"{cell}: no output file {out.name}"]
    record = parse_cell_record(out.read_text(encoding="utf-8", errors="replace"))
    if record is None:
        return row, [f"{cell}: no cell record in {out.name}"]
    problems = [f"{cell}: record lacks {name}" for name in UAT_FIELDS if record.get(name) is None]
    elapsed = record.get("elapsed_s")
    if type(elapsed) not in (int, float) or not 0 <= elapsed < math.inf:
        problems.append(f"{cell}: elapsed_s {elapsed!r} is not a duration")
    else:
        row["elapsed_s"] = elapsed
    if (record.get("platform"), record.get("benchmark")) != (platform, benchmark):
        problems.append(f"{cell}: record is for {record.get('platform')}/{record.get('benchmark')}")
    scale = record.get("scale")
    if type(scale) not in (int, float) or scale != 1:
        problems.append(f"{cell}: record scale {scale!r} is not SF1")
    row["status"] = str(record.get("status"))
    if record.get("status") != "passed" or record.get("exit_code") != 0:
        problems.append(f"{cell}: status {record.get('status')}, exit code {record.get('exit_code')}")
    result = record.get("result_path")
    path = None
    if isinstance(result, str):
        parent, _, filename = result.partition("/")
        if parent == f"{stem}-results":
            path = _retained_result(directory.resolve() / parent, filename)
    rows = result_rows(path, platform=platform, benchmark=benchmark)
    if not rows:
        problems.append(f"{cell}: no query records in a matching retained result bundle")
    else:
        problems.extend(_check_power_rows(rows, _uat_queries(benchmark, platform), cell))
    if problems and row["status"] == "passed":
        row["status"] = "invalid"
    return row, problems


def render_uat_summary(rows: Sequence[Mapping[str, Any]]) -> str:
    lines = ["## ClickHouse UAT cells", "", "| Platform | Benchmark | Status | Elapsed (s) |", "|---|---|---|---|"]
    for row in rows:
        elapsed = "" if row["elapsed_s"] is None else format(row["elapsed_s"], ".1f")
        lines.append(f"| {row['platform']} | {row['benchmark']} | {row['status']} | {elapsed} |")
    return "\n".join(lines) + "\n"


def check_chdb(results: Path, log: Path, version_file: Path, query: str) -> list[str]:
    problems: list[str] = []
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    names = re.findall(r"^result_json (.+)$", text, re.MULTILINE)
    path = _retained_result(results.parent.resolve() / results.name, names[0]) if len(names) == 1 else None
    rows = result_rows(path, platform="clickhouse-local", benchmark="tpchavoc")
    if not rows:
        problems.append(f"chDB: no query records in the retained invocation bundle for {query}")
    else:
        problems.extend(_check_power_rows(rows, {query}, "chDB"))
    if not re.search(r"^max_rss_kib \d+\s*$", text, re.MULTILINE):
        problems.append(f"chDB: no peak RSS line in {log.name}")
    if not version_file.is_file() or not version_file.read_text(encoding="utf-8").strip():
        problems.append("chDB: no chDB version was recorded")
    return problems


def _query_seconds(payload: Mapping[str, Any], arm: str, query: str) -> dict[str, Any]:
    times = [
        e["elapsed_seconds"]
        for e in payload["executions"]
        if e.get("accepted")
        and e["ok"]
        and e["phase"] == PHASE_TIMED
        and e["arm"] == arm
        and str(e["query"]) == query
        and _valid_duration(e.get("elapsed_seconds"))
    ]
    if not times:
        return {"n": 0, "median": None, "min": None, "max": None}
    return {"n": len(times), "median": statistics.median(times), "min": min(times), "max": max(times)}


def _check_sessions(payload: Mapping[str, Any], historical: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    for arm, record in payload.get("arms", {}).items():
        session = record.get("session_settings")
        if not isinstance(session, dict):
            problems.append(f"arm {arm}: missing effective session settings")
        else:
            problems += _baseline_problems(
                f"arm {arm}", session, {**JOIN_CORRECTNESS, **historical}, (JOIN_ORDER_SETTING,)
            )
    return problems


def _check_q5_config(payload: dict, report: dict) -> list[str]:
    config = payload.get("config") or {}
    required = {
        "platform": "clickhouse-server",
        "benchmark": "datavault",
        "scale_factor": 1,
        "seed": 42,
        "cold": False,
        "cache_policy": "warm",
        "baseline": "N",
        "calibration_arm": "N2",
        "queries": ["5"],
        "rounds": 9,
        "warmup_rounds": 1,
        "timeout_seconds": 300,
        "streams": 0,
    }
    problems = [f"expected {key}={value}" for key, value in required.items() if config.get(key) != value]
    specs = config.get("arms", [])
    if [a["name"] for a in specs] != ["N", "N2"]:
        problems.append("expected only N and N2")
    state = (report.get("settings") or {}).get(JOIN_ORDER_SETTING, {})
    if type(state.get("available")) is not bool or (state["available"] and not isinstance(state.get("value"), str)):
        problems.append("expected recorded availability and default value for the join-order setting")
    for spec in specs:
        arm = spec["name"]
        record = payload.get("arms", {}).get(arm, {})
        if spec != record.get("spec") or spec.get("load") != "notuning" or spec.get("session") != "notuning":
            problems.append(f"arm {arm}: expected matching untuned arm specification")
        if any(spec.get(field) for field in ("layout", "layout_from", "pack")):
            problems.append(f"arm {arm}: unexpected tuning layout")
        if record.get("engine_version") != report.get("server_version"):
            problems.append(f"arm {arm}: engine version differs from capture")
        session = record.get("session_settings")
        if not isinstance(session, dict) or state.get("available") != (JOIN_ORDER_SETTING in session):
            problems.append(f"arm {arm}: unverified join-order setting availability")
            continue
        if state.get("changed") is not False or session.get(JOIN_ORDER_SETTING) != state.get("value"):
            problems.append(f"arm {arm}: join-order limit differs from server default")
    return problems


def _comparison_problems(payload: dict, report: dict, query: str) -> list[str]:
    arms = ("N", "N2")
    problems = check_harness(payload, queries=[query], rounds=9, warmups=1, arms=arms)
    problems += match_capture(payload, report, query)
    problems += _check_q5_config(payload, report)
    problems += _check_sessions(payload, {})
    problems += check_capture(
        report,
        required_candidates=("default", "join_order_0", "join_order_16"),
        explain_join_order=True,
        expected={name: str(value) for name, value in CAPTURE_LIMITS.items()},
        unset=["max_threads", JOIN_ORDER_SETTING, "join_algorithm"],
    )
    return problems


def match_capture(payload: dict, report: dict, query: str) -> list[str]:
    arms = {"N", "N2"}
    problems = []
    source = payload.get("environment", {}).get("git") or {}
    if source.get("dirty") is not False or not source.get("commit") or source["commit"] != report.get("commit"):
        problems.append("capture and harness must identify the same clean source commit")
    if report.get("query") != query or set(report.get("arms", {})) != arms or report.get("baseline") != "N":
        problems.append(f"expected a Q{query} capture of N and N2 with baseline N")
    seen = set()
    for arm in sorted(arms):
        expected = {
            e.get("engine_query_id"): (e["phase"], e["round"], e["rows"], e.get("checksum"))
            for e in payload["executions"]
            if e["arm"] == arm and str(e["query"]) == query and e.get("accepted")
        }
        capture_arm = report.get("arms", {}).get(arm, {})
        database = payload.get("arms", {}).get(arm, {}).get("database")
        if not isinstance(database, str) or not database or capture_arm.get("database") != database:
            problems.append(f"arm {arm}: capture database does not match the loaded arm")
        captured = capture_arm.get("executions", [])
        observed = {
            (e.get("log") or {}).get("query_id"): (e.get("phase"), e.get("round"), e.get("rows"), e.get("checksum"))
            for e in captured
            if e.get("accepted")
        }
        count = sum(
            1 for e in payload["executions"] if e["arm"] == arm and str(e["query"]) == query and e.get("accepted")
        )
        if seen.intersection(expected):
            problems.append("capture reused a query ID across arms")
        seen.update(expected)
        captured_count = sum(1 for entry in captured if entry.get("accepted"))
        if not all(expected) or not count or len(expected) != count or captured_count != count or expected != observed:
            problems.append(f"arm {arm}: accepted executions do not match the captured queries")
    return problems


def _load_manifest(arm: Mapping[str, Any]) -> str | None:
    digests = arm.get("load_input_sha256")
    tables = arm.get("table_rows")
    if (
        not isinstance(digests, dict)
        or not digests
        or not isinstance(tables, dict)
        or digests.keys() != tables.keys()
        or not all(
            name
            and isinstance(parts, list)
            and parts
            and all(isinstance(part, str) and re.fullmatch(r"[0-9a-f]{64}", part) for part in parts)
            for name, parts in digests.items()
        )
    ):
        return None
    return json.dumps(digests, sort_keys=True, separators=(",", ":"))


def _image_identity(directory: Path, version: str) -> str | None:
    env = directory / "env"
    reported_version = (env / "ch-version.txt").read_text(encoding="utf-8").strip()
    image_id = (env / "docker-container-image-id.txt").read_text(encoding="utf-8").strip()
    image = load_json(env / "docker-image.json")
    digest = Q5_PINS.get(version)
    repo_digests = image.get("repo_digests")
    if (
        reported_version == version
        and re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
        and image.get("id") == image_id
        and digest is not None
        and isinstance(repo_digests, list)
        and digest in repo_digests
    ):
        return digest
    return None


def _timed_peak(capture_arm: Mapping[str, Any]) -> int | None:
    values = [
        (entry.get("log") or {}).get("memory_usage_bytes")
        for entry in capture_arm.get("executions", [])
        if entry.get("accepted") and entry["phase"] == PHASE_TIMED
    ]
    return max(values) if len(values) == 9 and all(type(value) is int and value >= 0 for value in values) else None


def _join_order_outcomes(report: Mapping[str, Any]) -> dict[str, str]:
    plans = report.get("join_order_plans") or {}
    return {
        limit: f"skipped: {plan['skipped']}" if plan.get("skipped") else "error" if plan.get("error") else "plan"
        for limit in JOIN_ORDER_LIMITS
        if (plan := plans.get(limit)) is not None
    }


def compare_runs(runs: Mapping[str, Path], query: str, arm: str) -> tuple[dict[str, Any], list[str]]:
    problems: list[str] = []
    if query != "5" or arm not in {"N", "N2"}:
        return {}, ["the comparison requires Q5 in a verified N or N2 arm"]
    summary: dict[str, Any] = {}
    manifests = {}
    executed_sql = set()
    hosts = set()
    commits = set()
    sql_hashes = set()
    for label, directory in runs.items():
        payload = load_json(directory / "harness" / "harness.json")
        report = load_json(directory / "capture" / "capture.json")
        problems.extend(f"{label}: {problem}" for problem in _comparison_problems(payload, report, query))
        commits.add(report.get("commit"))
        host_info = payload.get("environment", {}).get("host") or {}
        hosts.add(tuple(host_info.get(key) for key in ("node", "machine", "cpu_count", "cpu_model", "memory_total_gb")))
        version = report.get("server_version")
        digest = _image_identity(directory, version)
        if digest is None:
            problems.append(f"{label}: launched image identity does not match the pin for {version}")
        for name in ("N", "N2"):
            manifests[f"{label}/{name}"] = _load_manifest(payload["arms"].get(name, {}))
            sql_hashes.add(payload.get("query_sql_sha256", {}).get(name, {}).get(query))
            executed_sql.update(
                (entry.get("log") or {}).get("query")
                for entry in report.get("arms", {}).get(name, {}).get("executions", [])
                if entry.get("accepted")
            )
        host = load_json(directory / "env" / "docker-host-config.json")
        limit = (directory / "env" / "guest-memory-max-start.txt").read_text(encoding="utf-8").strip()
        if any(host.get(key) != 12 * 2**30 for key in ("Memory", "MemorySwap")) or limit != str(12 * 2**30):
            problems.append(f"{label}: expected a 12 GiB container with no additional swap")
        seconds = _query_seconds(payload, arm, query)
        median = seconds["median"]
        join_order = (report.get("settings") or {}).get(JOIN_ORDER_SETTING) or {}
        arm_record = payload["arms"].get(arm, {})
        records = [
            e for e in payload["executions"] if e.get("accepted") and e["arm"] == arm and str(e["query"]) == query
        ]
        capture_arm = (report.get("arms") or {}).get(arm, {})
        peak = _timed_peak(capture_arm)
        if peak is None:
            problems.append(f"{label}: arm {arm} missing valid terminal memory samples for accepted timed rounds")
        algorithms = (capture_arm.get("plan") or {}).get("algorithms")
        if not isinstance(algorithms, list) or not all(isinstance(name, str) for name in algorithms):
            problems.append(f"{label}: invalid plan algorithms")
            algorithms = []
        load = arm_record.get("load_seconds")
        settled = arm_record.get("load_plus_settle_seconds")
        if not all(type(v) in (float, int) and 0 <= v < math.inf for v in (load, settled)) or settled < load:
            problems.append(f"{label}: invalid load or settle duration")
            load = settled = None
        summary[label] = {
            "server_version": version,
            "image_digest": digest,
            "join_order_setting_available": join_order.get("available"),
            "join_order_setting_value": join_order.get("value"),
            "load_seconds": load,
            "load_plus_settle_seconds": settled,
            "query_seconds": seconds,
            "load_over_query_median": load / median if load is not None and median else None,
            "rows": sorted({e["rows"] for e in records if e["ok"]}),
            "checksums": sorted({e["checksum"] for e in records if e["ok"] and e.get("checksum") is not None}),
            "peak_memory_bytes": peak,
            "peak_memory_scope": "accepted timed rounds",
            "plan_algorithms": algorithms,
            "join_order_plans": _join_order_outcomes(report),
            "data_manifest_sha256": _sha(manifests[f"{label}/{arm}"]),
        }
    if len(runs) != len(Q5_PINS) or {item["server_version"] for item in summary.values()} != Q5_PINS.keys():
        problems.append("the comparison requires every pinned server version exactly once")
    if len(commits) != 1 or not all(
        isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) for commit in commits
    ):
        problems.append("the comparison requires the same measured source commit")
    if len(hosts) != 1 or not all(next(iter(hosts))):
        problems.append("the comparison requires the same recorded host and hardware")
    if len(executed_sql) != 1 or not all(executed_sql):
        problems.append("the comparison requires identical executed SQL in every query log")
    if len(sql_hashes) != 1 or not all(sql_hashes):
        problems.append("the comparison requires identical query SQL")
    if len(set(manifests.values())) != 1 or not all(manifests.values()):
        problems.append(
            "the runs did not measure identical data: " + json.dumps({k: _sha(v) for k, v in manifests.items()})
        )
    rows = {tuple(item["rows"]) for item in summary.values()}
    if rows != {(5,)}:
        problems.append(f"expected five Data Vault SF1 Q5 rows in every run, got {sorted(rows)}")
    checksums = {tuple(item["checksums"]) for item in summary.values()}
    if len(checksums) != 1 or any(len(values) != 1 for values in checksums):
        problems.append(f"the runs did not produce identical verified Q{query} answers")
    return summary, problems


def _sha(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def _fmt(value: Any, spec: str = "") -> str:
    return "" if value is None else format(value, spec)


def render_comparison(summary: Mapping[str, Mapping[str, Any]], query: str) -> str:
    lines = [
        f"## Q{query} across pinned ClickHouse versions",
        "",
        "| Run | Version | Join-order setting | Value | Load (s) | Q median (s) | Q min-max (s) | Load / Q | Rows | Timed peak (GiB) | Plan |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for label, item in summary.items():
        seconds = item["query_seconds"]
        peak = item["peak_memory_bytes"]
        lines.append(
            f"| {label} | {item['server_version']} | "
            f"{'available' if item['join_order_setting_available'] else 'absent'} | "
            f"{_fmt(item['join_order_setting_value'])} | {_fmt(item['load_seconds'], '.1f')} | "
            f"{_fmt(seconds['median'], '.2f')} | {_fmt(seconds['min'], '.2f')}-{_fmt(seconds['max'], '.2f')} | "
            f"{_fmt(item['load_over_query_median'], '.1f')} | {', '.join(map(str, item['rows']))} | "
            f"{'' if peak is None else format(peak / 2**30, '.2f')} | {', '.join(item['plan_algorithms'] or [])} |"
        )
    return "\n".join(lines) + "\n"


def report_problems(problems: Sequence[str]) -> int:
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


def _expectations(args: argparse.Namespace) -> dict[str, str]:
    return dict(item.split("=", 1) for item in args.expect)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scripts.tuning_evidence.verdict")
    commands = parser.add_subparsers(dest="command", required=True)
    harness = commands.add_parser("harness")
    harness.add_argument("json", type=Path)
    harness.add_argument("--queries", required=True)
    harness.add_argument("--rounds", type=int, required=True)
    harness.add_argument("--warmups", type=int, default=1)
    capture = commands.add_parser("capture")
    capture.add_argument("json", type=Path)
    capture.add_argument("--require-candidates", default="")
    capture.add_argument("--harness", type=Path, required=True)
    capture.add_argument("--dispatch-commit", help="Workflow revision for distinguishing historical measurements")
    capture.add_argument("--query", required=True)
    capture.add_argument("--explain-join-order", action="store_true")
    capture.add_argument("--expect", action="append", default=[], metavar="NAME=VALUE")
    capture.add_argument("--unset", action="append", default=[])
    uat = commands.add_parser("uat")
    uat.add_argument("directory", type=Path)
    uat.add_argument("--cell", action="append", required=True, metavar="PLATFORM:BENCHMARK")
    uat.add_argument("--summary", type=Path)
    chdb = commands.add_parser("chdb")
    chdb.add_argument("--results", type=Path, required=True)
    chdb.add_argument("--log", type=Path, required=True)
    chdb.add_argument("--version-file", type=Path, required=True)
    chdb.add_argument("--query", required=True)
    compare = commands.add_parser("compare")
    compare.add_argument("--run", action="append", required=True, metavar="LABEL=DIR")
    compare.add_argument("--query", default="5")
    compare.add_argument("--arm", default="N")
    compare.add_argument("--prior-step-failed", action="store_true")
    compare.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "harness":
            queries = [query.strip() for query in args.queries.split(",")]
            return report_problems(
                check_harness(load_json(args.json), queries=queries, rounds=args.rounds, warmups=args.warmups)
            )
        if args.command == "capture":
            candidates = [name.strip() for name in args.require_candidates.split(",") if name.strip()]
            report = load_json(args.json)
            payload = load_json(args.harness)
            historical = _historical_predicate_override(payload, args.dispatch_commit)
            if historical:
                print("Historical capture: predicate optimization was forced, not a vendor-default baseline.")
            return report_problems(
                match_capture(payload, report, args.query)
                + _check_sessions(payload, historical)
                + check_capture(
                    report,
                    required_candidates=candidates,
                    explain_join_order=args.explain_join_order,
                    expected=_expectations(args),
                    unset=args.unset,
                    historical_predicate=historical,
                )
            )
        if args.command == "uat":
            rows, problems = [], []
            for cell in args.cell:
                row, cell_problems = check_uat_cell(args.directory, cell)
                rows.append(row)
                problems += cell_problems
            text = render_uat_summary(rows)
            if args.summary:
                args.summary.write_text(text, encoding="utf-8")
            print(text)
            return report_problems(problems)
        if args.command == "chdb":
            return report_problems(check_chdb(args.results, args.log, args.version_file, args.query))
        args.out.mkdir(parents=True, exist_ok=True)
        try:
            runs = {label: Path(path) for label, path in (item.split("=", 1) for item in args.run)}
            if len(runs) != len(args.run):
                raise ValueError("comparison run labels must be unique")
            summary, problems = compare_runs(runs, args.query, args.arm)
            if args.prior_step_failed:
                problems.append("a required measurement step failed")
            text = render_comparison(summary, args.query)
            receipt = json.dumps(
                {"verified": not problems, "problems": problems, "runs": summary}, indent=2, allow_nan=False
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
            problems = [f"Invalid comparison evidence: {exc}"]
            receipt = json.dumps({"verified": False, "problems": problems, "runs": {}}, indent=2)
            text = render_comparison({}, args.query)
        if problems:
            text = "**Diagnostic only: comparison failed verification.**\n\n" + text
        (args.out / "comparison.md").write_text(text, encoding="utf-8")
        (args.out / "comparison.json").write_text(receipt + "\n", encoding="utf-8")
        print(text)
        return report_problems(problems)
    except (OSError, ValueError, KeyError) as exc:
        return report_problems([f"{type(exc).__name__}: {exc}"])


if __name__ == "__main__":
    sys.exit(main())
