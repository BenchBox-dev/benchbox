from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import (
    analyze_duckdb_version_matrix,
    analyze_version_matrix as analyzer,
    run_duckdb_version_matrix,
    run_version_matrix as matrix,
)
from scripts.version_matrix_specs import DUCKDB, SPECS, is_prerelease

pytestmark = [pytest.mark.unit, pytest.mark.fast]

GOLDEN_DRY_RUN = Path(__file__).resolve().parents[2] / "fixtures" / "version_matrix" / "duckdb_dry_run.txt"


def _golden_lines() -> list[str]:
    return GOLDEN_DRY_RUN.read_text(encoding="utf-8").replace("{python}", shlex.quote(sys.executable)).splitlines()


def test_prerelease_detection_covers_dev_and_stable_versions() -> None:
    assert is_prerelease("1.6.0.dev365") is True
    assert is_prerelease("1.5.5") is False


def test_matrix_uses_sf10_for_all_four_workloads() -> None:
    assert DUCKDB.benchmarks == (("tpch", 10.0), ("tpcds", 10.0), ("clickbench", 10.0), ("ssb", 10.0))


def test_benchbox_command_uses_package_option_for_stable_versions() -> None:
    command = matrix.benchbox_command(DUCKDB, phase="power", benchmark="tpch", scale=10.0, version="1.5.5")

    assert command[command.index("--platform") + 1] == "duckdb"
    assert command[-2:] == ["--platform-option", "driver_version=1.5.5"]


def test_benchbox_command_omits_driver_option_for_dev_versions() -> None:
    command = matrix.benchbox_command(DUCKDB, phase="power", benchmark="tpch", scale=10.0, version="1.6.0.dev365")

    assert "--platform-option" not in command


@pytest.mark.parametrize(
    "entry",
    [
        lambda argv: run_duckdb_version_matrix.main(argv),
        lambda argv: matrix.main(["--engine", "duckdb", *argv]),
    ],
    ids=["duckdb-wrapper", "engine-neutral"],
)
def test_duckdb_dry_run_matches_golden_command_list(entry, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert entry(["--output-dir", str(tmp_path / "matrix"), "--dry-run"]) == 0

    lines = capsys.readouterr().out.splitlines()
    commands = [line for line in lines if line.startswith("$ ")]

    assert lines == _golden_lines()
    assert len(commands) == 123
    assert sum(" benchbox run " in command for command in commands) == 116
    assert sum(" pip install " in command for command in commands) == 7
    assert not (tmp_path / "matrix").exists()


def test_plan_counts_match_manifest_expectation() -> None:
    steps = matrix.plan_steps(DUCKDB)

    assert sum(step.kind != "install" for step in steps) == DUCKDB.expected_benchmark_runs == 116
    assert [step.version for step in steps if step.kind == "install"] == list(DUCKDB.versions)


def test_engine_registry_exposes_duckdb() -> None:
    assert SPECS["duckdb"] is DUCKDB
    assert DUCKDB.analysis_stem == "duckdb-version-matrix"
    assert DUCKDB.speedup_field == "speedup_vs_1.0.0"
    assert DUCKDB.bundle_filename("tpch", "1.6.0.dev365") == "tpch_sf10_duckdb_v1_6_0_dev365_median.json"


def test_dry_run_does_not_require_a_log_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status, output, elapsed = matrix._run_command(
        ["command-that-is-not-run"],
        cwd=tmp_path,
        env={},
        log_path=tmp_path / "missing" / "matrix.log",
        dry_run=True,
    )

    assert (status, output, elapsed) == (0, "", 0.0)
    assert "$ command-that-is-not-run" in capsys.readouterr().out


def test_find_result_path_accepts_relative_path(tmp_path: Path) -> None:
    result = tmp_path / "results" / "run.json"
    result.parent.mkdir()
    result.write_text("{}", encoding="utf-8")

    assert matrix._find_result_path("ignored\nresults/run.json\n", cwd=tmp_path) == result.resolve()


def test_run_command_uses_repository_monotonic_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elapsed_starts: list[float] = []
    monkeypatch.setattr(matrix, "mono_time", lambda: 10.0)
    monkeypatch.setattr(matrix, "elapsed_seconds", lambda started: elapsed_starts.append(started) or 2.5)
    monkeypatch.setattr(
        matrix.subprocess,
        "run",
        lambda *args, **kwargs: type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    status, output, elapsed = matrix._run_command(
        ["command-that-runs"],
        cwd=tmp_path,
        env={},
        log_path=tmp_path / "matrix.log",
        dry_run=False,
    )

    assert (status, output, elapsed) == (0, "", 2.5)
    assert elapsed_starts == [10.0]


def _matrix_payload(run_id: str, total_ms: float, query_ms: float, warmup_ms: float = 99.0) -> dict:
    return {
        "export": {"anonymized": True},
        "run": {"id": run_id, "query_time_ms": total_ms, "total_duration_ms": total_ms + 100},
        "summary": {
            "data": {"load_time_ms": total_ms + 10, "rows_loaded": 10},
            "queries": {"failed": 0, "passed": 1, "total": 1},
            "timing": {"avg_ms": query_ms, "total_ms": total_ms},
            "tpc_metrics": {"power_at_size": 1000 / total_ms},
            "validation": "passed",
        },
        "queries": [
            {"id": "1", "iter": 0, "ms": warmup_ms, "run_type": "warmup", "status": "SUCCESS", "stream": 0},
            {"id": "1", "iter": 1, "ms": query_ms, "run_type": "measurement", "status": "SUCCESS", "stream": 0},
        ],
    }


def test_aggregate_payloads_medians_measurements_and_run_metrics() -> None:
    aggregate = analyzer.aggregate_payloads(
        DUCKDB,
        [
            _matrix_payload("one", 30.0, 3.0, 900.0),
            _matrix_payload("two", 10.0, 1.0, 100.0),
            _matrix_payload("three", 20.0, 2.0, 500.0),
        ],
        version="1.5.5",
        benchmark="tpch",
    )

    assert aggregate["run"]["id"] != "one"
    assert aggregate["run"]["query_time_ms"] == 20.0
    assert aggregate["run"]["total_duration_ms"] == 120.0
    assert aggregate["summary"]["timing"] == {"avg_ms": 2.0, "total_ms": 20.0}
    assert aggregate["summary"]["data"]["load_time_ms"] == 30.0
    assert aggregate["summary"]["tpc_metrics"]["power_at_size"] == 50.0
    assert [query["ms"] for query in aggregate["queries"]] == [500.0, 2.0]
    assert aggregate["export"]["aggregation"] == {
        "method": "median",
        "repetitions": 3,
        "source_run_ids": ["one", "two", "three"],
    }


def test_duckdb_analyzer_wrapper_writes_outputs_to_requested_directory(tmp_path: Path) -> None:
    root = tmp_path / "archive"
    records = []
    for version in DUCKDB.versions:
        for benchmark in DUCKDB.benchmark_ids:
            for repetition, total in enumerate((30.0, 10.0, 20.0), start=1):
                path = f"results/{benchmark}_{version}_{repetition}.json"
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(json.dumps(_matrix_payload(f"{version}-{repetition}", total, total / 10)))
                records.append({"phase": "power", "benchmark": benchmark, "requested_version": version, "path": path})
    manifest = root / "matrix-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "versions": list(DUCKDB.versions),
                "benchmarks": [{"id": name, "scale": scale} for name, scale in DUCKDB.benchmarks],
                "records": records,
            }
        )
    )
    out = tmp_path / "out"

    assert analyze_duckdb_version_matrix.main([str(manifest), "--output-dir", str(out)]) == 0

    assert (out / "duckdb-version-matrix-analysis.json").is_file()
    assert (out / "duckdb-version-matrix-analysis.csv").read_text().splitlines()[0].split(",") == [
        "version",
        "benchmark",
        "scale",
        "repetitions",
        "median_total_ms",
        "speedup_vs_1.0.0",
        "median_power_at_size",
    ]
    assert not (root / "duckdb-version-matrix-analysis.json").exists()


def _seed_run(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    for name in ("datagen/tpch_sf10/_datagen_manifest.json", "databases/tpch_sf10/db"):
        path = output_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    for name in ("matrix.log", "matrix-records.jsonl", "matrix-manifest.json"):
        (output_dir / name).write_text("kept", encoding="utf-8")


def _failing_matrix(monkeypatch: pytest.MonkeyPatch, output_dir: Path) -> None:
    def fail(*args: object, **kwargs: object) -> dict[str, object]:
        _seed_run(output_dir)
        raise RuntimeError("BenchBox load failed; see matrix.log")

    monkeypatch.setattr(matrix, "run_matrix", fail)


def test_failed_matrix_removes_data_by_default_and_keeps_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_dir = tmp_path / "out"
    _failing_matrix(monkeypatch, output_dir)

    assert matrix.main(["--engine", "duckdb", "--output-dir", str(output_dir)]) == 1

    assert sorted(entry.name for entry in output_dir.iterdir()) == [
        "matrix-manifest.json",
        "matrix-records.jsonl",
        "matrix.log",
    ]
    err = capsys.readouterr().err
    assert "BenchBox load failed" in err and "Generated data removed" in err


def test_failed_matrix_with_keep_data_keeps_everything_and_names_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_dir = tmp_path / "out"
    _failing_matrix(monkeypatch, output_dir)

    assert matrix.main(["--engine", "duckdb", "--output-dir", str(output_dir), "--keep-data"]) == 1

    assert (output_dir / "datagen").is_dir() and (output_dir / "databases").is_dir()
    assert f"Generated data kept at {output_dir / 'datagen'}" in capsys.readouterr().err


def test_successful_matrix_with_keep_data_keeps_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output_dir = tmp_path / "out"

    def succeed(*args: object, **kwargs: object) -> dict[str, object]:
        _seed_run(output_dir)
        return {"records": []}

    monkeypatch.setattr(matrix, "run_matrix", succeed)

    assert matrix.main(["--engine", "duckdb", "--output-dir", str(output_dir), "--keep-data"]) == 0
    assert (output_dir / "datagen").is_dir() and (output_dir / "databases").is_dir()


def _setup_matrix_args(tmp_path: Path, output_dir: Path) -> list[str]:
    qualification = tmp_path / "qualification.json"
    qualification.write_text("{}", encoding="utf-8")
    return [
        "--engine",
        "polars",
        "--output-dir",
        str(output_dir),
        "--shuffle-seed",
        "1",
        "--qualification",
        str(qualification),
    ]


def _failing_setup_matrix(monkeypatch: pytest.MonkeyPatch, output_dir: Path, manifest: str | None) -> None:
    def fail(*args: object, **kwargs: object) -> dict[str, object]:
        _seed_run(output_dir)
        if manifest is None:
            (output_dir / "matrix-manifest.json").unlink()
        else:
            (output_dir / "matrix-manifest.json").write_text(manifest, encoding="utf-8")
        raise RuntimeError("configuration stopped; see matrix.log")

    monkeypatch.setattr(matrix, "run_polars_matrix", fail)


def test_failed_setup_matrix_keeps_data_so_it_can_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_dir = tmp_path / "out"
    _failing_setup_matrix(monkeypatch, output_dir, '{"complete": false, "records": []}')

    assert matrix.main(_setup_matrix_args(tmp_path, output_dir)) == 1

    assert (output_dir / "datagen").is_dir() and (output_dir / "databases").is_dir()
    err = capsys.readouterr().err
    assert f"Generated data kept at {output_dir / 'datagen'}" in err and "--resume" in err


def test_setup_matrix_that_fails_before_recording_anything_removes_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_dir = tmp_path / "out"
    _failing_setup_matrix(monkeypatch, output_dir, None)

    assert matrix.main(_setup_matrix_args(tmp_path, output_dir)) == 1

    assert not (output_dir / "datagen").exists() and not (output_dir / "databases").exists()
    assert "--resume" not in capsys.readouterr().err


def test_refused_resume_leaves_kept_data_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output_dir = tmp_path / "out"
    _seed_run(output_dir)
    (output_dir / "matrix-manifest.json").write_text('{"complete": true}', encoding="utf-8")

    def refuse(*args: object, **kwargs: object) -> dict[str, object]:
        raise ValueError("the matrix is already complete")

    monkeypatch.setattr(matrix, "run_polars_matrix", refuse)

    assert matrix.main([*_setup_matrix_args(tmp_path, output_dir), "--resume"]) == 1

    assert (output_dir / "datagen").is_dir() and (output_dir / "databases").is_dir()


def test_resumed_setup_matrix_removes_data_when_it_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output_dir = tmp_path / "out"
    _seed_run(output_dir)
    monkeypatch.setattr(matrix, "run_polars_matrix", lambda *args, **kwargs: {"records": []})

    assert matrix.main([*_setup_matrix_args(tmp_path, output_dir), "--resume"]) == 0

    assert sorted(entry.name for entry in output_dir.iterdir()) == [
        "matrix-manifest.json",
        "matrix-records.jsonl",
        "matrix.log",
    ]


def test_removal_error_keeps_the_original_failure_message_and_exits_non_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_dir = tmp_path / "out"
    _failing_matrix(monkeypatch, output_dir)

    def refuse(path: Path) -> None:
        raise OSError("busy")

    monkeypatch.setattr(matrix, "remove_regenerable_data", refuse)

    assert matrix.main(["--engine", "duckdb", "--output-dir", str(output_dir)]) == 1
    err = capsys.readouterr().err
    assert "BenchBox load failed" in err and "could not remove generated data" in err


def test_matrix_records_pins_so_a_follow_up_can_regenerate_matching_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir = tmp_path / "out"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    pins = {"benchbox_commit": "abc", "datagen_manifests": {"tpch_sf10": "h"}}
    monkeypatch.setattr(matrix, "current_pins", lambda *args: pins)
    monkeypatch.setattr(matrix, "plan_steps", lambda spec: [])

    manifest = matrix.run_matrix(DUCKDB, output_dir=output_dir, repo_root=repo_root, dry_run=False)

    assert manifest["pins"] == pins
    assert json.loads((output_dir / "matrix-manifest.json").read_text(encoding="utf-8"))["pins"] == pins


def test_failing_cell_command_through_the_runner_removes_data_and_keeps_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_dir = tmp_path / "out"
    calls: list[str] = []

    def runner(command: list[str], *, cwd: Path, env: dict[str, str], log_path: Path, dry_run: bool):
        calls.append(command[0])
        _seed_run(output_dir)
        return (1, "boom", 0.0) if len(calls) > 2 else (0, "", 0.0)

    monkeypatch.setattr(matrix, "_run_command", runner)

    assert matrix.main(["--engine", "duckdb", "--output-dir", str(output_dir)]) == 1

    assert not (output_dir / "datagen").exists() and not (output_dir / "databases").exists()
    assert (output_dir / "matrix.log").is_file() and (output_dir / "matrix-records.jsonl").is_file()
    assert "Generated data removed" in capsys.readouterr().err


def test_a_finished_matrix_keeps_its_manifest_when_pins_cannot_be_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir = tmp_path / "out"

    def no_pins(*args: object) -> dict[str, object]:
        raise subprocess.CalledProcessError(128, ["git", "rev-parse", "HEAD"])

    monkeypatch.setattr(matrix, "current_pins", no_pins)
    monkeypatch.setattr(matrix, "plan_steps", lambda spec: [])

    assert matrix.main(["--engine", "duckdb", "--output-dir", str(output_dir)]) == 1

    assert json.loads((output_dir / "matrix-manifest.json").read_text(encoding="utf-8"))["records"] == []
