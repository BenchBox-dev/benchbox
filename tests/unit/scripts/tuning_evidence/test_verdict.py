from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.tuning_evidence import verdict

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ORDER = "query_plan_optimize_join_order_limit"


def execution(arm: str, query: str, phase: str, index: int, *, ok: bool = True, seconds: float = 1.0) -> dict[str, Any]:
    return {
        "arm": arm,
        "query": query,
        "phase": phase,
        "round": index,
        "accepted": True,
        "ok": ok,
        "rows": 5 if ok else None,
        "checksum": "same-answer" if ok else None,
        "error": None if ok else "Code: 241 memory limit exceeded",
        "elapsed_seconds": seconds,
    }


def harness_payload(*, rounds: int = 3, arms: tuple[str, ...] = ("N", "N2"), queries: tuple[str, ...] = ("5",)) -> dict:
    executions = [
        execution(arm, query, phase, index)
        for arm in arms
        for query in queries
        for phase, count in (("warmup", 1), ("timed", rounds))
        for index in range(count)
    ]
    return {
        "status": "completed",
        "arms": {arm: {"load_seconds": 20.0, "load_plus_settle_seconds": 21.0} for arm in arms},
        "executions": executions,
        "evidence": {"blockers": []},
    }


def plan(**overrides: Any) -> dict[str, Any]:
    return {
        "plan": "Join\n",
        "error": None,
        "skipped": None,
        "logged_settings": {"max_memory_usage": "8589934592"},
        **overrides,
    }


def capture_report(**overrides: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "server_version": "26.8.46.6",
        "settings": {ORDER: {"available": True, "value": "10", "changed": False}},
        "arms": {
            "N": {
                "plan": {"plan": "Join\n", "algorithms": ["ConcurrentHashJoin"], "error": None, "logged_settings": {}},
                "logged_settings": {"max_memory_usage": "8589934592", "max_execution_time": "300"},
                "peak_memory_bytes": 2**30,
            }
        },
        "sweep": {
            "default": {"ok": True, "skipped": None, "settings": {}, "logged_settings": {}},
            "join_order_0": {"ok": True, "skipped": None, "settings": {ORDER: 0}, "logged_settings": {}},
            "grace_hash_32": {"ok": False, "skipped": None, "settings": {}, "error": "Code: 241"},
        },
        "join_order_plans": {"10": plan(), "0": plan()},
    }
    report.update(overrides)
    return report


def test_a_complete_harness_run_passes() -> None:
    assert verdict.check_harness(harness_payload(), queries=["5"], rounds=3, warmups=1) == []


def test_failed_and_missing_required_query_records_fail_the_harness_verdict() -> None:
    payload = harness_payload()
    payload["executions"][2]["ok"] = False
    payload["executions"][2]["error"] = "Code: 241 memory limit exceeded"
    problems = verdict.check_harness(payload, queries=["5"], rounds=3, warmups=1)
    assert any("failed: Code: 241" in problem for problem in problems)

    payload = harness_payload()
    payload["executions"] = [e for e in payload["executions"] if e["arm"] != "N2"]
    problems = verdict.check_harness(payload, queries=["5"], rounds=3, warmups=1)
    assert any("arm N2 Q5 timed: 0 accepted records" in problem for problem in problems)
    assert verdict.check_harness(harness_payload(), queries=["21"], rounds=3, warmups=1)


def test_an_aborted_run_or_an_oom_blocker_fails_the_harness_verdict() -> None:
    payload = harness_payload() | {"status": "aborted", "abort_reason": "host load"}
    payload["evidence"] = {"blockers": ["the container recorded 1 OOM kills during the run"]}
    problems = verdict.check_harness(payload, queries=["5"], rounds=3, warmups=1)
    assert len(problems) == 2


def test_harness_rejects_sql_and_answer_mismatches() -> None:
    payload = harness_payload()
    payload["results"] = {"sql_differs": True, "correctness": {"mismatched_queries": {"N2": ["5"]}}}
    problems = verdict.check_harness(payload, queries=["5"], rounds=3, warmups=1)
    assert any("equivalent SQL" in problem for problem in problems)
    assert any("N2: answer mismatch" in problem for problem in problems)


def test_exploratory_sweep_failures_are_allowed_but_required_ones_fail() -> None:
    report = capture_report()
    assert verdict.check_capture(report, required_candidates=["default", "join_order_0"], explain_join_order=True) == []
    problems = verdict.check_capture(report, required_candidates=["grace_hash_32"])
    assert problems and "grace_hash_32 failed" in problems[0]
    assert verdict.check_capture(report, required_candidates=["hash"]) == ["sweep candidate hash has no record"]


def test_a_skip_is_accepted_only_when_the_setting_is_absent_on_the_server() -> None:
    skipped = {"ok": None, "skipped": "setting unavailable", "settings": {ORDER: 0}}
    report = capture_report()
    report["sweep"]["join_order_0"] = skipped
    report["join_order_plans"] = {"10": plan(plan=None, skipped="x"), "0": plan(plan=None, skipped="x")}
    assert verdict.check_capture(report, required_candidates=["join_order_0"], explain_join_order=True)
    report["settings"][ORDER] = {"available": False, "value": None, "changed": False}
    assert verdict.check_capture(report, required_candidates=["join_order_0"], explain_join_order=True) == []


def test_explain_errors_fail_the_capture_verdict() -> None:
    report = capture_report()
    report["join_order_plans"]["0"] = plan(plan=None, error="Code: 36 bad plan")
    report["arms"]["N"]["plan"] = {"algorithms": [], "error": "Code: 1 broken", "logged_settings": None}
    problems = verdict.check_capture(report, explain_join_order=True)
    assert any("limit 0 failed" in problem for problem in problems)
    assert any("arm N: EXPLAIN failed" in problem for problem in problems)


def test_logged_client_settings_must_match_the_expected_vendor_defaults() -> None:
    report = capture_report()
    expect = {"max_memory_usage": "8589934592", "max_execution_time": "300"}
    assert verdict.check_capture(report, expected=expect, unset=["max_threads"]) == []
    report["arms"]["N"]["logged_settings"]["max_threads"] = "2"
    report["arms"]["N"]["logged_settings"]["max_memory_usage"] = "1"
    problems = verdict.check_capture(report, expected=expect, unset=["max_threads"])
    assert len(problems) == 2


def write_cell(directory: Path, cell: str, **overrides: Any) -> None:
    record = {"platform": "p", "benchmark": "b", "scale": 1.0, "status": "passed", "exit_code": 0, "elapsed_s": 12.5}
    result = directory / "result.json"
    result.write_text(json.dumps({"queries": [{"id": "1", "status": "SUCCESS"}]}), encoding="utf-8")
    record.update(result_path=str(result), **overrides)
    platform, benchmark = cell.split(":")
    record.update({"platform": platform, "benchmark": benchmark} | overrides)
    noise = "make: Entering\n{not json\n"
    (directory / f"{platform}-{benchmark}.out").write_text(noise + json.dumps(record, indent=2) + "\ndone\n")


def test_uat_cells_are_judged_from_their_records_and_summarised(tmp_path: Path) -> None:
    write_cell(tmp_path, "clickhouse-server:tpch")
    write_cell(tmp_path, "clickhouse-local:tpch", status="failed", exit_code=1)
    rows, problems = [], []
    for cell in ("clickhouse-server:tpch", "clickhouse-local:tpch", "clickhouse-local:tpchavoc"):
        row, cell_problems = verdict.check_uat_cell(tmp_path, cell)
        rows.append(row)
        problems += cell_problems
    assert [row["status"] for row in rows] == ["passed", "failed", "missing"]
    assert len(problems) == 2 and "clickhouse-local:tpchavoc: no output file" in problems[1]
    table = verdict.render_uat_summary(rows)
    assert "| clickhouse-server | tpch | passed | 12.5 |" in table
    assert "| clickhouse-local | tpchavoc | missing |  |" in table


def test_a_passed_uat_cell_without_query_records_fails(tmp_path: Path) -> None:
    write_cell(tmp_path, "clickhouse-server:tpch")
    (tmp_path / "result.json").write_text(json.dumps({"queries": []}), encoding="utf-8")
    _, problems = verdict.check_uat_cell(tmp_path, "clickhouse-server:tpch")
    assert problems and "no query records" in problems[0]


def test_chdb_evidence_needs_the_query_record_peak_rss_and_version(tmp_path: Path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    (results / "run.json").write_text(json.dumps({"queries": [{"id": "5_v8", "status": "SUCCESS"}]}), encoding="utf-8")
    log = tmp_path / "run.log"
    log.write_text("output\nmax_rss_kib 123456\n", encoding="utf-8")
    version = tmp_path / "chdb-version.txt"
    version.write_text("4.5.0\n", encoding="utf-8")
    assert verdict.check_chdb(results, log, version, "5_v8") == []

    (results / "run.json").write_text(json.dumps({"queries": [{"id": "5_v8", "status": "FAILED"}]}), encoding="utf-8")
    log.write_text("output\n", encoding="utf-8")
    version.write_text("", encoding="utf-8")
    assert len(verdict.check_chdb(results, log, version, "5_v8")) == 3


def test_q5_comparison_requires_identical_data_and_rows(tmp_path: Path) -> None:
    runs = {}
    for label, version, manifest in (("old", "25.8.33.6", "a"), ("new", "26.8.46.6", "a")):
        directory = tmp_path / label
        (directory / "harness").mkdir(parents=True)
        (directory / "capture").mkdir()
        (directory / "harness" / "harness.json").write_text(json.dumps(harness_payload()), encoding="utf-8")
        report = capture_report(server_version=version)
        (directory / "capture" / "capture.json").write_text(json.dumps(report), encoding="utf-8")
        (directory / "data-manifest.txt").write_text(manifest, encoding="utf-8")
        runs[label] = directory
    summary, problems = verdict.compare_runs(runs, "5", "N")
    assert problems == []
    assert summary["old"]["query_seconds"]["median"] == 1.0
    assert summary["old"]["load_over_query_median"] == 20.0
    assert "25.8.33.6" in verdict.render_comparison(summary, "5")

    (runs["new"] / "data-manifest.txt").write_text("b", encoding="utf-8")
    _, problems = verdict.compare_runs(runs, "5", "N")
    assert problems and "identical data" in problems[0]

    changed = harness_payload()
    for record in changed["executions"]:
        record["checksum"] = "different-answer"
    (runs["new"] / "harness" / "harness.json").write_text(json.dumps(changed), encoding="utf-8")
    _, problems = verdict.compare_runs(runs, "5", "N")
    assert any("identical verified Q5 answers" in problem for problem in problems)
