from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from benchbox.core.dataframe.capabilities import OFFICIAL_QUALIFICATION, estimate_memory_required
from benchbox.core.tpcds.qualification.classification import REQUIRED_NONEMPTY
from benchbox.core.tpcds.qualification.library import STATEMENTS
from benchbox.core.tpcds.qualification.replay import replay_failures
from benchbox.core.tpcds.qualification.row_evidence import describe_error, discard_rows

ENGINES = ("polars", "pandas", "datafusion")


def load_results(directory: Path) -> dict[str, dict[str, dict[str, Any]]]:
    results: dict[str, dict[str, dict[str, Any]]] = {}
    for engine in ENGINES:
        path = directory / f"{engine}.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        results[engine] = {record["query"]: record for record in records if record.get("event") == "query_result"}
    return results


def load_engine_results(directory: Path) -> dict[str, dict[str, Any]]:
    path = directory / "summary.jsonl"
    if not path.exists():
        return {}
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {record["engine"]: record for record in records if record.get("event") == "engine_result"}


def load_max_rss_bytes(directory: Path) -> int | None:
    path = directory / "summary.jsonl"
    if not path.exists():
        return None
    limits = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("event") == "limits"
    ]
    return int(limits[0]["max_rss_bytes"]) if limits else None


def _not_qualified_failure(
    engine: str, statements: int, record: dict[str, Any], max_rss_bytes: int | None
) -> str | None:
    required = record.get("required_bytes")
    measurement = record.get("measurement")
    if max_rss_bytes is None:
        return "not_qualified without a recorded memory cap"
    if not isinstance(measurement, dict) or not measurement.get("run_id") or not isinstance(required, int):
        return "not_qualified without a measured requirement"
    expected = estimate_memory_required("tpcds", 1.0, engine, workload=OFFICIAL_QUALIFICATION).measured
    if expected is None or (expected.peak_bytes, expected.run_id, expected.date) != (
        required,
        measurement.get("run_id"),
        measurement.get("date"),
    ):
        return "not_qualified requirement does not match the recorded measurement"
    if required <= max_rss_bytes:
        return f"not_qualified requirement {required} does not exceed the {max_rss_bytes} byte cap"
    if statements:
        return f"not_qualified engine produced {statements} statement results"
    return None


def _engine_failure(
    engine: str,
    statements: int,
    engine_results: dict[str, dict[str, Any]] | None,
    expected_statements: int,
    max_rss_bytes: int | None = None,
) -> str | None:
    if engine_results is None:
        return None
    record = engine_results.get(engine)
    if record is None:
        return "missing engine_result"
    if record.get("status") == "not_qualified":
        return _not_qualified_failure(engine, statements, record, max_rss_bytes)
    completed = int(record.get("completed", statements))
    status = record.get("status")
    if status != "match":
        return f"engine_result {status} ({completed}/{expected_statements} statements)"
    if completed < expected_statements:
        return f"incomplete ({completed}/{expected_statements} statements)"
    return None


def build_report(
    results: dict[str, dict[str, dict[str, Any]]],
    engine_results: dict[str, dict[str, Any]] | None = None,
    *,
    expected_statements: int = len(STATEMENTS),
    max_rss_bytes: int | None = None,
) -> dict[str, Any]:
    engines: dict[str, Any] = {}
    for engine, records in results.items():
        divergent = sorted(
            query for query, record in records.items() if record.get("dataframe_to_sql", {}).get("status") != "match"
        )
        classes: Counter[str] = Counter()
        classified: list[str] = []
        unclassified: list[str] = []
        for query, record in records.items():
            state = record.get("printed_classification", {}).get("state")
            if state == "classified":
                classified.append(query)
                classes.update(record["printed_classification"].get("classes", []))
            elif record.get("status") != "match":
                unclassified.append(query)
        required = {query: records.get(query) for query in sorted(REQUIRED_NONEMPTY)}
        engine_failure = _engine_failure(engine, len(records), engine_results, expected_statements, max_rss_bytes)
        declared = (engine_results or {}).get(engine, {})
        not_qualified = (
            {
                "required_bytes": declared["required_bytes"],
                "cap_bytes": max_rss_bytes,
                "measurement": declared["measurement"],
            }
            if declared.get("status") == "not_qualified" and engine_failure is None
            else None
        )
        engines[engine] = {
            "statements": len(records),
            "strict": sum(1 for record in records.values() if record.get("status") == "match"),
            "parity_matched": len(records) - len(divergent),
            "parity_divergent": divergent,
            "classified": sorted(classified),
            "classes": dict(sorted(classes.items())),
            "unclassified": sorted(unclassified),
            "required_compared": sum(1 for record in required.values() if record is not None),
            "required_empty": sorted(
                query for query, record in required.items() if record is not None and not record.get("sql_nonempty")
            ),
            "required_missing": sorted(query for query, record in required.items() if record is None),
            "failed": sorted(
                query for query, record in records.items() if record.get("gate", {}).get("status") != "pass"
            ),
            "engine_failure": engine_failure,
            "not_qualified": not_qualified,
        }
    failed = any(
        entry["failed"]
        or (entry["statements"] == 0 and entry["not_qualified"] is None)
        or entry["engine_failure"] is not None
        for entry in engines.values()
    ) or all(entry["not_qualified"] is not None for entry in engines.values())
    return {"engines": engines, "gate": "fail" if failed else "pass", "required": len(REQUIRED_NONEMPTY)}


def verify_report(
    report: dict[str, Any],
    directory: Path,
    private_dir: Path,
    results: dict[str, dict[str, dict[str, Any]]],
    answers_dir: Path | None = None,
) -> None:
    qualified = {
        engine: results[engine] for engine, entry in report["engines"].items() if entry["not_qualified"] is None
    }
    incomplete = {engine for engine in qualified if report["engines"][engine]["engine_failure"] is not None}
    try:
        failures = replay_failures(directory, private_dir, qualified, incomplete, answers_dir)
    except Exception as exc:
        report["replay_error"] = describe_error(exc)
        report["gate"] = "fail"
        return
    for engine, failed in failures.items():
        report["engines"][engine]["replay_failed"] = failed
        if failed:
            report["gate"] = "fail"


def _token(reason: str) -> str:
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", reason).lower()
    return re.sub(r"[^a-z]+", "_", words).strip("_") or "failure"


def failure_lines(report: dict[str, Any], results: dict[str, dict[str, dict[str, Any]]]) -> list[str]:
    if report["gate"] == "pass":
        return []
    lines: list[str] = []
    for engine, entry in report["engines"].items():
        if entry["engine_failure"] is not None:
            reason = entry["engine_failure"].partition("(")[0]
            lines.append(f"qualification {engine} engine {_token(reason)}")
        for query in entry["failed"]:
            reasons = results[engine][query].get("gate", {}).get("failures") or ["gate_failure"]
            lines.extend(f"qualification {engine} {query} {_token(reason)}" for reason in reasons)
        for query, failure in entry.get("replay_failed", {}).items():
            lines.append(f"qualification {engine} {query} {_token('replay_' + failure['reason'])}")
    if error := report.get("replay_error"):
        lines.append(f"qualification preflight engine {_token('replay_' + error['type'])}")
    return lines or ["qualification preflight engine gate_failure"]


def _describe(failure: dict[str, Any]) -> str:
    return " ".join([failure["reason"], *(f"{key}={value}" for key, value in failure.items() if key != "reason")])


def render(report: dict[str, Any]) -> str:
    lines = [
        f"## TPC-DS SF 1 qualification: {report['gate'].upper()}",
        "",
        "### DataFrame-to-SQL parity",
        "",
        "| Engine | Statements | Matched | Divergent |",
        "| --- | --- | --- | --- |",
    ]
    for engine, entry in report["engines"].items():
        divergent = ", ".join(entry["parity_divergent"]) or "none"
        lines.append(f"| {engine} | {entry['statements']} | {entry['parity_matched']} | {divergent} |")
    lines += [
        "",
        "### Printed-answer comparison",
        "",
        "| Engine | Strict | Classified | Unclassified | Classes |",
        "| --- | --- | --- | --- | --- |",
    ]
    for engine, entry in report["engines"].items():
        classes = ", ".join(f"{name} {count}" for name, count in entry["classes"].items()) or "none"
        unclassified = ", ".join(entry["unclassified"]) or "none"
        lines.append(f"| {engine} | {entry['strict']} | {len(entry['classified'])} | {unclassified} | {classes} |")
    lines += [
        "",
        f"### Nonempty coverage of the {report['required']} statements empty at SF 0.01",
        "",
        "| Engine | Compared | Empty | Missing |",
        "| --- | --- | --- | --- |",
    ]
    for engine, entry in report["engines"].items():
        empty = ", ".join(entry["required_empty"]) or "none"
        missing = ", ".join(entry["required_missing"]) or "none"
        lines.append(f"| {engine} | {entry['required_compared']} | {empty} | {missing} |")
    gate_failures: list[str] = []
    for engine, entry in report["engines"].items():
        parts: list[str] = []
        if entry.get("engine_failure"):
            parts.append(str(entry["engine_failure"]))
        if entry["failed"]:
            parts.append(", ".join(entry["failed"]))
        if entry.get("replay_failed"):
            replayed = ", ".join(f"{query} ({_describe(failure)})" for query, failure in entry["replay_failed"].items())
            parts.append(f"replay failed: {replayed}")
        if parts:
            gate_failures.append(f"- {engine}: {'; '.join(parts)}")
    not_qualified = [
        (engine, entry["not_qualified"]) for engine, entry in report["engines"].items() if entry["not_qualified"]
    ]
    if not_qualified:
        lines += ["", "### Not qualified on this runner", ""]
        for engine, floor in not_qualified:
            measurement = floor["measurement"]
            lines.append(
                f"- {engine}: needs at least {floor['required_bytes'] / 1024**3:.2f} GiB "
                f"({floor['required_bytes']} bytes, measured in run {measurement['run_id']} on {measurement['date']}); "
                f"this runner caps workers at {floor['cap_bytes'] / 1024**3:.2f} GiB"
            )
    lines += ["", "### Gate failures", ""]
    if "replay_error" in report:
        gate_failures.append(f"- replay did not run: {report['replay_error']}")
    lines += gate_failures or ["none"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("--answers-dir", type=Path)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    try:
        results = load_results(args.directory)
        report = build_report(
            results,
            load_engine_results(args.directory),
            max_rss_bytes=load_max_rss_bytes(args.directory),
        )
        verify_report(report, args.directory, args.private_dir, results, args.answers_dir)
    finally:
        discard_rows(args.private_dir)
    if args.json is not None:
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    sys.stdout.write(render(report))
    for line in failure_lines(report, results):
        sys.stderr.write(f"{line}\n")
    return int(report["gate"] != "pass")


if __name__ == "__main__":
    raise SystemExit(main())
