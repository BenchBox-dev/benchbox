from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.measure_seed_plan_capture import build_report, find_companion, main, measure_companion

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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


def test_measure_companion_counts_iteration_variants(tmp_path: Path) -> None:
    path = tmp_path / "run.plans.json"
    path.write_text(
        json.dumps({"queries": {"1#0:power:i1": {"fingerprint": "a"}, "1#0:power:i3": {"fingerprint": "b"}}})
    )
    assert measure_companion(path)["fingerprint_variation_rate"] == 1


def test_build_report_flags_overhead_and_byte_cap(tmp_path: Path) -> None:
    companion = _companion(tmp_path / "run.plans.json")
    report = build_report("tpch / duckdb / sf1.0", [100.0], [105.0], companion)
    assert report["median_added_wall_percent"] == 5.0
    assert report["within_overhead_limit"] is True
    assert report["within_byte_cap"] is True
    assert report["complete_capture"] is False
    assert report["qualifies"] is False

    payload = json.loads(companion.read_text(encoding="utf-8"))
    payload.update(capture_failures=0, errors=[])
    companion.write_text(json.dumps(payload), encoding="utf-8")
    assert build_report("c", [100.0], [105.0], companion)["qualifies"] is True
    assert build_report("c", [100.0], [111.0], companion)["qualifies"] is False


def test_build_report_without_companion_never_qualifies_even_within_overhead() -> None:
    report = build_report("c", [100.0], [101.0], None)
    assert report["within_overhead_limit"] is True
    assert report["within_byte_cap"] is False
    assert report["qualifies"] is False


@pytest.mark.parametrize(
    "payload", [{"queries": {}, "errors": [{"query_id": "1"}]}, {"queries": {"1#0": {}}, "truncated": True}]
)
def test_build_report_does_not_qualify_empty_or_truncated_companions(tmp_path: Path, payload: dict) -> None:
    companion = tmp_path / "run.plans.json"
    companion.write_text(json.dumps(payload), encoding="utf-8")
    report = build_report("c", [100.0], [101.0], companion)
    assert report["within_byte_cap"] is True
    assert report["has_viewable_plans"] is False
    assert report["qualifies"] is False


def test_build_report_without_companion_fails_overhead_gate_safely() -> None:
    report = build_report("c", [0.0], [5.0], None)
    assert report["companion_present"] is False
    assert report["median_added_wall_percent"] is None
    assert report["within_overhead_limit"] is False
    assert "companion_bytes" not in report


def test_find_companion_picks_newest(tmp_path: Path) -> None:
    older = _companion(tmp_path / "old.plans.json")
    newer = _companion(tmp_path / "new.plans.json")
    older.touch()
    newer.touch()
    os.utime(older, (1, 1))
    assert find_companion(tmp_path) == newer
    assert find_companion(tmp_path / "missing") is None


def test_main_writes_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _companion(tmp_path / "run.plans.json")
    out = tmp_path / "out" / "report.json"
    code = main(
        [
            "--cell",
            "tpcds / duckdb / sf1",
            "--wall-seconds-off",
            "10",
            "10",
            "10",
            "--wall-seconds-on",
            "10.5",
            "10.2",
            "12",
            "--results-dir",
            str(tmp_path),
            "--output",
            str(out),
        ]
    )
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["serialized_entries"] == 4
    assert report["samples"] == 3
    assert report["added_wall_percent_per_sample"] == [5.0, 2.0, 20.0]
    assert report["median_added_wall_percent"] == 5.0
    assert report["within_overhead_limit"] is True


def test_overhead_gate_uses_the_median_of_paired_samples(tmp_path: Path) -> None:
    companion = _companion(tmp_path / "run.plans.json")
    payload = json.loads(companion.read_text(encoding="utf-8"))
    payload.update(capture_failures=0, errors=[])
    companion.write_text(json.dumps(payload), encoding="utf-8")

    outlier = build_report("c", [100.0, 100.0, 100.0], [101.0, 103.0, 150.0], companion)
    assert outlier["added_wall_percent_per_sample"] == [1.0, 3.0, 50.0]
    assert outlier["median_added_wall_percent"] == 3.0
    assert outlier["within_overhead_limit"] is True
    assert outlier["qualifies"] is True

    slow = build_report("c", [100.0, 100.0, 100.0], [101.0, 115.0, 120.0], companion)
    assert slow["median_added_wall_percent"] == 15.0
    assert slow["within_overhead_limit"] is False
    assert slow["qualifies"] is False


def test_unpaired_wall_times_are_rejected() -> None:
    with pytest.raises(ValueError, match="paired"):
        build_report("c", [100.0, 100.0], [101.0], None)


@pytest.mark.parametrize(("marker", "omitted"), [(None, False), (True, True)])
def test_report_says_whether_the_raw_text_fallback_fired(tmp_path: Path, marker: object, omitted: bool) -> None:
    companion = tmp_path / "run.plans.json"
    payload: dict = {"queries": {"1#0:power": {"fingerprint": "a"}}}
    if marker is not None:
        payload["raw_explain_omitted"] = marker
    companion.write_text(json.dumps(payload), encoding="utf-8")

    report = build_report("c", [100.0], [101.0], companion)

    assert report["raw_explain_omitted"] is omitted
    assert report["raw_text_kept"] is (not omitted)
