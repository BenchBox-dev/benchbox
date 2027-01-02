from __future__ import annotations

import copy
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from scripts.measure_seed_plan_capture import (
    VIEWER_BYTE_CAP,
    assess_pair,
    build_report,
    find_companion,
    main,
    measure_companion,
    measure_sample,
)

from .test_verify_seed_intake import FIXTURE, current_plans

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PASSING = {"within_byte_cap": True, "has_viewable_plans": True, "complete_capture": True, "verified": True}


def _companion(path: Path) -> Path:
    payload = {
        "capture_failures": 1,
        "truncated": False,
        "queries": {
            "1#0": {"fingerprint": "a", "capture_time_ms": 10.5},
            "2#0": {"fingerprint": "a", "capture_time_ms": 4.5},
            "3#0": {"fingerprint": "b", "fingerprint_varied": True, "capture_time_ms": 5.0},
            "4#0": {"plan": "text"},
        },
        "errors": [{"query_id": "5", "error": "boom"}],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _two_run_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    primary = json.loads(FIXTURE.read_bytes())
    plans = current_plans()
    primary["queries"] += [dict(row, run=2) for row in copy.deepcopy(primary["queries"])]
    plans["queries"].update({f"{key}:2": copy.deepcopy(entry) for key, entry in list(plans["queries"].items())})
    return primary, plans


def _write(path: Path, plans: dict[str, Any], *, pad_to: int | None = None) -> Path:
    text = json.dumps(plans)
    path.write_text(text + " " * ((pad_to or len(text)) - len(text)), encoding="utf-8")
    return path


def test_measure_companion_counts_entries_rates_and_errors(tmp_path: Path) -> None:
    path = _companion(tmp_path / "run.plans.json")
    measured = measure_companion(path)
    assert measured["companion_bytes"] == path.stat().st_size
    assert measured["serialized_entries"] == 4
    assert measured["fingerprinted_entries"] == 3
    assert measured["distinct_fingerprints"] == 2
    assert measured["fingerprint_duplicate_rate"] == pytest.approx(1 / 3, abs=1e-5)
    assert measured["fingerprint_variation_rate"] == 0.25
    assert measured["capture_error_entries"] == 1
    assert measured["capture_failures"] == 1
    assert measured["capture_time_ms_total"] == 20.0


def test_two_run_power_companion_passes_every_sample_gate(tmp_path: Path) -> None:
    primary, plans = _two_run_pair()
    sample = assess_pair(primary, _write(tmp_path / "run.plans.json", plans))
    assert sample["serialized_entries"] == 44
    assert {gate: sample[gate] for gate in PASSING} == PASSING
    assert "verification_error" not in sample


@pytest.mark.parametrize(("size", "accepted"), [(VIEWER_BYTE_CAP, True), (VIEWER_BYTE_CAP + 1, False)])
def test_byte_cap_is_inclusive_on_the_final_file(tmp_path: Path, size: int, accepted: bool) -> None:
    primary, plans = _two_run_pair()
    sample = assess_pair(primary, _write(tmp_path / "run.plans.json", plans, pad_to=size))
    assert sample["companion_bytes"] == size
    assert sample["within_byte_cap"] is accepted
    assert sample["verified"] is True


def _drop_second_run_plan(plans: dict[str, Any]) -> None:
    del plans["queries"]["Q5#0:power:2"]


def _claim_another_run(plans: dict[str, Any]) -> None:
    plans["run_id"] = "another-run"


def _add_throughput_plan(plans: dict[str, Any]) -> None:
    plans["queries"]["Q1#1:throughput:2"] = plans["queries"]["Q1#0:power"]


@pytest.mark.parametrize("damage", [_drop_second_run_plan, _claim_another_run, _add_throughput_plan])
def test_incomplete_wrong_run_or_out_of_scope_companion_is_not_verified(tmp_path: Path, damage: Any) -> None:
    primary, plans = _two_run_pair()
    primary["config"]["plan_capture_scope"] = "power"
    damage(plans)
    sample = assess_pair(primary, _write(tmp_path / "run.plans.json", plans))
    assert sample["verified"] is False
    assert sample["verification_error"]


def test_truncated_companion_has_no_viewable_plans(tmp_path: Path) -> None:
    primary, plans = _two_run_pair()
    plans["truncated"] = True
    sample = assess_pair(primary, _write(tmp_path / "run.plans.json", plans))
    assert sample["has_viewable_plans"] is False
    assert sample["verified"] is False


def test_sample_without_a_companion_fails_every_gate(tmp_path: Path) -> None:
    sample = measure_sample(tmp_path / "missing", tmp_path / "staged")
    assert sample["companion_present"] is False
    assert not any(sample[gate] for gate in PASSING)


def test_sample_from_a_busy_hosted_runner_is_staged_then_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BENCHBOX_MACHINE_ID_SALT", "unit-test-salt")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("SEED_STATUS_FILE", raising=False)
    results = tmp_path / "results"
    results.mkdir()
    primary = json.loads(FIXTURE.read_text(encoding="utf-8"))
    primary["environment"].update(cpu_count=4, host_load={"start": {"load_average": [9.0, 9.0, 9.0]}})
    _write(results / FIXTURE.name, primary)
    _write(results / FIXTURE.with_suffix(".plans.json").name, current_plans())
    sample = measure_sample(results, tmp_path / "staged")
    assert sample["serialized_entries"] == 22
    assert {gate: sample[gate] for gate in PASSING} == PASSING
    kept = Path(sample["staged_companion"])
    assert kept.parent == tmp_path / "staged"
    assert kept.stat().st_size == sample["companion_bytes"]


def test_sample_whose_primary_result_is_missing_is_not_verified(tmp_path: Path) -> None:
    shutil.copy(FIXTURE.with_suffix(".plans.json"), tmp_path / "run.plans.json")
    sample = measure_sample(tmp_path, tmp_path / "staged")
    assert sample["verified"] is False
    assert sample["verification_error"].startswith("staging failed")


def test_build_report_flags_overhead() -> None:
    assert build_report("c", [100.0], [105.0], [PASSING])["qualifies"] is True
    slow = build_report("c", [100.0], [111.0], [PASSING])
    assert slow["median_added_wall_percent"] == 11.0
    assert slow["within_overhead_limit"] is False
    assert slow["qualifies"] is False


@pytest.mark.parametrize("failing", [0, 1, 2])
@pytest.mark.parametrize("gate", sorted(PASSING))
def test_one_failing_capture_on_sample_disqualifies_the_report(failing: int, gate: str) -> None:
    samples = [dict(PASSING) for _ in range(3)]
    samples[failing][gate] = False
    report = build_report("c", [100.0] * 3, [101.0] * 3, samples)
    assert report["within_overhead_limit"] is True
    assert report[gate] is False
    assert report["qualifies"] is False
    assert report["capture_on_samples"] == samples


def test_build_report_requires_one_companion_measurement_per_sample() -> None:
    with pytest.raises(ValueError, match="every capture-on sample"):
        build_report("c", [100.0] * 3, [101.0] * 3, [PASSING])


def test_unmeasurable_overhead_fails_the_gate_safely() -> None:
    report = build_report("c", [0.0], [5.0], [PASSING])
    assert report["median_added_wall_percent"] is None
    assert report["within_overhead_limit"] is False
    assert report["qualifies"] is False


def test_find_companion_picks_newest(tmp_path: Path) -> None:
    older = _companion(tmp_path / "old.plans.json")
    newer = _companion(tmp_path / "new.plans.json")
    older.touch()
    newer.touch()
    os.utime(older, (1, 1))
    assert find_companion(tmp_path) == newer
    assert find_companion(tmp_path / "missing") is None


def _main(tmp_path: Path, results_dirs: list[str]) -> Path:
    out = tmp_path / "out" / "report.json"
    arguments = ["--cell", "tpcds / duckdb / sf1", "--wall-seconds-off", "10", "10", "10"]
    arguments += ["--wall-seconds-on", "10.5", "10.2", "12", "--results-dir", *results_dirs, "--output", str(out)]
    assert main(arguments) == 0
    return out


def test_main_writes_report_for_every_sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    report = json.loads(_main(tmp_path, [str(tmp_path / f"on-{n}") for n in (1, 2, 3)]).read_text(encoding="utf-8"))
    assert report["samples"] == 3
    assert report["added_wall_percent_per_sample"] == [5.0, 2.0, 20.0]
    assert report["median_added_wall_percent"] == 5.0
    assert report["within_overhead_limit"] is True
    assert [sample["companion_present"] for sample in report["capture_on_samples"]] == [False, False, False]
    assert report["qualifies"] is False


def test_main_refuses_fewer_results_directories_than_samples(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _main(tmp_path, [str(tmp_path)])


def test_overhead_gate_uses_the_median_of_paired_samples() -> None:
    samples = [PASSING] * 3
    outlier = build_report("c", [100.0, 100.0, 100.0], [101.0, 103.0, 150.0], samples)
    assert outlier["added_wall_percent_per_sample"] == [1.0, 3.0, 50.0]
    assert outlier["median_added_wall_percent"] == 3.0
    assert outlier["within_overhead_limit"] is True
    assert outlier["qualifies"] is True

    slow = build_report("c", [100.0, 100.0, 100.0], [101.0, 115.0, 120.0], samples)
    assert slow["median_added_wall_percent"] == 15.0
    assert slow["qualifies"] is False
