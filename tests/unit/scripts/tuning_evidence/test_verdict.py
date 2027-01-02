from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from scripts.tuning_evidence import verdict
from scripts.tuning_evidence.harness import ArmSpec, HarnessConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ORDER = "query_plan_optimize_join_order_limit"
BASELINE_LOG = {"max_memory_usage": "8589934592", "max_execution_time": "300.000", "join_use_nulls": "1"}


def execution(arm: str, query: str, phase: str, index: int, *, ok: bool = True, seconds: float = 1.0) -> dict[str, Any]:
    return {
        "arm": arm,
        "query": query,
        "phase": phase,
        "round": index,
        "accepted": True,
        "engine_query_id": f"{arm}-{query}-{phase}-{index}",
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
        "environment": {
            "git": {"commit": "c" * 40, "dirty": False},
            "host": {"node": "runner", "machine": "x86_64", "cpu_count": 4, "cpu_model": "Xeon", "memory_total_gb": 16},
        },
        "config": {
            "baseline": "N",
            "calibration_arm": "N2",
            "queries": list(queries),
            "seed": 42,
            "thresholds": asdict(verdict.stats.RuleThresholds()),
            "resamples": verdict.stats.DEFAULT_RESAMPLES,
            "confidence": verdict.stats.DEFAULT_CONFIDENCE,
        },
        "queries": list(queries),
        "query_sql_sha256": {arm: dict.fromkeys(queries, "same-sql") for arm in arms},
        "results": {"calibration": {"passed": True}},
        "arms": {
            arm: {
                "database": f"loaded_{arm}",
                "load_seconds": 20.0,
                "load_plus_settle_seconds": 21.0,
                "settle": {"settled": True},
                "pre_timing_settle": {"settled": True},
            }
            for arm in arms
        },
        "executions": executions,
        "evidence": {"blockers": []},
    }


def plan(**overrides: Any) -> dict[str, Any]:
    return {
        "plan": "Join\n",
        "type": "QueryFinish",
        "exception_code": None,
        "effective_settings": dict(verdict.CAPTURE_SESSION),
        "error": None,
        "skipped": None,
        "logged_settings": dict(BASELINE_LOG),
        **overrides,
    }


def capture_report(**overrides: Any) -> dict[str, Any]:
    answer = {"ok": True, "skipped": None, "rows": 5, "checksum": "same-answer", "logged_settings": dict(BASELINE_LOG)}
    answer.update({"type": "QueryFinish", "exception_code": None})
    executions = harness_payload(rounds=9)["executions"]
    for entry in executions:
        entry["log"] = {
            "query_id": entry["engine_query_id"],
            "type": "QueryFinish",
            "exception_code": None,
            "query": "SELECT 5",
            "settings": dict(BASELINE_LOG),
            "memory_usage_bytes": 2**30 if entry["phase"] == "timed" else 2**31,
        }
    report: dict[str, Any] = {
        "server_version": "26.8.46.6",
        "commit": "c" * 40,
        "query": "5",
        "settings": {ORDER: {"available": True, "value": "10", "changed": False}},
        "baseline": "N",
        "arms": {
            arm: {
                "database": f"loaded_{arm}",
                "plan": plan(algorithms=["ConcurrentHashJoin"]),
                "executions": [e for e in executions if e["arm"] == arm],
                "peak_memory_bytes": 2**30,
            }
            for arm in ("N", "N2")
        },
        "sweep": {
            "default": {**answer, "settings": {}, "effective_settings": dict(verdict.CAPTURE_SESSION)},
            "join_order_0": {
                **answer,
                "settings": {ORDER: 0},
                "effective_settings": {**verdict.CAPTURE_SESSION, ORDER: 0},
                "logged_settings": {**BASELINE_LOG, ORDER: "0"},
            },
            "join_order_16": {
                **answer,
                "settings": {ORDER: 16},
                "effective_settings": {**verdict.CAPTURE_SESSION, ORDER: 16},
                "logged_settings": {**BASELINE_LOG, ORDER: "16"},
            },
            "grace_hash_32": {"ok": False, "skipped": None, "settings": {}, "error": "Code: 241"},
        },
        "join_order_plans": {
            limit: plan(
                effective_settings={**verdict.CAPTURE_SESSION, ORDER: limit},
                logged_settings={**BASELINE_LOG, ORDER: limit},
            )
            for limit in ("10", "0", "16")
        },
    }
    report.update(overrides)
    return report


def test_missing_correctness_summary_cannot_hide_answer_mismatch():
    payload = harness_payload()
    payload["executions"][-1]["checksum"] = "wrong"
    assert "different answers" in verdict.check_harness(payload, queries=["5"], rounds=3, warmups=1)[0]


def test_contradictory_log_rejects_readback_for_sweep_and_plan():
    report = capture_report()
    report["sweep"]["join_order_0"]["logged_settings"][ORDER] = "10"
    report["join_order_plans"]["0"]["logged_settings"][ORDER] = "10"
    problems = verdict.check_capture(report, required_candidates=["join_order_0"], explain_join_order=True)
    assert len(problems) == 2 and all(ORDER in problem for problem in problems)


def test_a_complete_harness_run_passes() -> None:
    assert verdict.check_harness(harness_payload(rounds=9), queries=["5"], rounds=9, warmups=1) == []


def test_calibration_is_recomputed_from_paired_accepted_samples() -> None:
    payload = harness_payload(rounds=9)
    for entry in payload["executions"]:
        if entry["arm"] == "N2" and entry["phase"] == "timed":
            entry["elapsed_seconds"] = 1.1
    problems = verdict.check_harness(payload, queries=["5"], rounds=9, warmups=1)
    assert any("recomputed A/A calibration" in problem and "outside" in problem for problem in problems)
    payload["config"]["thresholds"]["aa_point_high"] = 1.25
    assert "incompatible in-run A/A calibration policy" in verdict.check_harness(
        payload, queries=["5"], rounds=9, warmups=1
    )


@pytest.mark.parametrize("field", ["configured", "recorded", "executions"])
def test_q5_comparison_rejects_mixed_workloads(field: str) -> None:
    payload = q5_payload("26.8.46.6")
    if field == "configured":
        payload["config"]["queries"].append("21")
    elif field == "recorded":
        payload["queries"].append("21")
    else:
        payload["executions"].append(execution("N", "21", "timed", 0))
    assert any("workload" in problem for problem in verdict._comparison_problems(payload, capture_report(), "5"))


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
    report["join_order_plans"] = {limit: plan(plan=None, skipped="setting unavailable") for limit in ("10", "0", "16")}
    assert verdict.check_capture(report, required_candidates=["join_order_0"], explain_join_order=True)
    report["settings"][ORDER] = {"available": False, "value": None, "changed": False}
    assert verdict.check_capture(report, required_candidates=["join_order_0"], explain_join_order=True) == []


def test_server_failure_overrules_client_success():
    report = capture_report()
    report["arms"]["N"]["executions"][0]["log"]["type"] = "ExceptionWhileProcessing"
    report["arms"]["N"]["plan"]["exception_code"] = 241
    report["sweep"]["default"]["exception_code"] = 241
    problems = verdict.check_capture(report, required_candidates=["default"], unset=["max_threads"])
    assert len(problems) == 3


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan"), None])
def test_invalid_timed_samples_block_comparison(seconds):
    payload = harness_payload()
    payload["executions"][1]["elapsed_seconds"] = seconds
    assert "invalid duration" in verdict.check_harness(payload, queries=["5"], rounds=3, warmups=1)[0]


def test_capture_must_cover_the_requested_query_and_every_accepted_execution():
    payload = harness_payload(rounds=9)
    report = capture_report(query="21")
    report["arms"]["N"]["executions"].pop()
    problems = verdict.match_capture(payload, report, "5")
    assert len(problems) == 2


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
    timed = report["arms"]["N"]["executions"][-1]
    timed["log"]["settings"].update(max_threads="2", max_memory_usage="1")
    problems = verdict.check_capture(report, expected=expect, unset=["max_threads"])
    assert any("max_threads" in p for p in problems)
    assert any("max_memory_usage" in p for p in problems)


@pytest.mark.parametrize("field,value", [("rows", 4), ("checksum", "wrong"), ("effective_settings", {ORDER: "10"})])
def test_sweep_requires_the_same_answer_and_effective_override(field, value):
    report = capture_report()
    report["sweep"]["join_order_16"][field] = value
    assert verdict.check_capture(report, required_candidates=["join_order_16"])


def test_sweep_and_explain_must_replay_observed_resource_limits():
    report = capture_report()
    for arm in report["arms"].values():
        for entry in arm["executions"]:
            entry["log"]["settings"]["max_memory_usage"] = "1073741824"
    problems = verdict.check_capture(report, required_candidates=["default"], explain_join_order=True)
    assert any("sweep candidate default" in problem and "max_memory_usage" in problem for problem in problems)
    assert any("EXPLAIN at join order limit" in problem and "max_memory_usage" in problem for problem in problems)
    for replay in [
        *(arm["plan"] for arm in report["arms"].values()),
        report["sweep"]["default"],
        *report["join_order_plans"].values(),
    ]:
        replay["effective_settings"]["max_memory_usage"] = 2**30
        replay["logged_settings"]["max_memory_usage"] = "1073741824"
    assert verdict.check_capture(report, required_candidates=["default"], explain_join_order=True) == []
    del report["sweep"]["default"]["logged_settings"]["max_memory_usage"]
    assert any("max_memory_usage" in p for p in verdict.check_sweep(report, ["default"]))


def test_predicate_override_is_not_a_corrected_baseline_setting():
    report = capture_report()
    setting = verdict.PREDICATE_SETTING
    for arm in report["arms"].values():
        for entry in arm["executions"]:
            entry["log"]["settings"][setting] = "1"
        arm["plan"]["effective_settings"][setting] = 1
        arm["plan"]["logged_settings"][setting] = "1"
    assert any(setting in problem for problem in verdict.check_capture(report))
    payload = q5_payload("26.8.46.6")
    for arm in payload["arms"].values():
        arm["session_settings"][setting] = "1"
    assert verdict._historical_predicate_override(payload, "c" * 40) == {}
    historical = verdict._historical_predicate_override(payload, "d" * 40)
    assert verdict.check_capture(report, historical_predicate=historical) == []
    payload["arms"]["N"]["session_settings"]["join_default_strictness"] = "ANY"
    assert any("join_default_strictness" in p for p in verdict._comparison_problems(payload, capture_report(), "5"))


def test_explain_requires_verified_limit():
    report = capture_report()
    report["join_order_plans"]["0"]["effective_settings"] = {ORDER: "10"}
    assert verdict.check_capture(report, explain_join_order=True)


def power_rows(*queries: str) -> list[dict[str, Any]]:
    return [
        {
            "id": query,
            "iter": iteration,
            "run_type": "measurement" if iteration else "warmup",
            "test_type": "power",
            "status": "SUCCESS",
            "ms": 1.0,
        }
        for iteration in range(4)
        for query in queries
    ]


def write_power_bundle(
    path: Path, platform: str, benchmark: str, rows: list[dict[str, Any]], *, scale: float = 1.0
) -> None:
    measured = sum(row["run_type"] == "measurement" for row in rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    bundle = {
        "summary": {"queries": {"failed": 0, "total": measured, "passed": measured}},
        "benchmark": {"id": benchmark, "scale_factor": scale},
        "platform": {"name": platform},
        "queries": rows,
    }
    path.write_text(json.dumps(bundle), encoding="utf-8")


def write_cell(directory: Path, cell: str, *, queries: list[dict[str, Any]] | None = None, **overrides: Any) -> Path:
    platform, benchmark = cell.split(":")
    stem = f"{platform}-{benchmark}"
    result = directory / f"{stem}-results" / "result.json"
    write_power_bundle(
        result,
        f"ClickHouse {platform.removeprefix('clickhouse-').title()}",
        benchmark,
        power_rows(*(str(i) for i in range(1, 23))) if queries is None else queries,
    )
    record = {
        "platform": platform,
        "benchmark": benchmark,
        "scale": 1.0,
        "status": "passed",
        "exit_code": 0,
        "elapsed_s": 12.5,
        "result_path": result.relative_to(directory).as_posix(),
        **overrides,
    }
    noise = "make: Entering\n{not json\n"
    (directory / f"{stem}.out").write_text(noise + json.dumps(record, indent=2) + "\ndone\n", encoding="utf-8")
    return result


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


@pytest.mark.parametrize("workload", ["datavault", "tpch"])
def test_uat_requires_all_queries_in_each_measured_iteration(tmp_path: Path, workload: str) -> None:
    cell = f"clickhouse-server:{workload}"
    queries = power_rows(*(str(i) for i in range(1, 23)))
    write_cell(tmp_path, cell, queries=queries)
    assert verdict.check_uat_cell(tmp_path, cell)[1] == []

    incomplete = [row for row in queries if row["iter"] != 2 or row["id"] != "17"]
    write_cell(tmp_path, cell, queries=incomplete)
    row, problems = verdict.check_uat_cell(tmp_path, cell)
    assert row["status"] == "invalid"
    assert problems == [f"{cell}: measurement iteration 2 missing queries: 17"]

    write_cell(tmp_path, cell, queries=[row for row in queries if row["run_type"] == "warmup"])
    assert len(verdict.check_uat_cell(tmp_path, cell)[1]) == 3


@pytest.mark.parametrize("platform", ["clickhouse-local", "clickhouse-server"])
def test_uat_havoc_uses_all_variant_ids_except_documented_clickhouse_exclusions(tmp_path: Path, platform: str) -> None:
    from benchbox.sql_compat.rules.execution_filter import clickhouse_tpchavoc as rules

    skips = (
        rules.CLICKHOUSE_TPCHAVOC_SKIPS if platform == "clickhouse-local" else rules.CLICKHOUSE_SERVER_TPCHAVOC_SKIPS
    )
    cell = f"{platform}:tpchavoc"
    queries = {f"{n}_v{v}" for n in range(1, 23) for v in range(1, 11)} - skips.keys()
    write_cell(tmp_path, cell, queries=power_rows(*sorted(queries)))
    assert verdict.check_uat_cell(tmp_path, cell)[1] == []

    write_cell(tmp_path, cell, queries=power_rows(*sorted(queries - {"5_v8"})))
    problems = verdict.check_uat_cell(tmp_path, cell)[1]
    assert len(problems) == 4 and all("missing queries: 5_v8" in problem for problem in problems)


def test_uat_replays_after_artifact_move_and_rejects_unretained_paths(tmp_path: Path) -> None:
    cell = "clickhouse-server:tpch"
    original = tmp_path / "original"
    result = write_cell(original, cell)
    moved = original.rename(tmp_path / "replay")
    assert not result.exists()
    assert verdict.check_uat_cell(moved, cell)[1] == []

    external = tmp_path / "outside.json"
    bundle = moved / result.relative_to(original)
    external.write_bytes(bundle.read_bytes())
    for path in (str(external), f"{bundle.parent.name}/../../outside.json", "../outside.json"):
        write_cell(moved, cell, result_path=path)
        assert "matching retained result bundle" in verdict.check_uat_cell(moved, cell)[1][0]

    write_cell(moved, cell)
    bundle.unlink()
    bundle.symlink_to(external)
    assert "matching retained result bundle" in verdict.check_uat_cell(moved, cell)[1][0]


def test_successful_queries_cannot_mask_validation_failure_or_missing_warmup(tmp_path: Path):
    cell = "clickhouse-server:tpch"
    path = write_cell(tmp_path, cell)
    bundle = verdict.load_json(path)
    bundle["summary"]["validation"] = {"status": " PARTIAL "}
    path.write_text(json.dumps(bundle), encoding="utf-8")
    assert verdict.check_uat_cell(tmp_path, cell)[0]["status"] == "invalid"
    rows = bundle["queries"][1:]
    rows[0]["row_count_validation"] = {"status": "FAILED"}
    write_cell(tmp_path, cell, queries=rows)
    problems = verdict.check_uat_cell(tmp_path, cell)[1]
    assert any("missing queries: 1" in p for p in problems)
    assert any("failed row-count validation" in p for p in problems)


def test_uat_rejects_a_bundle_for_the_wrong_scale(tmp_path: Path) -> None:
    cell = "clickhouse-server:tpch"
    result = write_cell(tmp_path, cell)
    write_power_bundle(result, "ClickHouse (Server)", "tpch", power_rows("1"), scale=0.1)
    assert "matching retained result bundle" in verdict.check_uat_cell(tmp_path, cell)[1][0]


@pytest.mark.parametrize("platform_name", ["ClickHouse Local", "ClickHouse (Local)"])
def test_chdb_evidence_needs_the_query_record_peak_rss_and_version(tmp_path: Path, platform_name: str) -> None:
    results = tmp_path / "results"
    rows = power_rows("5_v8")
    write_power_bundle(results / "run.json", platform_name, "tpchavoc", rows)
    log = tmp_path / "run.log"
    log.write_text("output\nresult_json run.json\nmax_rss_kib 123456\n", encoding="utf-8")
    version = tmp_path / "chdb-version.txt"
    version.write_text("4.5.0\n", encoding="utf-8")
    assert verdict.check_chdb(results, log, version, "5_v8") == []

    rows[2]["status"] = "FAILED"
    write_power_bundle(results / "run.json", platform_name, "tpchavoc", rows)
    log.write_text("result_json run.json\n", encoding="utf-8")
    version.write_text("", encoding="utf-8")
    assert verdict.check_chdb(results, log, version, "5_v8") == [
        "chDB: query 5_v8 status FAILED in measurement iteration 2",
        "chDB: no peak RSS line in run.log",
        "chDB: no chDB version was recorded",
    ]


def test_chdb_uses_only_the_invocation_bundle_and_rejects_duplicate_iterations(tmp_path: Path) -> None:
    results = tmp_path / "results"
    warm, first, second, third = power_rows("5_v8")
    run = results / "run.json"
    write_power_bundle(results / "unrelated.json", "ClickHouse (Local)", "tpchavoc", [first, second, third])
    write_power_bundle(run, "ClickHouse (Local)", "tpchavoc", [warm])
    log = tmp_path / "run.log"
    log.write_text("result_json run.json\nmax_rss_kib 123456\n", encoding="utf-8")
    version = tmp_path / "chdb-version.txt"
    version.write_text("4.5.0\n", encoding="utf-8")
    assert len(verdict.check_chdb(results, log, version, "5_v8")) == 3

    write_power_bundle(run, "ClickHouse (Server)", "tpchavoc", [warm, first, second, third])
    assert any("no query records" in p for p in verdict.check_chdb(results, log, version, "5_v8"))
    write_power_bundle(run, "ClickHouse (Local)", "tpchavoc", [warm, first, second, second])
    assert verdict.check_chdb(results, log, version, "5_v8") == [
        "chDB: duplicate query 5_v8 in measurement iteration 2",
        "chDB: measurement iteration 3 missing queries: 5_v8",
    ]


def q5_payload(version: str) -> dict:
    arms = (ArmSpec("N"), ArmSpec("N2"))
    config = HarnessConfig("clickhouse-server", "datavault", 1, arms, "N", calibration_arm="N2", queries=("5",))
    payload = harness_payload(rounds=9)
    payload["config"] = {**asdict(config), "queries": ["5"], "cache_policy": "warm"}
    for arm in arms:
        payload["arms"][arm.name].update(
            spec=asdict(arm),
            engine_version=version,
            session_settings={ORDER: "10", "join_default_strictness": "ALL", "join_use_nulls": "1"},
            table_rows={"hub_customer": 5},
            load_input_sha256={"hub_customer": ["a" * 64]},
        )
    return payload


def test_reused_execution_id_cannot_substitute_for_calibration():
    payload = q5_payload("26.8.46.6")
    report = capture_report()
    first = payload["executions"][0]["engine_query_id"]
    payload["executions"][-1]["engine_query_id"] = first
    entry = report["arms"]["N2"]["executions"][-1]
    entry["engine_query_id"] = entry["log"]["query_id"] = first
    assert any("reused" in p for p in verdict.match_capture(payload, report, "5"))


@pytest.mark.parametrize("setting", ["join_algorithm", ORDER, "max_bytes_before_external_sort", "use_query_cache"])
def test_timed_overrides_rejected_even_when_both_arms_match(setting):
    report = capture_report()
    for arm in report["arms"].values():
        for entry in arm["executions"]:
            entry["log"]["settings"][setting] = 1
    assert any(setting in problem for problem in verdict.check_capture(report))


def test_warmup_id_cannot_substitute_for_timed_sample():
    payload = harness_payload(rounds=9)
    first, second = payload["executions"][:2]
    first["engine_query_id"], second["engine_query_id"] = second["engine_query_id"], first["engine_query_id"]
    assert verdict.match_capture(payload, capture_report(), "5")


def test_mismatched_run_context_cannot_support_a_comparison():
    payload = q5_payload("26.8.46.6")
    payload["config"]["seed"] = 1
    payload["arms"]["N2"]["session_settings"][ORDER] = "16"
    problems = verdict._comparison_problems(payload, capture_report(), "5")
    assert any("seed" in p for p in problems)
    assert any("join-order limit" in p for p in problems)


def test_q5_comparison_requires_identical_data_and_rows(tmp_path: Path) -> None:
    runs = {}
    for label, version in (("old", "25.8.33.6"), ("current", "26.8.46.6"), ("new", "26.10.30.10")):
        directory = tmp_path / label
        (directory / "harness").mkdir(parents=True)
        (directory / "capture").mkdir()
        (directory / "env").mkdir()
        memory = 12 * 2**30
        (directory / "env" / "docker-host-config.json").write_text(
            json.dumps({"Memory": memory, "MemorySwap": memory}), encoding="utf-8"
        )
        (directory / "env" / "guest-memory-max-start.txt").write_text(str(memory), encoding="utf-8")
        image_id = "sha256:" + "a" * 64
        (directory / "env" / "docker-container-image-id.txt").write_text(image_id, encoding="utf-8")
        (directory / "env" / "ch-version.txt").write_text(version, encoding="utf-8")
        (directory / "env" / "docker-image.json").write_text(
            json.dumps({"id": image_id, "repo_digests": [verdict.Q5_PINS[version]]}), encoding="utf-8"
        )
        (directory / "harness" / "harness.json").write_text(json.dumps(q5_payload(version)), encoding="utf-8")
        report = capture_report(server_version=version)
        (directory / "capture" / "capture.json").write_text(json.dumps(report), encoding="utf-8")
        runs[label] = directory
    summary, problems = verdict.compare_runs(runs, "5", "N")
    assert problems == []
    assert summary["old"]["query_seconds"]["median"] == 1.0
    assert summary["old"]["load_over_query_median"] == 20.0
    assert summary["old"]["peak_memory_bytes"] == 2**30
    assert "25.8.33.6" in verdict.render_comparison(summary, "5")
    without_current = {label: runs[label] for label in ("old", "new")}
    assert any("every pinned server version" in p for p in verdict.compare_runs(without_current, "5", "N")[1])
    output = tmp_path / "comparison"
    run_args = [part for label, directory in runs.items() for part in ("--run", f"{label}={directory}")]
    args = ["compare", *run_args, "--out", str(output)]
    assert verdict.main([*args, "--prior-step-failed"]) != 0
    assert verdict.load_json(output / "comparison.json")["verified"] is False

    assert verdict.compare_runs(runs, "5", "T")[1]
    image_path = runs["new"] / "env" / "docker-image.json"
    identity = image_path.read_text(encoding="utf-8")
    wrong = json.loads(identity)
    wrong["repo_digests"] = [verdict.Q5_PINS["25.8.33.6"]]
    image_path.write_text(json.dumps(wrong), encoding="utf-8")
    assert any("image identity" in p for p in verdict.compare_runs(runs, "5", "N")[1])
    image_path.write_text(identity, encoding="utf-8")
    capture = runs["new"] / "capture" / "capture.json"
    mismatched = verdict.load_json(capture)
    mismatched["arms"]["N2"]["executions"][1]["log"]["query"] = "SELECT 6"
    capture.write_text(json.dumps(mismatched), encoding="utf-8")
    assert any("executed SQL" in p for p in verdict.compare_runs(runs, "5", "N")[1])
    mismatched = json.loads(json.dumps(report))
    mismatched["arms"]["N"]["peak_memory_bytes"] = "not a number"
    capture.write_text(json.dumps(mismatched), encoding="utf-8")
    summary, problems = verdict.compare_runs(runs, "5", "N")
    assert not problems and summary["new"]["peak_memory_bytes"] == 2**30
    mismatched["arms"]["N"]["executions"][1]["log"]["memory_usage_bytes"] = "1048576"
    capture.write_text(json.dumps(mismatched), encoding="utf-8")
    assert any("terminal memory" in p for p in verdict.compare_runs(runs, "5", "N")[1])
    capture.write_text(json.dumps(report), encoding="utf-8")

    harness = runs["new"] / "harness" / "harness.json"
    original = harness.read_text(encoding="utf-8")
    for section, key, value, expected in (
        ("git", "dirty", True, "clean source"),
        ("git", "commit", "d" * 40, "clean source"),
        ("host", "node", "other-runner", "same recorded host"),
    ):
        invalid = json.loads(original)
        invalid["environment"][section][key] = value
        harness.write_text(json.dumps(invalid), encoding="utf-8")
        assert any(expected in p for p in verdict.compare_runs(runs, "5", "N")[1])
    for key in ("settle", "pre_timing_settle"):
        incomplete = json.loads(original)
        incomplete["arms"]["N"][key]["settled"] = False
        harness.write_text(json.dumps(incomplete), encoding="utf-8")
        assert any("not settled" in p for p in verdict.compare_runs(runs, "5", "N")[1])
    incomplete = json.loads(original)
    incomplete["executions"][1]["checksum"] = None
    harness.write_text(json.dumps(incomplete), encoding="utf-8")
    assert any("no answer digest" in p for p in verdict.compare_runs(runs, "5", "N")[1])
    invalid = json.loads(original)
    invalid["results"]["calibration"]["passed"] = False
    invalid["query_sql_sha256"]["N"]["5"] = "different"
    harness.write_text(json.dumps(invalid), encoding="utf-8")
    problems = verdict.compare_runs(runs, "5", "N")[1]
    assert any("calibration" in p for p in problems)
    assert any("identical query SQL" in p for p in problems)
    memory_file = runs["old"] / "env" / "guest-memory-max-start.txt"
    memory_file.write_text("max", encoding="utf-8")
    assert any("12 GiB" in p for p in verdict.compare_runs(runs, "5", "N")[1])
    memory_file.write_text(str(12 * 2**30), encoding="utf-8")
    harness.write_text(original, encoding="utf-8")

    invalid = json.loads(original)
    invalid["arms"]["N2"]["load_input_sha256"]["hub_customer"] = ["b" * 64]
    harness.write_text(json.dumps(invalid), encoding="utf-8")
    _, problems = verdict.compare_runs(runs, "5", "N")
    assert problems and "identical data" in problems[0]
    assert verdict.main(args) != 0
    receipt = verdict.load_json(output / "comparison.json")
    assert receipt["verified"] is False and receipt["problems"] == problems
    stale = output / "comparison.json"
    stale.write_text('{"verified": true}', encoding="utf-8")
    assert verdict.main(["compare", "--run", f"missing={tmp_path}", "--out", str(output)]) != 0
    assert verdict.load_json(stale)["verified"] is False

    changed = q5_payload("26.8.46.6")
    for record in changed["executions"]:
        record["checksum"] = "different-answer"
    (runs["new"] / "harness" / "harness.json").write_text(json.dumps(changed), encoding="utf-8")
    _, problems = verdict.compare_runs(runs, "5", "N")
    assert any("identical verified Q5 answers" in problem for problem in problems)
