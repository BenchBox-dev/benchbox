from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.results.submit_classification import SubmitTerminalState, classify_result_path
from tests.uat.phases import validate

pytestmark = pytest.mark.medium


def _minimal_bundle(
    *,
    platform: str = "duckdb",
    benchmark: str = "tpch",
    compliance_class: str | None = None,
    scale_factor: float = 1.0,
) -> dict:
    benchmark_payload = {"id": benchmark, "scale_factor": scale_factor}
    if compliance_class is not None:
        benchmark_payload["compliance_class"] = compliance_class
    return {
        "version": "2.2",
        "run": {
            "id": "uat-validate-test",
            "timestamp": "2026-05-21T00:00:00Z",
            "total_duration_ms": 100.0,
        },
        "benchmark": benchmark_payload,
        "platform": {"name": platform},
        "summary": {"validation": "passed", "queries": {"total": 22, "passed": 22, "failed": 0}},
        "phases": {"validation": {"status": "PASSED"}, "power_test": {"status": "COMPLETED"}},
        "queries": [
            {
                "id": f"Q{i}",
                "ms": 1.0,
                "rows": 5,
                "row_count_validation": {"status": "PASSED", "expected": 5, "actual": 5},
            }
            for i in range(1, 23)
        ],
    }


def _write_bundle(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_tsv(path: Path, statuses: list[str]) -> None:
    lines = [validate.TSV_HEADER]
    for i, status in enumerate(statuses):
        lines.append(f"duckdb\ttpch\t0.01\t/tmp/r{i}.json\t{status}\t0\t0\t")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _without_phases(data: dict) -> None:
    del data["phases"]


def _null_phases(data: dict) -> None:
    data["phases"] = None


def _untimed(data: dict) -> None:
    data["phases"] = {"validation": {"status": "PASSED"}}
    data["queries"] = []


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [(_without_phases, "undetermined"), (_null_phases, "undetermined"), (_untimed, "no_timed_phase")],
)
def test_run_validate_counts_bundles_the_cli_treats_as_schema_violations_as_errors(
    tmp_path: Path, mutate, reason: str
) -> None:
    data = _minimal_bundle()
    data["version"] = "2.4"
    mutate(data)
    path = _write_bundle(tmp_path / "result.json", data)
    clean = _write_bundle(tmp_path / "clean.json", _minimal_bundle())

    result = validate.run_validate([path, clean], output_tsv=tmp_path / "rollup.tsv", floor=0.80)

    assert classify_result_path(path) is SubmitTerminalState.schema_violation
    assert result.refused_count == 0
    assert result.error_count == 1
    assert result.clean_rate == 0.5
    assert result.exit_code() == 1
    row = next(
        line for line in result.rollup_tsv_path.read_text(encoding="utf-8").splitlines() if "result.json" in line
    )
    assert row.split("\t")[4] == "error"
    assert row.split("\t")[7] == f"compliance_class={reason}"


def test_run_validate_writes_rollup_and_computes_counts_without_subprocess(tmp_path: Path):
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    _write_bundle(results_dir / "clean.json", _minimal_bundle())
    _write_bundle(results_dir / "warning.json", _minimal_bundle(platform="MysteryDB"))
    _write_bundle(results_dir / "error.json", {"version": "2.0"})
    _write_bundle(
        results_dir / "refused.json",
        _minimal_bundle(benchmark="tpcds", scale_factor=0.01),
    )

    out = validate.run_validate(results_dir, output_tsv=tmp_path / "rollup.tsv", floor=0.80)

    assert out.clean_count == 1
    assert out.warning_count == 1
    assert out.error_count == 1
    assert out.refused_count == 1
    assert out.total == 4
    assert out.clean_rate == pytest.approx(1 / 3)
    assert out.floor_breached is True
    assert out.exit_code() == 1

    text = out.rollup_tsv_path.read_text(encoding="utf-8")
    assert "clean.json\tclean\t0\t0" in text
    assert "warning.json\twarning_only\t0\t1" in text
    warning_row = next(
        line for line in text.splitlines() if line.startswith("MysteryDB\ttpch\t1.0\t") and "warning.json" in line
    )
    assert warning_row.split("\t")[7] != ""
    assert "error.json\terror\t" in text
    assert "refused.json\trefused-by-cli\t0\t0\tcompliance_class=unofficial_subscale" in text
    assert "# overall: total=4 submittable=3 clean=1" in text
    assert "# platform=duckdb: total=2 submittable=1 clean=1 advisory_only=0 validator_clean_rate=100.0%" in text
    assert "# platform=MysteryDB: total=1 submittable=1 clean=0 advisory_only=0 validator_clean_rate=0.0%" in text
    assert "# benchmark=tpch: total=2 submittable=2 clean=1 advisory_only=0 validator_clean_rate=50.0%" in text
    assert "# benchmark=tpcds: total=1 submittable=0 clean=0 advisory_only=0 validator_clean_rate=n/a" in text


def _havoc_result(platform="DuckDB", missing="5_v1"):
    from benchbox.validation.bundle import TPCHAVOC_CANONICAL_VARIANTS

    variants = sorted(TPCHAVOC_CANONICAL_VARIANTS - {missing})
    data = _minimal_bundle(platform=platform, benchmark="tpchavoc")
    data["run"].update(query_subset=variants, iterations=3)
    data["queries"] = [
        {
            **data["queries"][0],
            "id": variant,
            "status": "SUCCESS",
            "test_type": "power",
            "iter": iteration,
            "run_type": "measurement" if iteration else "warmup",
        }
        for iteration in range(4)
        for variant in variants
    ]
    data["phases"]["power_test"]["query_count"] = 876
    data["summary"]["queries"] = {"total": 657, "passed": 657, "failed": 0}
    return data


@pytest.mark.parametrize(
    ("platform", "missing", "with_subset", "release_gate", "passes"),
    [
        ("DuckDB", "5_v1", True, True, True),
        ("DuckDB", "5_v1", False, True, False),
        ("DuckDB", "5_v1", True, False, False),
        ("DuckDB", "5_v1", False, False, False),
        ("DuckDB", "5_v2", True, True, False),
        ("SQLite", "5_v1", True, True, False),
    ],
)
def test_tpchavoc_spill_exception_is_release_only(tmp_path, platform, missing, with_subset, release_gate, passes):
    data = _havoc_result(platform, missing)
    if not with_subset:
        del data["run"]["query_subset"]
    source = _write_bundle(tmp_path / "result.json", data)

    result = validate._validate_publishable_form(source, release_gate_runtime_envelopes=release_gate)[0]
    if passes:
        assert not result.errors
    elif release_gate and platform == "DuckDB":
        assert any("219 variants excluding 5_v1" in error for error in result.errors)
    else:
        assert any(missing in error and "canonical queries" in error for error in result.errors)


@pytest.mark.parametrize(
    "defect",
    [None, "one_round", "no_warmup", "duplicate", "extra", "failed", "timing", "phase", "iteration", "scale"],
)
def test_release_cell_checks_original_havoc_result(tmp_path, monkeypatch, defect):
    from tests.uat import cells_io, orchestrator, runner
    from tests.uat.timeouts import TimeoutResult

    data = _havoc_result()
    rows = data["queries"]
    if defect == "one_round":
        del rows[438:]
        data["run"]["iterations"] = 1
        data["summary"]["queries"].update(total=219, passed=219)
    elif defect == "no_warmup":
        del rows[:219]
    elif defect == "duplicate":
        rows[-1]["id"] = rows[-2]["id"]
    elif defect == "extra":
        rows.append({**rows[-1], "id": "5_v1"})
    elif defect == "failed":
        rows[0]["status"] = "FAILED"
    elif defect == "timing":
        rows[220]["ms"] = 0
    elif defect == "phase":
        rows[220]["test_type"] = "throughput"
    elif defect == "iteration":
        rows[220]["iter"] = 2
    elif defect == "scale":
        data["benchmark"]["scale_factor"] = 0.01
    data["phases"]["power_test"]["query_count"] = len(rows)
    path = _write_bundle(tmp_path / "result.json", data)
    completed = TimeoutResult(exit_code=0, timed_out=False, elapsed_s=1, stdout=str(path).encode(), stderr=b"")
    monkeypatch.setattr(runner, "run_with_timeout", lambda *args, **kwargs: completed)
    cell = runner.run_cell(
        "duckdb", "tpchavoc", 1.0, log_dir=tmp_path, benchmark_runs_dir=tmp_path, release_gate_runtime_envelopes=True
    )

    assert cell.status == ("passed" if defect is None else "failed")
    assert cell.submit_terminal_state != "submittable"
    records = tmp_path / "cells.jsonl"
    source = orchestrator.RunSourceInfo(commit_sha="abc123", commit_short_sha="abc123", dirty=False)
    cells_io.write_cells_jsonl(records, [cell], source_info=source)
    evidence = cells_io.read_cells_jsonl(records)[0].release_coverage
    assert "219 variants" in evidence and "83 GiB" in evidence
    outcome = "Coverage passed: 657 measurements" if defect is None else "Coverage failed"
    assert outcome in evidence
    log = cell.log_path.read_text(encoding="utf-8")
    assert "83 GiB" in log and outcome in log


def test_run_validate_all_clean_passes_floor(tmp_path: Path):
    result_path = _write_bundle(tmp_path / "clean.json", _minimal_bundle())

    out = validate.run_validate([result_path], output_tsv=tmp_path / "rollup.tsv", floor=0.80)

    assert out.clean_count == 1
    assert out.clean_rate == 1.0
    assert out.floor_breached is False
    assert out.exit_code() == 0


@pytest.mark.parametrize(
    ("platform", "extra_finding", "expected"),
    [
        ("Trino", None, "advisory_only"),
        ("Presto", None, "advisory_only"),
        ("Presto", "median", "advisory_only"),
        ("DuckDB", None, "advisory_only"),
        ("DuckDB", "warning", "warning_only"),
        ("Trino", "warning", "warning_only"),
        ("Trino", "long-warning", "warning_only"),
        ("Presto", "error", "error"),
    ],
)
def test_clickbench_scale_advisory_is_visible_and_does_not_mask_findings(
    tmp_path, capsys, platform, extra_finding, expected
):
    from tests.uat._cli import main

    benchmark = "ClickBench\r" if platform == "Trino" and extra_finding is None else "clickbench"
    data = _minimal_bundle(platform=platform, benchmark=benchmark, scale_factor=0.01)
    data["summary"]["validation"] = "no_reference"
    data["phases"]["validation"]["status"] = "NO_REFERENCE"
    data["summary"]["queries"] = {"total": 43, "passed": 43, "failed": 0}
    data["queries"] = [{"id": f"Q{i}", "ms": 1.0, "rows": 5} for i in range(1, 44)]
    if extra_finding in {"warning", "long-warning"}:
        data["queries"][0]["id"] = "Q1\r" if extra_finding == "warning" else "Q1" + " " * 140_000
        data["queries"][0]["row_count_validation"] = {"status": "UNVALIDATED", "expected": None, "actual": 5}
    elif extra_finding == "median":
        data["export"] = {"aggregation": {"method": "median", "source_run_ids": ["one", "two"]}}
    elif extra_finding == "error":
        data["queries"][0]["ms"] = -1
    path = _write_bundle(tmp_path / "result.json", data)
    rollup = tmp_path / "rollup.tsv"
    exit_code = main(["validate", "--results-dir", str(path), "--output-tsv", str(rollup), "--floor", "1.0"])
    totals = json.loads(capsys.readouterr().out)

    assert validate.parse_validator_status_by_path(rollup)[path] == expected
    assert totals["advisory_only"] == (1 if expected == "advisory_only" else 0)
    assert exit_code == (0 if expected == "advisory_only" else 1)
    text = rollup.read_text(encoding="utf-8")
    assert "the bundle is accepted and not ranked" in text
    assert len([line for line in text.splitlines() if not line.startswith("#")]) == 2
    assert "# benchmark=clickbench: total=1 submittable=1 clean=0 advisory_only=" in text
    if extra_finding == "warning":
        assert "not counted as passed (Q1 )" in text
    if extra_finding == "long-warning":
        assert len(text) < 16_384
        assert "not counted as passed (Q1" in text
    if extra_finding == "median":
        assert "Median of 2 runs" in text
    if extra_finding == "error":
        assert "negative duration" in text


def test_rollup_keeps_an_error_for_a_platform_starting_with_hash(tmp_path: Path):
    data = _minimal_bundle(platform="#Trino")
    data["queries"][0]["ms"] = -1
    path = _write_bundle(tmp_path / "result.json", data)
    rollup = tmp_path / "rollup.tsv"
    out = validate.run_validate(path, output_tsv=rollup, floor=1.0)

    assert out.exit_code() == 1
    assert validate.parse_validator_status_by_path(rollup) == {path.resolve(): "error"}


def test_run_validate_excludes_refused_from_denominator(tmp_path: Path):
    clean = _write_bundle(tmp_path / "clean.json", _minimal_bundle())
    refused = _write_bundle(
        tmp_path / "refused.json",
        _minimal_bundle(benchmark="tpcds", scale_factor=0.01),
    )

    out = validate.run_validate([clean, refused], output_tsv=tmp_path / "rollup.tsv", floor=0.80)

    assert out.refused_count == 1
    assert out.clean_rate == 1.0
    assert out.exit_code() == 0


def test_run_validate_missing_results_dir_returns_aborted_result(tmp_path: Path):
    out = validate.run_validate(
        tmp_path / "missing-results",
        output_tsv=tmp_path / "rollup.tsv",
    )

    assert out.aborted is True
    assert out.exit_code() == 2
    assert "results path not found" in (out.abort_reason or "")


def test_run_validate_explicit_missing_file_is_error_row(tmp_path: Path):
    out = validate.run_validate([tmp_path / "missing.json"], output_tsv=tmp_path / "rollup.tsv")

    assert out.aborted is False
    assert out.error_count == 1
    assert out.exit_code() == 1
    assert "File not found" in out.rollup_tsv_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("delimiter", ["\t", "\r", "\n"])
def test_rollup_preserves_error_status_for_paths_containing_tsv_delimiters(tmp_path: Path, delimiter: str):
    missing = tmp_path / f"missing{delimiter}result.json"
    rollup = tmp_path / "rollup.tsv"
    out = validate.run_validate([missing], output_tsv=rollup, floor=1.0)

    assert out.exit_code() == 1
    assert validate.parse_validator_status_by_path(rollup) == {missing.resolve(): "error"}


def test_run_validate_overwrites_stale_rollup(tmp_path: Path):
    stale_tsv = tmp_path / "rollup.tsv"
    stale_tsv.write_text("stale\n", encoding="utf-8")
    result_path = _write_bundle(tmp_path / "clean.json", _minimal_bundle())

    out = validate.run_validate([result_path], output_tsv=stale_tsv)

    assert out.exit_code() == 0
    assert stale_tsv.read_text(encoding="utf-8").startswith(validate.TSV_HEADER)
    assert "stale" not in stale_tsv.read_text(encoding="utf-8")


def test_parse_validator_status_by_path_round_trip(tmp_path: Path):
    tsv = tmp_path / "rollup.tsv"
    _write_tsv(tsv, ["clean", "warning_only", "error"])
    status_by_path = validate.parse_validator_status_by_path(tsv)
    keys = {str(p) for p in status_by_path}
    assert str(Path("/tmp/r0.json").resolve()) in keys
    assert status_by_path[Path("/tmp/r0.json").resolve()] == "clean"
    assert status_by_path[Path("/tmp/r1.json").resolve()] == "warning_only"
    assert status_by_path[Path("/tmp/r2.json").resolve()] == "error"


def test_parse_validator_status_by_path_normalizes_relative_paths(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tsv = tmp_path / "rollup.tsv"
    tsv.write_text(
        f"{validate.TSV_HEADER}\nduckdb\ttpch\t0.01\tbenchmark_runs/results/r0.json\terror\t0\t0\t\n",
        encoding="utf-8",
    )

    status_by_path = validate.parse_validator_status_by_path(tsv)

    assert status_by_path == {(tmp_path / "benchmark_runs" / "results" / "r0.json").resolve(): "error"}


def test_parse_validator_status_by_path_handles_missing_columns(tmp_path: Path):
    tsv = tmp_path / "rollup.tsv"
    tsv.write_text("foo\tbar\n", encoding="utf-8")
    assert validate.parse_validator_status_by_path(tsv) == {}


_HARNESS_STATEMENT = "SET threads TO 1"
_PRIVATE_STATEMENT = "COPY orders FROM '/home/runner/private/orders.csv'"


def _export_local_result(directory: Path, statement: str) -> Path:
    from datetime import datetime

    from benchbox.core.results.exporter import ResultExporter
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    result = make_benchmark_results(
        benchmark_name="TPC-H",
        platform="duckdb",
        execution_id="uat-validate-privacy",
        timestamp=datetime(2026, 10, 9, 12, 0, 0),
        duration_seconds=3.0,
        total_queries=1,
        successful_queries=1,
        query_results=[{"query_id": "Q1", "execution_time": 1.0, "status": "SUCCESS", "rows_returned": 4}],
        validation_status="PASSED",
        validation_details={},
        applied_tuning_ledger={
            "status": "not_applicable",
            "statements": [{"statement": statement, "phase": "session", "status": "harness_default"}],
        },
    )
    return ResultExporter(output_dir=directory, anonymize=False).export_result(result, ["json"])["json"]


_CLICKHOUSE_DDL = "CREATE TABLE orders (o_id Int64) ENGINE = MergeTree() ORDER BY o_id"


@pytest.mark.parametrize("statement", [_HARNESS_STATEMENT, _CLICKHOUSE_DDL, _PRIVATE_STATEMENT])
def test_run_validate_checks_redacted_publish_form_of_local_tuning_statements(tmp_path: Path, statement: str):
    from benchbox.validation.bundle import validate_bundles

    source = _export_local_result(tmp_path / "results", statement)
    assert any("unanonymized tuning" in error for error in validate_bundles([source])[0].errors)

    out = validate.run_validate(source.parent, output_tsv=tmp_path / "rollup.tsv", floor=0.0)

    text = out.rollup_tsv_path.read_text(encoding="utf-8")
    assert "unanonymized tuning" not in text
    assert statement not in text
    assert str(source) in text


def test_run_validate_still_rejects_unredactable_bundle_with_tuning_statements(tmp_path: Path, monkeypatch):
    bundle = _minimal_bundle()
    bundle["platform"]["tuning"] = {
        "applied": {"statements": [{"statement": _PRIVATE_STATEMENT, "phase": "ddl", "status": "executed"}]}
    }
    _write_bundle(tmp_path / "raw.json", bundle)
    monkeypatch.setattr(validate, "_redacted_publish_source", lambda path: (None, None))

    out = validate.run_validate(tmp_path, output_tsv=tmp_path / "rollup.tsv", floor=0.0)

    assert out.error_count == 1
    assert "unanonymized tuning statement" in out.rollup_tsv_path.read_text(encoding="utf-8")


def test_run_validate_redacts_companion_only_tuning_statements(tmp_path: Path):
    source = _export_local_result(tmp_path / "results", "SET threads TO 1")
    payload = json.loads(source.read_text(encoding="utf-8"))
    applied = payload["platform"]["tuning"].pop("applied")
    payload["platform"].pop("tuning")
    source.write_text(json.dumps(payload), encoding="utf-8")
    companion = source.with_name(f"{source.stem}.applied.json")
    companion.write_text(json.dumps({"statements": applied["statements"]}), encoding="utf-8")

    out = validate.run_validate(source.parent, output_tsv=tmp_path / "rollup.tsv", floor=0.0)

    assert "unanonymized tuning" not in out.rollup_tsv_path.read_text(encoding="utf-8")


def test_publishable_form_keeps_non_privacy_errors_from_original_bundle(tmp_path: Path):
    source = _export_local_result(tmp_path / "results", "SET threads TO 1")
    source.with_name(f"{source.stem}.manifest.json").write_text('{"funding": "unanonymized tuning"}', encoding="utf-8")

    errors = [error for result in validate._validate_publishable_form(source) for error in result.errors]

    assert not any(error.startswith("Public privacy contract") for error in errors)
    assert "Submission manifest has no bundle_hash field" in errors
