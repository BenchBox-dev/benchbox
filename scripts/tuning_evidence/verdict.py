from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from scripts.tuning_evidence.capture import JOIN_ORDER_SETTING
from scripts.tuning_evidence.harness import PHASE_TIMED, PHASE_WARMUP

JOIN_ORDER_LIMITS = ("10", "0")
UAT_FIELDS = ("platform", "benchmark", "scale", "status", "exit_code", "elapsed_s")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _clip(text: Any, limit: int = 300) -> str:
    return " ".join(str(text).split())[:limit]


def check_settings(
    label: str, logged: Mapping[str, Any] | None, expected: Mapping[str, str], unset: Sequence[str]
) -> list[str]:
    if logged is None:
        return [f"{label}: no query-log settings were captured"]
    problems = [
        f"{label}: logged setting {name} is {logged.get(name)!r}, expected {value!r}"
        for name, value in expected.items()
        if str(logged.get(name)) != value
    ]
    problems += [
        f"{label}: setting {name} is set to {logged[name]!r}, expected unset" for name in unset if name in logged
    ]
    return problems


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
    executions = [e for e in payload.get("executions", []) if e.get("accepted")]
    for arm in arm_names:
        if arm not in payload.get("arms", {}):
            problems.append(f"arm {arm} has no record")
            continue
        for query in queries:
            for phase, expected in ((PHASE_WARMUP, warmups), (PHASE_TIMED, rounds)):
                records = [
                    e for e in executions if e["arm"] == arm and str(e["query"]) == query and e["phase"] == phase
                ]
                label = f"arm {arm} Q{query} {phase}"
                if len(records) != expected or {e["round"] for e in records} != set(range(expected)):
                    problems.append(f"{label}: {len(records)} accepted records, expected {expected}")
                for record in records:
                    if not record["ok"]:
                        problems.append(f"{label} round {record['round']} failed: {_clip(record.get('error'))}")
                    elif record.get("rows") is None:
                        problems.append(f"{label} round {record['round']} recorded no row count")
    return problems


def _setting_absent(report: Mapping[str, Any], settings: Mapping[str, Any]) -> bool:
    state = report.get("settings") or {}
    return any(not state.get(name, {}).get("available", True) for name in settings)


def check_sweep(report: Mapping[str, Any], required: Sequence[str]) -> list[str]:
    problems: list[str] = []
    sweep = report.get("sweep") or {}
    for name in required:
        record = sweep.get(name)
        if record is None:
            problems.append(f"sweep candidate {name} has no record")
        elif record.get("skipped"):
            if not _setting_absent(report, record["settings"]):
                problems.append(f"sweep candidate {name} was skipped although its settings exist: {record['skipped']}")
        elif not record.get("ok"):
            problems.append(f"sweep candidate {name} failed: {_clip(record.get('error'))}")
        elif record.get("logged_settings") is None:
            problems.append(f"sweep candidate {name}: client settings were not captured")
    return problems


def check_join_order_plans(report: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    plans = report.get("join_order_plans") or {}
    for limit in JOIN_ORDER_LIMITS:
        plan = plans.get(limit)
        label = f"EXPLAIN at join order limit {limit}"
        if plan is None:
            problems.append(f"{label} has no record")
        elif plan.get("skipped"):
            if not _setting_absent(report, {JOIN_ORDER_SETTING: limit}):
                problems.append(f"{label} was skipped although the setting exists")
        elif plan.get("error"):
            problems.append(f"{label} failed: {_clip(plan['error'])}")
        elif not plan.get("plan"):
            problems.append(f"{label} returned no plan")
        elif plan.get("logged_settings") is None:
            problems.append(f"{label}: client settings were not captured")
    return problems


def check_capture(
    report: Mapping[str, Any],
    *,
    required_candidates: Sequence[str] = (),
    explain_join_order: bool = False,
    expected: Mapping[str, str] | None = None,
    unset: Sequence[str] = (),
) -> list[str]:
    problems: list[str] = []
    if not report.get("server_version"):
        problems.append("capture recorded no server version")
    arms = report.get("arms") or {}
    if not arms:
        problems.append("capture recorded no arms")
    for arm, record in arms.items():
        plan = record.get("plan")
        if plan is None:
            problems.append(f"capture arm {arm}: no query-log record to plan from")
        elif plan.get("error"):
            problems.append(f"capture arm {arm}: EXPLAIN failed: {_clip(plan['error'])}")
        elif not (plan.get("plan") or "").strip():
            problems.append(f"capture arm {arm}: EXPLAIN returned no plan")
        elif plan.get("logged_settings") is None:
            problems.append(f"capture arm {arm}: EXPLAIN client settings were not captured")
        if expected or unset:
            problems += check_settings(f"capture arm {arm}", record.get("logged_settings"), expected or {}, unset)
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


def result_rows(path: str | None) -> list[dict[str, Any]] | None:
    if not path:
        return None
    try:
        data = load_json(Path(path))
    except (OSError, ValueError):
        return None
    rows = data.get("queries") if isinstance(data, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


def check_uat_cell(directory: Path, cell: str) -> tuple[dict[str, Any], list[str]]:
    platform, benchmark = cell.split(":")
    row: dict[str, Any] = {"platform": platform, "benchmark": benchmark, "status": "missing", "elapsed_s": None}
    out = directory / f"{platform}-{benchmark}.out"
    if not out.is_file():
        return row, [f"{cell}: no output file {out.name}"]
    record = parse_cell_record(out.read_text(encoding="utf-8", errors="replace"))
    if record is None:
        return row, [f"{cell}: no cell record in {out.name}"]
    problems = [f"{cell}: record lacks {name}" for name in UAT_FIELDS if record.get(name) is None]
    elapsed = record.get("elapsed_s")
    if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool) or elapsed < 0:
        problems.append(f"{cell}: elapsed_s {elapsed!r} is not a duration")
    else:
        row["elapsed_s"] = elapsed
    if (record.get("platform"), record.get("benchmark")) != (platform, benchmark):
        problems.append(f"{cell}: record is for {record.get('platform')}/{record.get('benchmark')}")
    row["status"] = str(record.get("status"))
    if record.get("status") != "passed" or record.get("exit_code") != 0:
        problems.append(f"{cell}: status {record.get('status')}, exit code {record.get('exit_code')}")
    rows = result_rows(record.get("result_path"))
    if not rows:
        problems.append(f"{cell}: result file {record.get('result_path')} has no query records")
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
    pattern = re.compile(rf"(^|[^0-9]){re.escape(query)}$", re.IGNORECASE)
    matching = []
    for path in sorted(results.rglob("*.json")) if results.is_dir() else []:
        matching += [
            row for row in result_rows(str(path)) or [] if pattern.search(str(row.get("id", row.get("query_id", ""))))
        ]
    if not matching:
        problems.append(f"chDB: no result record for query {query} under {results}")
    for row in matching:
        if str(row.get("status")).upper() not in {"SUCCESS", "PASSED", "OK"}:
            problems.append(f"chDB: query {query} status {row.get('status')}")
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    if not re.search(r"^max_rss_kib \d+\s*$", text, re.MULTILINE):
        problems.append(f"chDB: no peak RSS line in {log.name}")
    if not version_file.is_file() or not version_file.read_text(encoding="utf-8").strip():
        problems.append("chDB: no chDB version was recorded")
    return problems


def _q_times(payload: Mapping[str, Any], arm: str, query: str) -> list[float]:
    return [
        e["elapsed_seconds"]
        for e in payload["executions"]
        if e.get("accepted") and e["ok"] and e["phase"] == PHASE_TIMED and e["arm"] == arm and str(e["query"]) == query
    ]


def compare_runs(runs: Mapping[str, Path], query: str, arm: str) -> tuple[dict[str, Any], list[str]]:
    problems: list[str] = []
    summary: dict[str, Any] = {}
    manifests = {}
    for label, directory in runs.items():
        payload = load_json(directory / "harness" / "harness.json")
        report = load_json(directory / "capture" / "capture.json")
        times = _q_times(payload, arm, query)
        join_order = (report.get("settings") or {}).get(JOIN_ORDER_SETTING) or {}
        arm_record = payload["arms"].get(arm, {})
        records = [
            e for e in payload["executions"] if e.get("accepted") and e["arm"] == arm and str(e["query"]) == query
        ]
        capture_arm = (report.get("arms") or {}).get(arm, {})
        load = arm_record.get("load_seconds")
        manifest = directory / "data-manifest.txt"
        manifests[label] = manifest.read_text(encoding="utf-8") if manifest.is_file() else None
        summary[label] = {
            "server_version": report.get("server_version"),
            "join_order_setting_available": join_order.get("available"),
            "join_order_setting_value": join_order.get("value"),
            "load_seconds": load,
            "load_plus_settle_seconds": arm_record.get("load_plus_settle_seconds"),
            "query_seconds": {
                "n": len(times),
                "median": statistics.median(times) if times else None,
                "min": min(times) if times else None,
                "max": max(times) if times else None,
            },
            "load_over_query_median": load / statistics.median(times) if load and times else None,
            "rows": sorted({e["rows"] for e in records if e["ok"]}),
            "checksums": sorted({e["checksum"] for e in records if e["ok"] and e.get("checksum") is not None}),
            "peak_memory_bytes": capture_arm.get("peak_memory_bytes"),
            "plan_algorithms": (capture_arm.get("plan") or {}).get("algorithms"),
            "join_order_plans": {
                limit: (
                    "skipped: " + plan["skipped"] if plan.get("skipped") else "error" if plan.get("error") else "plan"
                )
                for limit, plan in (report.get("join_order_plans") or {}).items()
            },
            "data_manifest_sha256": _sha(manifests[label]),
        }
    if len(set(manifests.values())) != 1 or None in manifests.values():
        problems.append(
            "the runs did not measure identical data: " + json.dumps({k: _sha(v) for k, v in manifests.items()})
        )
    rows = {tuple(item["rows"]) for item in summary.values()}
    if len(rows) != 1:
        problems.append(f"the runs returned different Q{query} row counts: {sorted(rows)}")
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
        "| Run | Version | Join-order setting | Value | Load (s) | Q median (s) | Q min-max (s) | Load / Q | Rows | Peak (GiB) | Plan |",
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
            return report_problems(
                check_capture(
                    load_json(args.json),
                    required_candidates=candidates,
                    explain_join_order=args.explain_join_order,
                    expected=_expectations(args),
                    unset=args.unset,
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
        runs = {label: Path(path) for label, path in (item.split("=", 1) for item in args.run)}
        summary, problems = compare_runs(runs, args.query, args.arm)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "comparison.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        text = render_comparison(summary, args.query)
        (args.out / "comparison.md").write_text(text, encoding="utf-8")
        print(text)
        return report_problems(problems)
    except (OSError, ValueError, KeyError) as exc:
        return report_problems([f"{type(exc).__name__}: {exc}"])


if __name__ == "__main__":
    sys.exit(main())
