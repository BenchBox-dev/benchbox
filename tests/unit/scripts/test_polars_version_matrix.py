from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from benchbox.utils.resource_limits import AdmissionPolicy, AdmissionResult, HostPressure
from scripts import (
    analyze_polars_version_matrix as analyzer,
    analyze_version_matrix,
    run_polars_version_matrix as runner,
    run_version_matrix,
)
from scripts.polars_matrix_spec import POLARS, SETUP_ENGINES, PolarsMatrixSpec, round_order
from scripts.version_matrix_specs import POLARS_22, POLARS_STUDIES, SPECS

pytestmark = [pytest.mark.unit, pytest.mark.fast]

GOLDEN_DRY_RUN = Path(__file__).resolve().parents[2] / "fixtures" / "version_matrix" / "polars_dry_run.txt"
QUALIFICATION = (
    Path(__file__).resolve().parents[3] / "_project" / "analysis" / "polars-version-matrix" / "qualification.json"
)
REFERENCE = {"tpch": {"0:1": 4, "0:2": 5}}
PINS = {"benchbox_commit": "abc", "pyarrow": "1.0", "thread_count": 10, "datagen_manifests": {"tpch_sf10": "h"}}


def _small_spec(qualification_sha: str = "") -> PolarsMatrixSpec:
    return replace(
        POLARS,
        versions=("1.31.0", "2.0.0"),
        setup_versions=(("A", ("1.31.0", "2.0.0")), ("B", ("2.0.0",)), ("C", ("2.0.0",))),
        benchmarks=(("tpch", 10.0),),
        expected_queries=(("tpch", 2),),
        reference_version="2.0.0",
        qualification_sha256=qualification_sha,
    )


COMMIT = "0123456789abcdef0123456789abcdef01234567"
BOUND_PINS = {**PINS, "benchbox_commit": COMMIT}


def _bound_spec() -> PolarsMatrixSpec:
    return replace(_small_spec(), qualification_sha256=None, qualification_commit_bound=True)


def _qualification(
    tmp_path: Path,
    *,
    clean: bool = True,
    divergences: dict[str, Any] | None = None,
    commit: str | None = None,
) -> Path:
    rows = [
        {"version": version, "setup": setup, "benchmark": "tpch", "clean": clean}
        for version, setup in (("1.31.0", "A"), ("2.0.0", "A"), ("2.0.0", "B"), ("2.0.0", "C"))
    ]
    payload = {
        "scale_factor": 10.0,
        "eligibility": rows,
        "reference": {"row_counts": REFERENCE},
        "known_divergences": divergences or {},
    }
    if commit is not None:
        payload["probe"] = {"benchbox_commit": commit}
    path = tmp_path / "qualification.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _record(
    round_index: int,
    version: str,
    setup: str,
    total_ms: float,
    *,
    outcome: str = "completed",
    validation: str = "uncertain",
    rows: tuple[int, int] = (4, 5),
    rechunk_effective: bool | None = False,
) -> dict[str, Any]:
    return {
        "round": round_index,
        "position": 1,
        "benchmark": "tpch",
        "version": version,
        "setup": setup,
        "engine": SETUP_ENGINES[setup],
        "scale": 10.0,
        "outcome": outcome,
        "peak_rss_gib": 4.0,
        "swap_out_growth_gib": 0.0,
        "validation": validation,
        "rechunk_effective": rechunk_effective,
        "engine_requested": SETUP_ENGINES[setup],
        "polars_version": version,
        "polars_runtime_version": version,
        "installed": {"polars": version},
        "query_revisions": {},
        "queries": {
            "0:1": {"rows": rows[0], "status": "SUCCESS", "ms": total_ms / 2},
            "0:2": {"rows": rows[1], "status": "SUCCESS", "ms": total_ms / 2},
        },
    }


def _write_manifest(
    tmp_path: Path,
    spec: PolarsMatrixSpec,
    records: list[dict[str, Any]],
    name: str = "m",
    qualification: dict[str, Any] | None = None,
    pins: dict[str, Any] = PINS,
) -> Path:
    manifest = {
        "spec": spec.snapshot(),
        "qualification": qualification,
        "complete": True,
        "workload_seed": None,
        "shuffle_seed": 7,
        "pins": pins,
        "records": records,
    }
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _full_records(timings: dict[tuple[str, str], list[float]], **overrides: Any) -> list[dict[str, Any]]:
    return [
        _record(index, version, setup, totals[index - 1], **overrides)
        for (version, setup), totals in timings.items()
        for index in (1, 2, 3)
    ]


TIMINGS = {
    ("1.31.0", "A"): [100.0, 101.0, 102.0],
    ("2.0.0", "A"): [50.0, 51.0, 52.0],
    ("2.0.0", "B"): [95.0, 96.0, 97.0],
    ("2.0.0", "C"): [90.0, 105.0, 120.0],
}

DECEMBER_SNAPSHOT = {
    "platform": "polars-df",
    "versions": ["1.31.0", "1.35.2", "1.40.1", "1.44.2", "2.0.0", "2.1.0"],
    "setups": {
        "A": ["1.31.0", "1.35.2", "1.40.1", "1.44.2", "2.0.0", "2.1.0"],
        "B": ["2.0.0", "2.1.0"],
        "C": ["1.31.0", "1.40.1", "1.44.2", "2.0.0", "2.1.0"],
    },
    "engines": {"A": "default", "B": "in-memory", "C": "streaming"},
    "benchmarks": [
        {"id": "tpch", "scale": 10.0},
        {"id": "tpcds", "scale": 10.0},
        {"id": "clickbench", "scale": 10.0},
        {"id": "ssb", "scale": 10.0},
    ],
    "expected_queries": {"tpch": 22, "tpcds": 103, "clickbench": 43, "ssb": 13},
    "rounds": 3,
    "iterations": 3,
    "thread_count": 10,
    "cell_timeout_s": 1800.0,
    "rss_limit_gib": 14.0,
    "swap_limit_gib": 1.0,
    "safety_swap_gib": 6.0,
    "reference_version": "1.44.2",
    "mover_effect": 0.10,
    "qualification_sha256": "4f6921d677fdd71125ddb962d06895d202ca143b63d1b486faa5f6e5491a259b",
}


def _analyze(tmp_path: Path, records: list[dict[str, Any]], **qualification: Any) -> dict[str, Any]:
    qualification_path = _qualification(tmp_path, **qualification)
    spec = _small_spec(hashlib.sha256(qualification_path.read_bytes()).hexdigest())
    return analyzer.analyze(spec, [_write_manifest(tmp_path, spec, records)], qualification_path)


def _cell(result: dict[str, Any], version: str, setup: str) -> dict[str, Any]:
    return next(cell for cell in result["cells"] if cell["version"] == version and cell["setup"] == setup)


def test_a_cell_with_a_round_stopped_outside_the_runner_reports_the_measured_peaks(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    stopped = next(
        record for record in records if (record["version"], record["setup"], record["round"]) == ("2.0.0", "A", 2)
    )
    stopped.update(outcome="stopped-outside-runner", peak_rss_gib=None, swap_out_growth_gib=None)

    cell = _cell(_analyze(tmp_path, records), "2.0.0", "A")

    assert cell["qualified"] is False
    assert cell["reasons"] == ["round 2: outcome stopped-outside-runner"]
    assert cell["peak_rss_gib"] == 4.0


def test_spec_records_versions_scales_setups_and_qualification_hash() -> None:
    assert POLARS.versions == ("1.31.0", "1.35.2", "1.40.1", "1.44.2", "2.0.0", "2.1.0")
    assert POLARS.setups == {
        "A": ("1.31.0", "1.35.2", "1.40.1", "1.44.2", "2.0.0", "2.1.0"),
        "B": ("2.0.0", "2.1.0"),
        "C": ("1.31.0", "1.40.1", "1.44.2", "2.0.0", "2.1.0"),
    }
    assert POLARS.benchmarks == (("tpch", 10.0), ("tpcds", 10.0), ("clickbench", 10.0), ("ssb", 10.0))
    assert POLARS.thread_count == 10
    assert POLARS.rounds == 3
    assert POLARS.iterations == 3


def test_committed_qualification_matches_the_pinned_hash_and_clears_every_cell() -> None:
    assert hashlib.sha256(QUALIFICATION.read_bytes()).hexdigest() == POLARS.qualification_sha256
    eligibility = json.loads(QUALIFICATION.read_text(encoding="utf-8"))["eligibility"]
    assert [row for row in eligibility if row["clean"] is not True] == []
    cleared = {(row["benchmark"], row["setup"], row["version"]) for row in eligibility}
    assert {(cell.benchmark, cell.setup, cell.version) for cell in POLARS.cells()} <= cleared


def test_dry_run_lists_every_invocation_and_matches_the_formula(capsys: pytest.CaptureFixture[str]) -> None:
    assert runner.main(["--output-dir", "unused", "--shuffle-seed", "1", "--dry-run"]) == 0

    lines = capsys.readouterr().out.splitlines()
    invocations = [line for line in lines if line.startswith("round ")]
    per_benchmark = len(POLARS.setups["A"]) + len(POLARS.setups["B"]) + len(POLARS.setups["C"])
    assert len(invocations) == POLARS.rounds * per_benchmark * len(POLARS.benchmarks) == 156
    assert len(invocations) == POLARS.expected_invocations
    assert lines == GOLDEN_DRY_RUN.read_text(encoding="utf-8").splitlines()


def test_round_order_is_a_reproducible_shuffle_covering_every_cell_once() -> None:
    expected = sorted(cell.cell_id for cell in POLARS.cells())
    for round_index in (1, 2, 3):
        order = round_order(POLARS, 11, round_index)
        assert sorted(cell.cell_id for cell in order) == expected
        assert order == round_order(POLARS, 11, round_index)
    assert round_order(POLARS, 11, 1) != round_order(POLARS, 11, 2)
    assert round_order(POLARS, 11, 1) != round_order(POLARS, 12, 1)


def test_shuffle_seed_is_never_a_workload_seed() -> None:
    lines = runner.plan_lines(POLARS, shuffle_seed=12345, first_round=1, rounds=3)

    assert not any("--seed" in line.split() for line in lines)
    assert not any("12345" in line.replace("seed 12345", "") for line in lines)


def test_cell_command_pins_rechunk_engine_and_three_measured_iterations() -> None:
    cell = next(item for item in POLARS.cells() if item.setup == "B")
    command = runner.cell_command(POLARS, cell)

    assert command[command.index("--iterations") + 1] == "3"
    assert command[command.index("--platform") + 1] == "polars-df"
    assert command[command.index("rechunk=false") - 1 : command.index("rechunk=false") + 1] == [
        "--platform-option",
        "rechunk=false",
    ]
    assert command[command.index("--execution-engine") + 1] == "in-memory"
    assert not any(part.startswith("engine=") for part in command)


def test_benchmark_selection_plans_only_the_selected_benchmarks(capsys: pytest.CaptureFixture[str]) -> None:
    argv = [
        "--output-dir",
        "unused",
        "--shuffle-seed",
        "1",
        "--dry-run",
        "--benchmark",
        "ssb",
        "--benchmark",
        "clickbench",
    ]
    assert runner.main(argv) == 0

    lines = capsys.readouterr().out.splitlines()
    invocations = [line for line in lines if line.startswith("round ")]
    selected = POLARS.select(["ssb", "clickbench"])
    assert selected.benchmarks == (("clickbench", 10.0), ("ssb", 10.0))
    assert selected.query_counts == {"clickbench": 43, "ssb": 13}
    assert len(invocations) == selected.expected_invocations == 78
    assert {line.split()[4].split("/")[0] for line in invocations} == {"ssb", "clickbench"}
    assert not any(name in line.split() for line in lines for name in ("tpch", "tpcds"))


def test_benchmark_selection_refuses_a_benchmark_outside_the_spec() -> None:
    with pytest.raises(SystemExit):
        runner.main(["--output-dir", "unused", "--shuffle-seed", "1", "--dry-run", "--benchmark", "tpcdi"])
    with pytest.raises(ValueError, match="tpcdi"):
        POLARS.select(["tpcdi"])


def test_cell_command_passes_the_cell_limit_and_the_outside_kill_waits_a_minute_longer() -> None:
    cell = next(item for item in POLARS.cells() if item.setup == "B")
    command = runner.cell_command(POLARS, cell)

    assert POLARS.cell_timeout_s == 1800.0
    assert command[command.index("--timeout") + 1] == "1800"
    assert run_version_matrix.outside_kill_after_s(POLARS) == 1860.0


def test_environment_check_rejects_stale_runtime_and_wrong_version() -> None:
    packages = runner.parse_freeze("polars==1.31.0\npolars-runtime-32==1.44.2\npyarrow==20.0.0\n")

    with pytest.raises(RuntimeError, match="stale Polars runtime"):
        runner.verify_installation(packages, "1.31.0")
    with pytest.raises(RuntimeError, match="expected polars==2.0.0"):
        runner.verify_installation(packages, "2.0.0")
    assert runner.verify_installation({"polars": "1.40.1", "polars-runtime-64": "1.40.1"}, "1.40.1")["runtimes"] == {
        "polars-runtime-64": "1.40.1"
    }


def test_spill_measurement_counts_the_out_of_core_directory_under_the_process_temp_dir(tmp_path: Path) -> None:
    process_temp = tmp_path / run_version_matrix.PROCESS_TEMP_SUBDIR
    out_of_core = process_temp / "polars-someone" / "spill" / "query"
    polars_temp = tmp_path / run_version_matrix.POLARS_TEMP_SUBDIR
    for directory in (out_of_core, polars_temp, process_temp / "unrelated"):
        directory.mkdir(parents=True)
    (out_of_core / "frame.ipc").write_bytes(b"x" * 300)
    (polars_temp / "cache.bin").write_bytes(b"x" * 20)
    (process_temp / "unrelated" / "scratch").write_bytes(b"x" * 4000)

    assert run_version_matrix.spill_bytes(tmp_path) == 320


def test_completed_matrix_drops_generated_data_and_keeps_its_evidence(tmp_path: Path) -> None:
    kept = [tmp_path / "matrix-manifest.json", tmp_path / "results" / "cell.json", tmp_path / "matrix.log"]
    dropped = [tmp_path / "datagen" / "tpch_sf10" / "lineitem.tbl.zst", tmp_path / "databases" / "tpch_sf10" / "db"]
    for path in (*kept, *dropped):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    run_version_matrix.remove_regenerable_data(tmp_path)

    assert all(path.is_file() for path in kept)
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["matrix-manifest.json", "matrix.log", "results"]


@pytest.mark.parametrize("key", ["benchbox_commit", "pyarrow", "datagen_manifests"])
def test_runner_refuses_to_continue_when_a_pinned_value_changes(key: str) -> None:
    changed = {**PINS, key: "different"}

    with pytest.raises(RuntimeError, match=key):
        runner.check_pins(PINS, changed)
    runner.check_pins(PINS, dict(PINS))


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "completed"),
        ({"peak_rss_gib": 15.0}, "resource-policy-exceeded"),
        ({"swap_growth_gib": 1.5}, "resource-policy-exceeded"),
        ({"safety_abort": True, "exit_code": -9}, "resource-policy-exceeded"),
        ({"timed_out": True, "exit_code": -9}, "timeout"),
        ({"exit_code": 124}, "timeout"),
        ({"exit_code": -9}, "oom-killed"),
        ({"exit_code": 1}, "execution-failure"),
        ({"result_ok": False}, "execution-failure"),
    ],
)
def test_outcome_classes_follow_the_resource_policy(kwargs: dict[str, Any], expected: str) -> None:
    arguments = {
        "exit_code": 0,
        "timed_out": False,
        "safety_abort": False,
        "result_ok": True,
        "peak_rss_gib": 5.0,
        "swap_growth_gib": 0.0,
    }
    arguments.update(kwargs)

    assert runner.classify_outcome(POLARS, **arguments) == expected


def test_cell_memory_limit_leaves_headroom_below_the_heavy_work_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENCHBOX_HEAVY_MEMORY_BUDGET_GIB", "12")

    assert run_version_matrix.cell_memory_limit_bytes() == 11 * run_version_matrix.GIB


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process semantics")
def test_a_configuration_over_the_memory_limit_is_stopped_and_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(run_version_matrix, "tree_footprint_bytes", lambda pid: 3 * run_version_matrix.GIB)
    monkeypatch.setattr(run_version_matrix, "pressure_level", lambda: 1)
    monkeypatch.setattr(run_version_matrix, "swap_out_bytes", lambda: 0)
    process = subprocess.Popen(["sleep", "30"], start_new_session=True, text=True)

    observed = run_version_matrix.monitor(POLARS, process, tmp_path, 0, 1, memory_limit_bytes=run_version_matrix.GIB)

    assert process.returncode is not None
    assert observed["memory_limit_abort"] is True
    assert observed["peak_footprint_bytes"] == 3 * run_version_matrix.GIB


def _resumable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[PolarsMatrixSpec, Path, list[str]]:
    qualification = _qualification(tmp_path)
    spec = _small_spec(hashlib.sha256(qualification.read_bytes()).hexdigest())
    ran: list[str] = []

    def fake_run_cell(spec: PolarsMatrixSpec, cell: Any, *, round_index: int, **_: Any) -> dict[str, Any]:
        ran.append(f"{round_index}:{cell.cell_id}")
        return {"round": round_index, "benchmark": cell.benchmark, "version": cell.version, "setup": cell.setup}

    monkeypatch.setattr(run_version_matrix, "_git", lambda repo_root, *arguments: "")
    monkeypatch.setattr(run_version_matrix, "_run_logged", lambda *args, **kwargs: (0, "", 0.0))
    monkeypatch.setattr(run_version_matrix, "prepare_cell_environment", lambda *args, **kwargs: {})
    monkeypatch.setattr(run_version_matrix, "current_pins", lambda *args: dict(PINS))
    monkeypatch.setattr(run_version_matrix, "host_description", dict)
    monkeypatch.setattr(run_version_matrix, "run_cell", fake_run_cell)
    return spec, qualification, ran


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process semantics")
def test_a_configuration_stopped_at_the_memory_limit_is_recorded_as_exceeding_the_resource_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def stopped(spec: PolarsMatrixSpec, process: subprocess.Popen[str], *args: Any) -> dict[str, Any]:
        process.wait()
        return {
            "peak_rss_bytes": 0,
            "peak_footprint_bytes": 2 * run_version_matrix.GIB,
            "peak_spill_bytes": 0,
            "max_pressure": 1,
            "timed_out": False,
            "safety_abort": False,
            "memory_limit_abort": True,
        }

    state = {"load_1m": 1.0, "pressure_level": 1, "free_disk_gib": 100.0, "swap_out_bytes": 0}
    monkeypatch.setattr(run_version_matrix, "prepare_cell_environment", lambda *args, **kwargs: {})
    monkeypatch.setattr(run_version_matrix, "cell_command", lambda spec, cell: ["true"])
    monkeypatch.setattr(run_version_matrix, "host_state", lambda path: dict(state))
    monkeypatch.setattr(run_version_matrix, "monitor", stopped)

    record = run_version_matrix.run_cell(
        POLARS,
        run_version_matrix.Cell("tpch", "2.0.0", "A"),
        round_index=1,
        position=1,
        output_dir=tmp_path,
        repo_root=tmp_path,
        env={},
        log_path=tmp_path / "matrix.log",
        memory_limit_bytes=run_version_matrix.GIB,
    )

    assert record["outcome"] == "resource-policy-exceeded"
    assert record["memory_limit_abort"] is True
    assert record["host_safety_abort"] is False
    assert record["memory_limit_gib"] == 1.0


@pytest.mark.parametrize(("attempts", "recorded_stop"), [(1, False), (2, True)])
def test_a_resumed_matrix_retries_a_stopped_configuration_once_then_records_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attempts: int, recorded_stop: bool
) -> None:
    spec, qualification, ran = _resumable(monkeypatch, tmp_path)
    output_dir = tmp_path / "out"
    order = [cell.cell_id for cell in round_order(spec, 7, 1)]
    cells = [dict(zip(("benchmark", "version", "setup"), cell_id.split("/"))) for cell_id in order]
    done = [{"round": 1, **cell} for cell in cells[:2]]
    in_flight = {"round": 1, "position": 3, **cells[2], "started_at": "2026-12-05T00:00:00+00:00", "attempts": attempts}
    output_dir.mkdir()
    (output_dir / run_version_matrix.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "spec": spec.snapshot(),
                "shuffle_seed": 7,
                "first_round": 1,
                "rounds": 1,
                "pins": PINS,
                "host": {},
                "round_order": {},
                "records": done,
                "in_flight": in_flight,
                "complete": False,
            }
        ),
        encoding="utf-8",
    )

    manifest = run_version_matrix.run_polars_matrix(
        spec,
        output_dir=output_dir,
        repo_root=tmp_path / "repo",
        shuffle_seed=7,
        first_round=1,
        rounds=1,
        qualification=qualification,
        resume=True,
    )

    assert ran == [f"1:{cell_id}" for cell_id in order[3 if recorded_stop else 2 :]]
    assert [f"{r['benchmark']}/{r['version']}/{r['setup']}" for r in manifest["records"]] == order
    assert (manifest["records"][2].get("outcome") == "stopped-outside-runner") is recorded_stop
    assert "in_flight" not in manifest
    assert manifest["complete"] is True
    assert [(stop["position"], stop["reason"]) for stop in manifest["stops"]] == [(3, "stopped outside the runner")]


def test_a_pin_change_after_a_cell_is_recorded_as_a_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spec, qualification, ran = _resumable(monkeypatch, tmp_path)
    pins = iter([dict(PINS), {**PINS, "pyarrow": "changed"}])
    monkeypatch.setattr(run_version_matrix, "current_pins", lambda *args: next(pins))
    output_dir = tmp_path / "out"

    with pytest.raises(RuntimeError, match="pyarrow"):
        run_version_matrix.run_polars_matrix(
            spec,
            output_dir=output_dir,
            repo_root=tmp_path / "repo",
            shuffle_seed=7,
            first_round=1,
            rounds=1,
            qualification=qualification,
        )

    manifest = json.loads((output_dir / run_version_matrix.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert len(ran) == len(manifest["records"]) == 1
    (stop,) = manifest["stops"]
    assert stop["position"] == 1
    assert stop["reason"].startswith("after the cell: RuntimeError")


def test_quiet_host_waits_do_not_count_against_the_cell_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec, qualification, ran = _resumable(monkeypatch, tmp_path)
    clock = [0.0]
    monkeypatch.setattr(run_version_matrix, "mono_time", lambda: clock[0])
    monkeypatch.setattr(run_version_matrix, "elapsed_seconds", lambda start: clock[0] - start)

    def admit(spec: Any) -> dict[str, Any]:
        clock[0] += 1000.0
        return {"admitted": True}

    monkeypatch.setattr(run_version_matrix, "admit_quiet_host", admit)

    manifest = run_version_matrix.run_polars_matrix(
        spec,
        output_dir=tmp_path / "out",
        repo_root=tmp_path / "repo",
        shuffle_seed=7,
        first_round=1,
        rounds=2,
        qualification=qualification,
        deadline_s=100.0,
    )

    assert manifest["complete"] is True
    assert len(ran) == 2 * len(spec.cells())
    assert manifest["timing"] == {"setup_s": 0.0, "quiet_wait_s": 2000.0, "cells_s": 0.0}


def test_dataset_layout_records_parquet_row_groups_compression_and_manifest_digests(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table_dir = tmp_path / "tpch_sf10" / "lineitem"
    table_dir.mkdir(parents=True)
    pq.write_table(pa.table({"a": list(range(10))}), table_dir / "part-1.parquet", row_group_size=4, compression="zstd")
    (table_dir / "part-2.tbl").write_text("1|\n", encoding="utf-8")
    manifest = tmp_path / "tpch_sf10" / "_datagen_manifest.json"
    manifest.write_text("{}", encoding="utf-8")

    layout = {entry["path"]: entry for entry in run_version_matrix.dataset_layout(tmp_path)}

    assert set(layout) == {
        "tpch_sf10/_datagen_manifest.json",
        "tpch_sf10/lineitem/part-1.parquet",
        "tpch_sf10/lineitem/part-2.tbl",
    }
    parquet = layout["tpch_sf10/lineitem/part-1.parquet"]
    assert (parquet["rows"], parquet["row_groups"], parquet["compression"]) == (10, 3, "ZSTD")
    assert layout["tpch_sf10/_datagen_manifest.json"]["sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert layout["tpch_sf10/lineitem/part-2.tbl"]["bytes"] == 3


def test_the_quiet_host_gate_runs_once_per_round_not_per_invocation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec, qualification, ran = _resumable(monkeypatch, tmp_path)
    admissions: list[int] = []

    def admit(spec: Any) -> dict[str, Any]:
        admissions.append(len(ran))
        return {"admitted": True}

    monkeypatch.setattr(run_version_matrix, "admit_quiet_host", admit)

    run_version_matrix.run_polars_matrix(
        spec,
        output_dir=tmp_path / "out",
        repo_root=tmp_path / "repo",
        shuffle_seed=7,
        first_round=1,
        rounds=2,
        qualification=qualification,
    )

    per_round = len(spec.cells())
    assert admissions == [0, per_round]
    assert len(ran) == 2 * per_round


def _pressure(level: int, available_gib: float) -> HostPressure:
    return HostPressure(
        total_gib=16.0,
        available_gib=available_gib,
        swap_used_percent=0.0,
        pressure_level=level,
        memorystatus_level=None,
        disks=(),
        vms=None,
        load_average_5m=9.0,
    )


@pytest.mark.parametrize(("level", "available_gib", "passed"), [(1, 9.0, True), (2, 9.0, False), (1, 4.0, False)])
def test_each_invocation_checks_pressure_and_memory_but_not_load(
    level: int, available_gib: float, passed: bool
) -> None:
    spec = replace(_small_spec(), quiet_host=AdmissionPolicy(need_gib=8.0, max_load_ratio=0.2))

    check = run_version_matrix.check_invocation(spec, lambda: _pressure(level, available_gib))

    assert check is not None
    assert check["passed"] is passed
    assert run_version_matrix.check_invocation(_small_spec(), lambda: _pressure(level, available_gib)) is None


def test_a_configuration_that_fails_inside_the_runner_is_not_left_in_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec, qualification, _ = _resumable(monkeypatch, tmp_path)

    def failing_run_cell(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("could not install polars")

    monkeypatch.setattr(run_version_matrix, "run_cell", failing_run_cell)
    output_dir = tmp_path / "out"

    with pytest.raises(RuntimeError, match="could not install polars"):
        run_version_matrix.run_polars_matrix(
            spec,
            output_dir=output_dir,
            repo_root=tmp_path / "repo",
            shuffle_seed=7,
            first_round=1,
            rounds=1,
            qualification=qualification,
        )

    manifest = json.loads((output_dir / run_version_matrix.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert "in_flight" not in manifest
    assert manifest["records"] == []
    assert [stop["reason"] for stop in manifest["stops"]] == ["RuntimeError: could not install polars"]


def test_a_matrix_past_its_deadline_records_where_it_stopped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spec, qualification, ran = _resumable(monkeypatch, tmp_path)
    output_dir = tmp_path / "out"

    with pytest.raises(run_version_matrix.MatrixDeadlineReached):
        run_version_matrix.run_polars_matrix(
            spec,
            output_dir=output_dir,
            repo_root=tmp_path / "repo",
            shuffle_seed=7,
            first_round=1,
            rounds=1,
            qualification=qualification,
            deadline_s=0.0,
        )

    manifest = json.loads((output_dir / run_version_matrix.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert ran == []
    assert manifest["complete"] is False
    (stop,) = manifest["stops"]
    assert (stop["round"], stop["position"]) == (1, 1)
    assert stop["reason"].startswith("MatrixDeadlineReached")


def _admission(admitted: bool) -> AdmissionResult:
    pressure = HostPressure(
        total_gib=16.0,
        available_gib=9.0,
        swap_used_percent=0.0,
        pressure_level=1,
        memorystatus_level=None,
        disks=(),
        vms=None,
        load_average_5m=1.0,
    )
    return AdmissionResult(admitted, () if admitted else ("5-minute load average 9.0 above 0.1 x 20 CPUs",), pressure)


def test_a_quiet_host_study_waits_for_admission_and_records_it() -> None:
    spec = replace(_small_spec(), quiet_host=AdmissionPolicy(need_gib=8.0), quiet_wait_s=60.0)
    calls: list[float] = []

    def admit(
        policy: AdmissionPolicy, *, retry_window_seconds: float, retry_interval_seconds: float
    ) -> AdmissionResult:
        calls.append(retry_window_seconds)
        assert retry_interval_seconds == 15.0
        return _admission(True)

    admission = run_version_matrix.admit_quiet_host(spec, admit)

    assert calls == [60.0]
    assert admission is not None
    assert admission["admitted"] is True
    assert admission["load_average_5m"] == 1.0
    assert run_version_matrix.admit_quiet_host(_small_spec(), admit) is None


def test_a_quiet_host_study_stops_when_the_host_stays_busy() -> None:
    spec = replace(_small_spec(), quiet_host=AdmissionPolicy(), quiet_wait_s=60.0)

    with pytest.raises(run_version_matrix.QuietHostRefused, match="load average"):
        run_version_matrix.admit_quiet_host(spec, lambda policy, **kwargs: _admission(False))


def test_rounds_without_quiet_host_admission_do_not_qualify(tmp_path: Path) -> None:
    qualification_path = _qualification(tmp_path)
    spec = replace(
        _small_spec(hashlib.sha256(qualification_path.read_bytes()).hexdigest()), quiet_host=AdmissionPolicy()
    )
    records = _full_records(TIMINGS)
    for record in records:
        cell = (record["version"], record["setup"])
        if cell != ("2.0.0", "C"):
            record["round_admission"] = {"admitted": True}
        record["invocation_check"] = {"passed": cell != ("2.0.0", "B")}

    result = analyzer.analyze(spec, [_write_manifest(tmp_path, spec, records)], qualification_path)

    assert _cell(result, "2.0.0", "A")["qualified"] is True
    unadmitted = _cell(result, "2.0.0", "C")
    assert unadmitted["qualified"] is False
    assert "the round started without quiet-host admission" in json.dumps(unadmitted["reasons"])
    failed_check = _cell(result, "2.0.0", "B")
    assert failed_check["qualified"] is False
    assert "failed the pressure or memory check" in json.dumps(failed_check["reasons"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"shuffle_seed": 8}, "shuffle_seed"),
        ({"complete": True}, "already complete"),
        ({"pins": {**PINS, "benchbox_commit": "other"}}, "benchbox_commit"),
        ({"host": {"machine": "x86_64"}}, "host"),
    ],
)
def test_resume_refuses_a_matrix_recorded_with_other_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    spec, qualification, ran = _resumable(monkeypatch, tmp_path)
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    recorded = {
        "spec": spec.snapshot(),
        "shuffle_seed": 7,
        "first_round": 1,
        "rounds": 1,
        "pins": PINS,
        "host": {},
        "round_order": {},
        "records": [],
        "complete": False,
        **change,
    }
    (output_dir / run_version_matrix.MANIFEST_NAME).write_text(json.dumps(recorded), encoding="utf-8")

    with pytest.raises((ValueError, RuntimeError), match=message):
        run_version_matrix.run_polars_matrix(
            spec,
            output_dir=output_dir,
            repo_root=tmp_path / "repo",
            shuffle_seed=7,
            first_round=1,
            rounds=1,
            qualification=qualification,
            resume=True,
        )
    assert ran == []


def test_result_extraction_keeps_the_final_measured_iteration_and_requires_every_iteration() -> None:
    cell = next(
        item for item in POLARS.cells() if item.benchmark == "tpch" and item.setup == "C" and item.version == "2.0.0"
    )
    queries = [
        {"id": str(number), "stream": 0, "run_type": "warmup", "rows": 1, "ms": 1.0, "status": "SUCCESS"}
        for number in range(1, 23)
    ]
    queries += [
        {
            "id": str(number),
            "stream": 0,
            "iter": iteration,
            "run_type": "measurement",
            "rows": number,
            "ms": 10.0 * iteration,
            "status": "SUCCESS",
        }
        for iteration in (1, 2, 3)
        for number in range(1, 23)
    ]
    payload = {
        "platform": {
            "version": cell.version,
            "config": {
                "rechunk_effective": False,
                "engine_requested": "streaming",
                "collect_engine_argument": "streaming",
                "polars_runtime_package": "polars-runtime-32",
                "polars_runtime_version": cell.version,
            },
        },
        "summary": {"validation": "uncertain", "queries": {"total": 66, "failed": 0, "passed": 66}},
        "queries": queries,
    }

    extracted = runner.extract_result(payload, POLARS, cell)

    assert extracted["result_ok"] is True
    assert extracted["measured_iterations"] == 3
    assert extracted["queries"]["0:7"] == {"rows": 7, "status": "SUCCESS", "ms": 30.0}
    assert len(extracted["queries"]) == 22
    assert extracted["collect_engine_argument"] == "streaming"
    single = {
        **payload,
        "summary": {"validation": "uncertain", "queries": {"total": 22, "failed": 0, "passed": 22}},
        "queries": [query for query in queries if query.get("iter", 1) == 1],
    }
    assert runner.extract_result(single, POLARS, cell)["checks"]["iteration_count_matches"] is False
    short_first = [query for query in queries if not (query.get("iter") == 1 and query["id"] == "1")]
    uneven = {**payload, "queries": [*short_first, next(q for q in queries if q.get("iter") == 2 and q["id"] == "2")]}
    assert runner.extract_result(uneven, POLARS, cell)["checks"]["query_count_matches"] is False
    payload["platform"]["config"]["rechunk_effective"] = True
    assert runner.extract_result(payload, POLARS, cell)["result_ok"] is False


def test_result_extraction_reads_the_execution_engine_receipt() -> None:
    cell = next(
        item for item in POLARS.cells() if item.benchmark == "tpch" and item.setup == "C" and item.version == "2.0.0"
    )
    queries = [
        {"id": str(number), "stream": 0, "run_type": "measurement", "rows": number, "ms": 2.0, "status": "SUCCESS"}
        for number in range(1, 23)
    ]
    payload = {
        "platform": {
            "version": cell.version,
            "execution_engine": {
                "requested": "streaming",
                "applied": "streaming",
                "applied_class": "streaming",
                "applied_native": {"collect_kwargs": {"engine": "streaming"}},
                "resolution": "explicit",
                "observed": "not_captured",
                "observed_source": "none",
            },
            "config": {
                "rechunk_effective": False,
                "polars_runtime_package": "polars-runtime-32",
                "polars_runtime_version": cell.version,
            },
        },
        "summary": {"validation": "uncertain", "queries": {"total": 22, "failed": 0, "passed": 22}},
        "queries": queries,
    }

    extracted = runner.extract_result(payload, replace(POLARS, iterations=1), cell)

    assert extracted["result_ok"] is True
    assert extracted["engine_requested"] == "streaming"
    assert extracted["execution_engine"] == payload["platform"]["execution_engine"]
    assert extracted["collect_engine_argument"] == "streaming"


def test_analyzer_accepts_uncertain_status_only_with_clean_evidence_and_matching_counts(tmp_path: Path) -> None:
    accepted = _analyze(tmp_path, _full_records(TIMINGS))

    assert all(cell["qualified"] for cell in accepted["cells"])


def test_analyzer_rejects_a_cell_without_qualification_evidence(tmp_path: Path) -> None:
    result = _analyze(tmp_path, _full_records(TIMINGS), clean=False)

    cell = _cell(result, "2.0.0", "A")
    assert cell["qualified"] is False
    assert any("without clean qualification evidence" in reason for reason in cell["reasons"])
    assert cell["headline"] is None


def test_analyzer_accepts_a_passed_status_without_evidence_rows(tmp_path: Path) -> None:
    result = _analyze(tmp_path, _full_records(TIMINGS, validation="passed"), clean=False)

    assert all(cell["qualified"] for cell in result["cells"])


def test_analyzer_rejects_row_counts_that_disagree_with_the_reference(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        if record["version"] == "2.0.0" and record["setup"] == "B" and record["round"] == 2:
            record["queries"]["0:2"]["rows"] = 6

    result = _analyze(tmp_path, records)

    cell = _cell(result, "2.0.0", "B")
    assert cell["qualified"] is False
    assert any("row counts differ from the DuckDB reference: 0:2" in reason for reason in cell["reasons"])
    assert _cell(result, "2.0.0", "A")["qualified"] is True


@pytest.mark.parametrize(
    ("rows", "revision", "expected"),
    [
        (159, "limit-10-offset-1000", 0),
        (1005, "limit-10-offset-1000", 5),
        (2000, "limit-10-offset-1000", 10),
        (159, "rewritten-join-order", None),
        (None, "limit-10-offset-1000", None),
        (159, "unpaginated", 159),
    ],
)
def test_a_pagination_revision_derives_the_reference_row_count(
    rows: int | None, revision: str, expected: int | None
) -> None:
    assert analyze_version_matrix.revised_reference(rows, revision) == expected


def _revised(records: list[dict[str, Any]], revision: str, rows: int) -> list[dict[str, Any]]:
    for record in records:
        record["query_revisions"] = {"2": revision}
        record["queries"]["0:2"]["rows"] = rows
    return records


@pytest.mark.parametrize(("rows", "qualified"), [(1, True), (5, False)])
def test_a_revised_query_is_checked_against_its_derived_reference(tmp_path: Path, rows: int, qualified: bool) -> None:
    result = _analyze(tmp_path, _revised(_full_records(TIMINGS), "limit-2-offset-4", rows))

    assert all(cell["qualified"] is qualified for cell in result["cells"])


def test_a_revision_without_a_derivable_reference_fails_the_cell(tmp_path: Path) -> None:
    result = _analyze(tmp_path, _revised(_full_records(TIMINGS), "rewritten-join-order", 5))

    cell = _cell(result, "2.0.0", "A")
    assert cell["qualified"] is False
    assert "no reference can be derived for revised queries: 0:2 (rewritten-join-order)" in cell["reasons"][0]


def test_the_analyzer_reads_query_revisions_from_the_result_file_when_the_record_lacks_them(tmp_path: Path) -> None:
    records = _revised(_full_records(TIMINGS), "limit-2-offset-4", 1)
    for index, record in enumerate(records):
        del record["query_revisions"]
        record["result_path"] = f"results/{index}.json"
        path = tmp_path / record["result_path"]
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"benchmark": {"query_revisions": {"2": "limit-2-offset-4"}}}), encoding="utf-8")

    result = _analyze(tmp_path, records)

    assert all(cell["qualified"] for cell in result["cells"])


def test_analyzer_accepts_no_reference_status_only_with_clean_evidence(tmp_path: Path) -> None:
    records = _full_records(TIMINGS, validation="no_reference")
    clean, unclean = tmp_path / "clean", tmp_path / "unclean"
    clean.mkdir()
    unclean.mkdir()

    assert all(cell["qualified"] for cell in _analyze(clean, records)["cells"])
    rejected = _cell(_analyze(unclean, records, clean=False), "2.0.0", "A")
    assert any("validation no_reference without clean qualification evidence" in r for r in rejected["reasons"])


def _restream(tmp_path: Path, records: list[dict[str, Any]], stream: str, measured_streams: tuple[int, ...]) -> None:
    for index, record in enumerate(records):
        payload = {
            "queries": [
                {"id": key.split(":", 1)[1], "stream": measured, "run_type": "measurement", "rows": query["rows"]}
                for measured in measured_streams
                for key, query in record["queries"].items()
            ]
        }
        record["result_path"] = f"results/{index}.json"
        path = tmp_path / record["result_path"]
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        record["queries"] = {
            f"{stream}:{key.split(':', 1)[1]}": {**query, "rows": 99} for key, query in record["queries"].items()
        }


def test_row_counts_come_from_the_iteration_on_the_reference_stream(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        if record["version"] == "2.0.0" and record["setup"] == "B" and record["round"] == 2:
            record["queries"]["0:2"]["rows"] = 6
    _restream(tmp_path, records, "3", (0, 3))

    result = _analyze(tmp_path, records)

    assert _cell(result, "2.0.0", "A")["qualified"] is True
    rejected = _cell(result, "2.0.0", "B")
    assert any("row counts differ from the DuckDB reference: 0:2" in r for r in rejected["reasons"])


def test_without_an_iteration_on_the_reference_stream_the_final_iteration_is_compared(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    _restream(tmp_path, records, "3", (3,))

    result = _analyze(tmp_path, records)

    assert not any(cell["qualified"] for cell in result["cells"])
    assert "row counts differ from the DuckDB reference: 0:1, 0:2" in _cell(result, "2.0.0", "A")["reasons"][0]


def test_several_measured_streams_are_not_folded_onto_one_reference_stream(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        record["queries"]["3:1"] = record["queries"].pop("0:1")

    result = _analyze(tmp_path, records)

    assert not any(cell["qualified"] for cell in result["cells"])


def test_analyzer_rejects_cells_with_rechunk_effective_true_or_wrong_status(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        if record["version"] == "1.31.0":
            record["rechunk_effective"] = True
        if record["version"] == "2.0.0" and record["setup"] == "C":
            record["validation"] = "failed"

    result = _analyze(tmp_path, records)

    assert any("rechunk_effective" in reason for reason in _cell(result, "1.31.0", "A")["reasons"])
    assert any("validation status failed" in reason for reason in _cell(result, "2.0.0", "C")["reasons"])


def test_analyzer_reads_the_execution_engine_receipt(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        record["execution_engine"] = {"requested": record.pop("engine_requested")}

    accepted = _analyze(tmp_path, records)

    assert all(cell["qualified"] for cell in accepted["cells"])
    broken = _full_records(TIMINGS)
    for record in broken:
        record["execution_engine"] = {"requested": "streaming"}
    rejected = _analyze(tmp_path, broken)

    assert any("engine_requested streaming" in reason for cell in rejected["cells"] for reason in cell["reasons"])


def test_analyzer_keeps_known_divergences_out_of_the_common_subset(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        record["queries"]["0:2"]["rows"] = 9
    divergences = {"tpch": {"0:2": {"reference": 5, "observed": 9}}}

    result = _analyze(tmp_path, records, divergences=divergences)

    cell = _cell(result, "1.31.0", "A")
    assert cell["qualified"] is True
    assert cell["common_query_exclusions"] == ["0:2"]
    assert cell["headline"]["full_ms"]["median"] == 101.0
    assert cell["headline"]["common_ms"]["median"] == 50.5


def test_a_query_with_a_known_divergence_also_accepts_the_reference_count(tmp_path: Path) -> None:
    divergences = {"tpch": {"0:2": {"reference": 5, "observed": 9}}}

    result = _analyze(tmp_path, _full_records(TIMINGS), divergences=divergences)

    assert all(cell["qualified"] for cell in result["cells"])


def test_analyzer_excluded_outcomes_are_reported_but_not_compared(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        if record["version"] == "2.0.0" and record["setup"] == "B":
            record["outcome"] = "resource-policy-exceeded"

    result = _analyze(tmp_path, records)

    cell = _cell(result, "2.0.0", "B")
    assert cell["qualified"] is False
    assert cell["headline"] is None
    assert not any(item["setup"] == "B" for item in result["comparisons"])


def test_analyzer_output_has_medians_ranges_speedups_movers_and_comparison_count(tmp_path: Path) -> None:
    result = _analyze(tmp_path, _full_records(TIMINGS))

    headline = _cell(result, "2.0.0", "C")["headline"]["common_ms"]
    assert headline == {"median": 105.0, "min": 90.0, "max": 120.0}
    assert result["comparison_count"] == 4
    by_key = {(item["version"], item["setup"], item["baseline_frame"]): item for item in result["comparisons"]}
    assert by_key[("2.0.0", "A", "oldest")]["speedup"] == pytest.approx(101.0 / 51.0)
    assert by_key[("1.31.0", "A", "reference")]["speedup"] == pytest.approx(51.0 / 101.0)
    assert by_key[("2.0.0", "B", "oldest")]["baseline_setup"] == "A"
    movers = {(item["version"], item["setup"]) for item in result["candidate_movers"]}
    assert movers == {("1.31.0", "A"), ("2.0.0", "A")}
    assert by_key[("2.0.0", "B", "oldest")]["ranges_overlap"] is False
    assert by_key[("2.0.0", "B", "oldest")]["candidate_mover"] is False
    assert by_key[("2.0.0", "C", "oldest")]["ranges_overlap"] is True
    assert by_key[("2.0.0", "C", "oldest")]["candidate_mover"] is False


def test_comparisons_include_the_adjacent_previous_version() -> None:
    def cell(version: str, median: float) -> dict[str, Any]:
        timing = {"median": median, "min": median - 1, "max": median + 1}
        return {
            "benchmark": "tpch",
            "version": version,
            "setup": "A",
            "qualified": True,
            "headline": {"common_ms": timing},
        }

    cells = [cell("1.44.2", 200.0), cell("2.1.0", 100.0), cell("2.2.0", 80.0)]

    comparisons = analyze_version_matrix.compare_cells(POLARS_22, cells)

    frames = {(item["version"], item["baseline_frame"]): item for item in comparisons}
    assert set(frames) == {("2.1.0", "oldest"), ("2.2.0", "oldest"), ("2.2.0", "previous")}
    assert frames[("2.2.0", "previous")]["baseline_version"] == "2.1.0"
    assert frames[("2.2.0", "previous")]["speedup"] == pytest.approx(100.0 / 80.0)


def test_cross_engine_fallbacks_are_never_candidate_movers_and_previous_never_falls_back() -> None:
    def cell(version: str, setup: str, median: float) -> dict[str, Any]:
        timing = {"median": median, "min": median - 1, "max": median + 1}
        return {
            "benchmark": "tpch",
            "version": version,
            "setup": setup,
            "qualified": True,
            "headline": {"common_ms": timing},
        }

    cells = [cell("1.44.2", "A", 200.0), cell("2.1.0", "A", 100.0), cell("2.2.0", "B", 50.0)]

    comparisons = analyze_version_matrix.compare_cells(POLARS_22, cells)

    by_frame = {item["baseline_frame"]: item for item in comparisons if item["version"] == "2.2.0"}
    assert set(by_frame) == {"oldest"}
    assert by_frame["oldest"]["baseline_setup"] == "A"
    assert by_frame["oldest"]["ranges_overlap"] is False
    assert by_frame["oldest"]["candidate_mover"] is False


def test_analyzer_refuses_a_qualification_file_that_differs_from_the_spec(tmp_path: Path) -> None:
    qualification_path = _qualification(tmp_path)
    spec = _small_spec("0" * 64)

    with pytest.raises(ValueError, match="differs from the spec hash"):
        analyzer.load_qualification(qualification_path, spec)


def test_analyzer_refuses_duplicate_or_missing_rounds(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)

    with pytest.raises(ValueError, match="does not have exactly rounds"):
        _analyze(tmp_path, records[:-1])
    with pytest.raises(ValueError, match="duplicate record"):
        _analyze(tmp_path, [*records, records[0]])


def test_shared_runner_serves_the_polars_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    from scripts import run_version_matrix as shared_runner

    assert shared_runner.main(["--engine", "polars", "--output-dir", "unused", "--shuffle-seed", "1", "--dry-run"]) == 0

    assert capsys.readouterr().out.splitlines() == GOLDEN_DRY_RUN.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("benchmarks", [None, ["ssb", "clickbench"]])
def test_shared_analyzer_serves_the_polars_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, benchmarks: list[str] | None
) -> None:
    from scripts import analyze_version_matrix as shared_analyzer
    from scripts.version_matrix_specs import SPECS

    ran = POLARS.select(benchmarks) if benchmarks else POLARS
    records = []
    for cell in ran.cells():
        for index in (1, 2, 3):
            record = _record(index, cell.version, cell.setup, 100.0)
            record["benchmark"] = cell.benchmark
            records.append(record)
    rows = [
        {"version": cell.version, "setup": cell.setup, "benchmark": cell.benchmark, "clean": True}
        for cell in POLARS.cells()
    ]
    reference = {benchmark: {"0:1": 4, "0:2": 5} for benchmark in POLARS.benchmark_ids}
    qualification_path = tmp_path / "qualification.json"
    qualification_path.write_text(
        json.dumps({"scale_factor": 10.0, "eligibility": rows, "reference": {"row_counts": reference}}),
        encoding="utf-8",
    )
    spec = replace(POLARS, qualification_sha256=hashlib.sha256(qualification_path.read_bytes()).hexdigest())
    manifest_path = _write_manifest(tmp_path, spec.select(ran.benchmark_ids), records)
    monkeypatch.setitem(SPECS, "polars", spec)
    output_dir = tmp_path / "out"

    assert (
        shared_analyzer.main(
            [
                "--engine",
                "polars",
                str(manifest_path),
                "--qualification",
                str(qualification_path),
                "--output-dir",
                str(output_dir),
                *[argument for name in benchmarks or () for argument in ("--benchmark", name)],
            ]
        )
        == 0
    )

    result = json.loads((output_dir / "polars-version-matrix-analysis.json").read_text(encoding="utf-8"))
    assert result["comparison_count"] == len(result["comparisons"])
    assert all(cell["qualified"] for cell in result["cells"])
    assert {cell["benchmark"] for cell in result["cells"]} == set(ran.benchmark_ids)
    assert (output_dir / "polars-version-matrix-comparisons.csv").is_file()


def test_december_spec_snapshot_is_unchanged() -> None:
    assert POLARS.snapshot() == DECEMBER_SNAPSHOT
    assert SPECS["polars"] is POLARS
    assert POLARS_STUDIES["polars"] is POLARS


def test_the_second_study_compares_the_three_versions_in_the_three_setups() -> None:
    assert SPECS["polars-22"] is POLARS_22
    assert POLARS_22.versions == ("1.44.2", "2.1.0", "2.2.0")
    assert POLARS_22.setups == {
        "A": ("1.44.2", "2.1.0", "2.2.0"),
        "B": ("2.1.0", "2.2.0"),
        "C": ("1.44.2", "2.1.0", "2.2.0"),
    }
    assert POLARS_22.reference_version == "1.44.2"
    assert POLARS_22.expected_queries == POLARS.expected_queries
    assert POLARS_22.qualification_sha256 is None
    assert POLARS_22.snapshot() != POLARS.snapshot()


def test_the_two_studies_do_not_share_output_names() -> None:
    assert POLARS.analysis_stem != POLARS_22.analysis_stem
    december = {POLARS.bundle_filename(b, v) for b in POLARS.benchmark_ids for v in POLARS.versions}
    second = {POLARS_22.bundle_filename(b, v) for b in POLARS_22.benchmark_ids for v in POLARS_22.versions}
    assert december.isdisjoint(second)


def test_the_runner_defaults_to_the_december_spec_and_selects_the_second_study(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert runner.main(["--output-dir", "unused", "--shuffle-seed", "1", "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == GOLDEN_DRY_RUN.read_text(encoding="utf-8").splitlines()

    assert runner.main(["--study", "polars-22", "--output-dir", "unused", "--shuffle-seed", "1", "--dry-run"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("# 3 rounds x 32 cells = 96 invocations")
    assert not any("polars==2.0.0" in line or "polars==1.31.0" in line for line in lines)
    assert any("polars==2.2.0" in line for line in lines)


def test_the_analyzer_writes_the_second_study_under_its_own_names(tmp_path: Path) -> None:
    records = [
        {**_record(index, cell.version, cell.setup, 100.0), "benchmark": cell.benchmark}
        for cell in POLARS_22.cells()
        for index in (1, 2, 3)
    ]
    rows = [
        {"version": c.version, "setup": c.setup, "benchmark": c.benchmark, "clean": True} for c in POLARS_22.cells()
    ]
    reference = {benchmark: {"0:1": 4, "0:2": 5} for benchmark in POLARS_22.benchmark_ids}
    qualification = tmp_path / "qualification.json"
    qualification.write_text(
        json.dumps(
            {
                "scale_factor": 10.0,
                "eligibility": rows,
                "reference": {"row_counts": reference},
                "probe": {"benchbox_commit": COMMIT},
            }
        ),
        encoding="utf-8",
    )
    recorded = {"sha256": hashlib.sha256(qualification.read_bytes()).hexdigest(), "benchbox_commit": COMMIT}
    manifest = _write_manifest(tmp_path, POLARS_22, records, qualification=recorded, pins=BOUND_PINS)
    out = tmp_path / "out"

    assert (
        analyzer.main(
            ["--study", "polars-22", str(manifest), "--qualification", str(qualification), "--output-dir", str(out)]
        )
        == 0
    )

    assert sorted(path.name for path in out.iterdir()) == [
        "polars-22-version-matrix-analysis.json",
        "polars-22-version-matrix-comparisons.csv",
    ]


def _bound_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, head: str, dirty: str = "") -> dict[str, Any]:
    _, _, ran = _resumable(monkeypatch, tmp_path)
    qualification = _qualification(tmp_path, commit=COMMIT)
    monkeypatch.setattr(
        run_version_matrix,
        "_git",
        lambda repo_root, *arguments: dirty if arguments[0] == "status" else head,
    )
    spec = _bound_spec()
    manifest = run_version_matrix.run_polars_matrix(
        spec,
        output_dir=tmp_path / "out",
        repo_root=tmp_path / "repo",
        shuffle_seed=7,
        first_round=1,
        rounds=1,
        qualification=qualification,
    )
    assert len(ran) == len(spec.cells())
    return manifest


def test_the_runner_records_the_qualification_hash_and_commit_in_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _bound_run(tmp_path, monkeypatch, head=COMMIT)

    assert manifest["qualification"] == {
        "sha256": hashlib.sha256((tmp_path / "qualification.json").read_bytes()).hexdigest(),
        "benchbox_commit": COMMIT,
    }
    assert (tmp_path / "out" / "qualification.json").is_file()


def test_the_runner_refuses_a_qualification_gated_at_another_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="gated at commit"):
        _bound_run(tmp_path, monkeypatch, head="f" * 40)

    assert not (tmp_path / "out" / run_version_matrix.MANIFEST_NAME).exists()


def test_the_runner_refuses_a_dirty_checkout_before_checking_the_qualification_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="uncommitted changes"):
        _bound_run(tmp_path, monkeypatch, head=COMMIT, dirty=" M scripts/run_version_matrix.py")


def test_the_december_spec_still_requires_its_pinned_qualification_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qualification = _qualification(tmp_path)
    _resumable(monkeypatch, tmp_path)

    with pytest.raises(ValueError, match="differs from the spec"):
        run_version_matrix.run_polars_matrix(
            _small_spec("0" * 64),
            output_dir=tmp_path / "out",
            repo_root=tmp_path / "repo",
            shuffle_seed=7,
            first_round=1,
            rounds=1,
            qualification=qualification,
        )


def test_resume_refuses_a_different_qualification_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resumable(monkeypatch, tmp_path)
    qualification = _qualification(tmp_path, commit=COMMIT)
    monkeypatch.setattr(
        run_version_matrix, "_git", lambda repo_root, *arguments: "" if arguments[0] == "status" else COMMIT
    )
    spec = _bound_spec()
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    (output_dir / run_version_matrix.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "spec": spec.snapshot(),
                "qualification": {"sha256": "0" * 64, "benchbox_commit": COMMIT},
                "shuffle_seed": 7,
                "first_round": 1,
                "rounds": 1,
                "pins": PINS,
                "host": {},
                "round_order": {},
                "records": [],
                "complete": False,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="qualification differs"):
        run_version_matrix.run_polars_matrix(
            spec,
            output_dir=output_dir,
            repo_root=tmp_path / "repo",
            shuffle_seed=7,
            first_round=1,
            rounds=1,
            qualification=qualification,
            resume=True,
        )


def _bound_analysis(tmp_path: Path, recorded: dict[str, Any] | None) -> dict[str, Any]:
    qualification_path = _qualification(tmp_path, commit=COMMIT)
    spec = _bound_spec()
    digest = hashlib.sha256(qualification_path.read_bytes()).hexdigest()
    manifest = _write_manifest(
        tmp_path,
        spec,
        _full_records(TIMINGS),
        qualification=recorded or {"sha256": digest, "benchbox_commit": COMMIT},
        pins=BOUND_PINS,
    )
    return analyzer.analyze(spec, [manifest], qualification_path)


def test_the_analyzer_accepts_the_qualification_file_the_manifest_recorded(tmp_path: Path) -> None:
    result = _bound_analysis(tmp_path, None)

    assert all(cell["qualified"] for cell in result["cells"])


@pytest.mark.parametrize(
    ("recorded", "message"),
    [
        ({"sha256": "0" * 64, "benchbox_commit": COMMIT}, "differs from the hash"),
        ({"sha256": "", "benchbox_commit": COMMIT}, "differs from the hash"),
    ],
)
def test_the_analyzer_rejects_a_qualification_file_that_differs_from_the_manifest(
    tmp_path: Path, recorded: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _bound_analysis(tmp_path, recorded)


def test_the_analyzer_rejects_a_manifest_that_recorded_no_qualification(tmp_path: Path) -> None:
    qualification_path = _qualification(tmp_path, commit=COMMIT)
    spec = _bound_spec()
    manifest = _write_manifest(tmp_path, spec, _full_records(TIMINGS))

    with pytest.raises(ValueError, match="differs from the hash"):
        analyzer.analyze(spec, [manifest], qualification_path)


def test_runs_that_started_above_normal_pressure_are_listed_without_changing_their_outcome(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        record["pressure_before"] = 1
    elevated = next(r for r in records if (r["version"], r["setup"], r["round"]) == ("2.0.0", "B", 2))
    elevated["pressure_before"] = 2
    critical = next(r for r in records if (r["version"], r["setup"], r["round"]) == ("2.0.0", "A", 3))
    critical["pressure_before"] = 4

    result = _analyze(tmp_path, records)

    assert _cell(result, "2.0.0", "B")["started_at_elevated_pressure"] == [{"round": 2, "pressure_before": 2}]
    assert "started_at_elevated_pressure" not in _cell(result, "1.31.0", "A")
    assert result["started_at_elevated_pressure"] == [
        {"benchmark": "tpch", "version": "2.0.0", "setup": "A", "round": 3, "pressure_before": 4},
        {"benchmark": "tpch", "version": "2.0.0", "setup": "B", "round": 2, "pressure_before": 2},
    ]
    assert all(cell["qualified"] for cell in result["cells"])


def test_a_matrix_without_elevated_pressure_has_no_pressure_section(tmp_path: Path) -> None:
    records = _full_records(TIMINGS)
    for record in records:
        record["pressure_before"] = 1

    result = _analyze(tmp_path, records)

    assert "started_at_elevated_pressure" not in result


def test_the_analyzer_rejects_a_manifest_that_ran_at_another_commit_than_the_qualification(tmp_path: Path) -> None:
    qualification_path = _qualification(tmp_path, commit=COMMIT)
    spec = _bound_spec()
    recorded = {"sha256": hashlib.sha256(qualification_path.read_bytes()).hexdigest(), "benchbox_commit": COMMIT}
    manifest = _write_manifest(tmp_path, spec, _full_records(TIMINGS), qualification=recorded)

    with pytest.raises(ValueError, match="ran at a commit other than"):
        analyzer.analyze(spec, [manifest], qualification_path)


def test_the_analyzer_rejects_a_qualification_file_without_a_commit(tmp_path: Path) -> None:
    qualification_path = _qualification(tmp_path)
    spec = _bound_spec()
    recorded = {"sha256": hashlib.sha256(qualification_path.read_bytes()).hexdigest(), "benchbox_commit": None}
    manifest = _write_manifest(tmp_path, spec, _full_records(TIMINGS), qualification=recorded)

    with pytest.raises(ValueError, match="qualification commit differs"):
        analyzer.analyze(spec, [manifest], qualification_path)
