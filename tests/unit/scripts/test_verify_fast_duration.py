from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from scripts import build_fast_duration_baseline as baseline

pytestmark = [pytest.mark.unit, pytest.mark.fast]

GENERATED_AT = "2026-10-25T00:00:00Z"


def write_run(
    root: Path,
    name: str,
    cases: dict[str, float],
    *,
    best_seconds: float | None = 0.5,
    collection_max: float | None = 4.0,
) -> Path:
    run_dir = root / name
    run_dir.mkdir()
    lines = ['<testsuite name="fast">']
    for case, duration in cases.items():
        lines.append(
            f'<testcase classname="tests.test_sample.TestSample" file="tests/test_sample.py" '
            f'name="{case}" time="{duration}" />'
        )
    lines.append("</testsuite>")
    (run_dir / "junit.xml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if best_seconds is not None:
        payload = {
            "schema": 1,
            "workload": {"best_seconds": best_seconds},
            "collection": {"max_seconds": collection_max},
        }
        (run_dir / "calibration.json").write_text(json.dumps(payload), encoding="utf-8")
    return run_dir


def anchored(built: dict[str, object]) -> dict[str, object]:
    built["speed_model"] = {**built["speed_model"], "anchor": baseline.ANCHOR_MODEL, "anchor_kind": "model"}
    return built


def committed_baseline(root: Path, cases: dict[str, float], *, best_seconds: float = 0.5) -> Path:
    source = write_run(root, "source", cases, best_seconds=best_seconds)
    entries = [{"run_id": 1, "pr": 1, "sha": "a", "artifact_id": 1, "dir": str(source)}]
    built, _rejected = baseline.build_baseline(entries, GENERATED_AT)
    output = root / "baseline"
    baseline.write_sharded_baseline(output, anchored(built))
    return output


def write_manifest(path: Path, ids_: set[str]) -> None:
    items = [{"id": nodeid, "markers": ["fast", "unit"]} for nodeid in sorted(ids_)]
    path.write_text(json.dumps({"version": 1, "items": items}), encoding="utf-8")


def write_head_ids(path: Path, ids_: set[str]) -> None:
    path.write_text(json.dumps({"schema": 1, "collected": sorted(ids_), "deselected": []}), encoding="utf-8")


def id_paths(run: Path, *, base: set[str] | None = None, head: set[str] | None = None) -> tuple[Path, Path]:
    run_ids = set(baseline.read_run_samples(run)) if base is None or head is None else set()
    base_path = run.parent / f"{run.name}-base-manifest.json"
    head_path = run.parent / f"{run.name}-head-ids.json"
    write_manifest(base_path, run_ids if base is None else base)
    write_head_ids(head_path, run_ids if head is None else head)
    return base_path, head_path


def ceiling_file(run: Path, seconds: float = 1.0e9, **overrides: object) -> Path:
    path = run.parent / f"{run.name}-ceiling.json"
    payload = {
        "schema": 2,
        "rule": "ceiling_seconds = ceil(baseline_sum_seconds x (1 + headroom))",
        "units": f"anchor model {baseline.ANCHOR_MODEL}",
        "anchor": baseline.ANCHOR_MODEL,
        "reallocation_merge_sha": "a" * 40,
        "baseline_commit": "b" * 40,
        "source_run_ids": list(range(1, 11)),
        "baseline_sum_seconds": seconds / 1.1,
        "headroom": baseline.CEILING_HEADROOM,
        "ceiling_seconds": seconds,
        "reason": "test ceiling",
        **overrides,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def id_args(run: Path, **kwargs: set[str]) -> list[str]:
    base_path, head_path = id_paths(run, **kwargs)
    return ["--base-manifest", str(base_path), "--head-ids", str(head_path), "--ceiling", str(ceiling_file(run))]


def verify_files(
    baseline_dir: Path, run: Path, *, ceiling: Path | None = None, **kwargs: set[str]
) -> dict[str, object]:
    base_path, head_path = id_paths(run, **kwargs)
    return baseline.verify_run(baseline_dir, run, base_path, head_path, ceiling or ceiling_file(run))


def check(base: dict[str, float], current: dict[str, float], **kwargs: object) -> dict[str, object]:
    return baseline.verify_durations(base, current, base_ids=set(base), head_ids=set(current), **kwargs)


def ids(count: int, seconds: float) -> dict[str, float]:
    return {f"tests/test_sample.py::test_{index:04d}": seconds for index in range(count)}


def cases(count: int, seconds: float) -> dict[str, float]:
    return {f"test_{index:04d}": seconds for index in range(count)}


def test_unchanged_code_passes_with_unit_ratios() -> None:
    base = ids(100, 4.0)

    report = check(base, dict(base))

    assert report["verdict"] == "pass"
    assert report["sum_ratio"] == pytest.approx(1.0)
    assert report["median_test_ratio"] == pytest.approx(1.0)
    assert report["delta_seconds"] == pytest.approx(0.0)
    assert report["coverage"] == 1.0
    assert report["coverage_warning"] is False


def test_module_teardown_overhead_spread_over_tests_would_block() -> None:
    base = ids(1000, 0.328)
    slowed = {nodeid: seconds + 713.0 / 1000 for nodeid, seconds in base.items()}

    report = check(base, slowed)

    assert report["verdict"] == "would-block"
    assert report["delta_seconds"] == pytest.approx(713.0)
    assert report["median_test_ratio"] == pytest.approx(1 + 0.713 / 0.328)


def test_overhead_hitting_a_few_tests_moves_sum_but_not_median() -> None:
    base = ids(100, 4.0)
    slowed = dict(base)
    for nodeid in list(slowed)[:10]:
        slowed[nodeid] += 50.0

    report = check(base, slowed)

    assert report["verdict"] == "would-block"
    assert report["median_test_ratio"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("base_total", "pr_total", "verdict"),
    [
        (2000.0, 2600.0, "pass"),
        (2000.0, 2600.5, "would-block"),
        (1000.0, 1360.0, "pass"),
        (1000.0, 1360.5, "would-block"),
        (500.0, 700.0, "pass"),
        (2000.0, 2300.0, "pass"),
        (2000.0, 2000.0, "pass"),
        (2000.0, 1800.0, "pass"),
    ],
)
def test_threshold_edges_require_both_ratio_and_delta(base_total: float, pr_total: float, verdict: str) -> None:
    base = {"tests/test_sample.py::test_only": base_total}
    current = {"tests/test_sample.py::test_only": pr_total}

    assert check(base, current)["verdict"] == verdict


def test_renamed_tests_leave_the_intersection_and_lower_coverage() -> None:
    base = ids(100, 4.0)
    current = dict(base)
    removed = list(current)[:10]
    for nodeid in removed:
        current[nodeid.replace("test_", "test_renamed_")] = current.pop(nodeid)

    report = check(base, current)

    assert report["shared_test_count"] == 90
    assert report["missing_test_count"] == 10
    assert report["coverage"] == pytest.approx(0.9)
    assert report["coverage_warning"] is True


def test_parametrized_ids_are_matched_exactly() -> None:
    base = {"tests/test_sample.py::test_a[1]": 2.0, "tests/test_sample.py::test_a[2]": 2.0}
    current = {"tests/test_sample.py::test_a[1]": 2.0, "tests/test_sample.py::test_a[3]": 2.0}

    report = check(base, current)

    assert report["shared_test_count"] == 1
    assert report["added_test_count"] == 1
    assert report["missing_test_count"] == 1


def test_runner_speed_is_normalized_before_comparison(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    slow = write_run(tmp_path, "slow", cases(50, 3.4), best_seconds=0.85)

    report = verify_files(baseline_dir, slow)

    assert report["verdict"] == "pass"
    assert report["speed_factor"] == pytest.approx(0.5 / 0.85)
    assert report["sum_ratio"] == pytest.approx(1.0)
    assert report["median_test_ratio"] == pytest.approx(1.0)


def test_real_overhead_on_a_slow_runner_still_would_block(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.4), best_seconds=0.5)
    slow = write_run(tmp_path, "slow", cases(1000, 0.4 * 1.7 + 0.713 * 1.7), best_seconds=0.85)

    report = verify_files(baseline_dir, slow)

    assert report["verdict"] == "would-block"
    assert report["delta_seconds"] == pytest.approx(713.0)


@pytest.mark.parametrize("factor", [0.867, 1.894])
def test_fixed_713_second_slowdown_blocks_after_runner_normalization(tmp_path: Path, factor: float) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 1.418), best_seconds=0.5)
    run = write_run(
        tmp_path,
        "slowed",
        cases(1000, 1.418 / factor + 0.713),
        best_seconds=0.5 / factor,
    )

    report = verify_files(baseline_dir, run)

    assert report["verdict"] == "would-block"
    assert report["delta_seconds"] == pytest.approx(713.0 * factor)
    assert report["sum_ratio"] == pytest.approx(1 + 713.0 * factor / 1418.0)


def test_run_without_calibration_is_rejected_not_passed(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "uncalibrated", cases(5, 2.0), best_seconds=None)

    report = verify_files(baseline_dir, run)

    assert report["verdict"] == "rejected"
    assert "calibration" in str(report["reason"])


@pytest.mark.parametrize("best", [0.0, -1.0])
def test_run_with_non_positive_calibration_is_rejected(tmp_path: Path, best: float) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "bad", cases(5, 2.0), best_seconds=best)

    assert verify_files(baseline_dir, run)["verdict"] == "rejected"


def test_missing_junit_is_rejected(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "nojunit", cases(5, 2.0))
    known = set(baseline.read_run_samples(run))
    (run / "junit.xml").unlink()

    assert verify_files(baseline_dir, run, base=known, head=known)["verdict"] == "rejected"


def test_missing_baseline_is_a_rejected_verdict(tmp_path: Path) -> None:
    run = write_run(tmp_path, "run", cases(5, 2.0))

    report = verify_files(tmp_path / "absent", run)

    assert report["verdict"] == "rejected"
    assert "baseline" in str(report["reason"])


def test_markdown_reports_ratio_median_collection_and_speed(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "run", cases(5, 2.0), collection_max=7.5)

    text = baseline.verify_markdown(verify_files(baseline_dir, run), mode="block")

    assert "### verify-fast-duration" in text
    assert "Verdict: **pass**" in text
    assert "Median per-test ratio" in text
    assert "Summed-time ratio" in text
    assert "7.5 s" in text
    assert "Runner speed factor" in text
    assert "Blocks when the ratio over shared tests exceeds 1.30 and the delta exceeds 360 s" in text


def test_markdown_for_neutral_and_rejected_names_the_reason() -> None:
    assert "Reason: nothing" in baseline.verify_markdown({"verdict": "neutral", "reason": "nothing"})
    assert "Verdict: **rejected**" in baseline.verify_markdown({"verdict": "rejected", "reason": "x"})


def test_cli_exits_one_on_would_block_in_block_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(tmp_path, "slowed", cases(1000, 0.328 + 0.713))
    summary = tmp_path / "summary.md"
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--mode",
            "block",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run),
            "--summary",
            str(summary),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 1
    assert "### verify-fast-duration\n" in summary.read_text(encoding="utf-8")
    assert "Verdict: **would-block**" in summary.read_text(encoding="utf-8")
    assert json.loads(report_out.read_text(encoding="utf-8"))["verdict"] == "would-block"
    out = capsys.readouterr().out
    assert "::error title=verify-fast-duration::" in out


def test_cli_exits_zero_on_would_block_in_report_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(tmp_path, "slowed", cases(1000, 0.328 + 0.713))
    summary = tmp_path / "summary.md"
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run),
            "--mode",
            "report",
            "--summary",
            str(summary),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 0
    assert "### verify-fast-duration (report only)" in summary.read_text(encoding="utf-8")
    assert "Verdict: **would-block**" in summary.read_text(encoding="utf-8")
    assert json.loads(report_out.read_text(encoding="utf-8"))["verdict"] == "would-block"
    out = capsys.readouterr().out
    assert "::warning title=verify-fast-duration::" in out
    assert "(report only)" in out


def test_block_mode_fails_a_slowdown_against_the_committed_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.4))
    run = write_run(tmp_path, "slowed", cases(1000, 0.4 + 0.713))
    summary = tmp_path / "summary.md"
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--mode",
            "block",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run),
            "--summary",
            str(summary),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 1
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["verdict"] == "would-block"
    assert "::error title=verify-fast-duration::" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("net", "text"),
    [(0.014, "+0.014"), (0.05, "+0.050"), (1.234, "+1.234"), (0.0004, "+<0.001"), (-2.5, "-2.500")],
)
def test_net_seconds_in_refusal_text_never_render_positive_as_zero(net: float, text: str) -> None:
    assert baseline._format_net_seconds(net) == text


def test_synthetic_autouse_fixture_slowdown_blocks_in_block_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(tmp_path, "slowed_fixture", cases(1000, 0.328 + 0.713))
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--mode",
            "block",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 1
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["verdict"] == "would-block"
    assert report["delta_seconds"] == pytest.approx(713.0)
    assert report["sum_ratio"] == pytest.approx(1 + 0.713 / 0.328)
    out = capsys.readouterr().out
    assert "::error title=verify-fast-duration::" in out


def test_adding_a_few_ordinary_fast_tests_passes(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    extra = {f"test_new_{i:04d}": 0.4 for i in range(8)}
    run = write_run(tmp_path, "added_fast_tests", {**cases(1000, 0.328), **extra})
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--mode",
            "block",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run, base={nodeid for nodeid in baseline.read_run_samples(run) if "test_new_" not in nodeid}),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 0
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["verdict"] == "pass"
    assert report["added_test_count"] == 8
    assert report["added_seconds"] == pytest.approx(3.2)
    assert report["delta_seconds"] == pytest.approx(0.0)
    assert report["sum_ratio"] == pytest.approx(1.0)


def test_report_mode_rollback_allows_slowdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(baseline, "VERIFY_MODE", "report")
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(tmp_path, "slowed_fixture", cases(1000, 0.328 + 0.713))
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 0
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["verdict"] == "would-block"
    out = capsys.readouterr().out
    assert "::warning title=verify-fast-duration::" in out
    assert "(report only)" in out


def test_cli_fails_a_missing_baseline_in_block_mode_only(tmp_path: Path) -> None:
    run = write_run(tmp_path, "run", cases(5, 2.0))
    arguments = ["verify", "--baseline", str(tmp_path / "absent"), "--run-dir", str(run), *id_args(run)]

    assert baseline.main([*arguments, "--mode", "block"]) == 1
    assert baseline.main([*arguments, "--mode", "report"]) == 0


def test_block_mode_fails_a_rejected_run_and_report_mode_does_not(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "run", cases(5, 2.0), best_seconds=None)
    arguments = ["verify", "--baseline", str(baseline_dir), "--run-dir", str(run), *id_args(run)]

    assert baseline.main([*arguments, "--mode", "block"]) == 1
    assert baseline.main([*arguments, "--mode", "report"]) == 0


@pytest.mark.parametrize("run_cases", [{f"renamed_{index:04d}": 2.0 for index in range(1000)}, cases(900, 2.0)])
def test_block_mode_fails_runs_that_do_not_cover_the_baseline(tmp_path: Path, run_cases: dict[str, float]) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 2.0))
    run = write_run(tmp_path, "run", run_cases)
    arguments = ["verify", "--baseline", str(baseline_dir), "--run-dir", str(run), *id_args(run)]

    assert baseline.main([*arguments, "--mode", "block"]) == 1
    assert baseline.main([*arguments, "--mode", "report"]) == 0


def test_committed_baseline_verifies_against_itself_as_pass() -> None:
    root = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "fast_tier_baseline"
    committed = baseline.baseline_tests_map(baseline.read_sharded_baseline(root))

    report = check(committed, dict(committed))

    assert report["verdict"] == "pass"
    assert report["coverage"] == 1.0


def test_disjoint_ids_are_neutral_not_pass() -> None:
    report = check({"tests/a.py::test_a": 5.0}, {"tests/b.py::test_b": 5.0})

    assert report["verdict"] == "neutral"
    assert "reason" in report
    assert "Verdict: **neutral**" in baseline.verify_markdown(report)


def test_zero_baseline_sum_is_neutral() -> None:
    report = check({"tests/a.py::test_a": 0.0}, {"tests/a.py::test_a": 5.0})

    assert report["verdict"] == "neutral"


def stamp_measurement(run: Path, run_id: str, run_attempt: str) -> None:
    path = run / "calibration.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["measured_in"] = {"run_id": run_id, "run_attempt": run_attempt}
    path.write_text(json.dumps(payload), encoding="utf-8")


def slowed_run_args(tmp_path: Path, *, attempt: str, measured_attempt: str) -> tuple[list[str], Path, Path]:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(tmp_path, "slowed", cases(1000, 0.328 + 0.713))
    stamp_measurement(run, "900", measured_attempt)
    summary = tmp_path / "summary.md"
    report_out = tmp_path / "report.json"
    args = [
        "verify",
        "--mode",
        "block",
        "--baseline",
        str(baseline_dir),
        "--run-dir",
        str(run),
        *id_args(run),
        "--run-id",
        "900",
        "--run-attempt",
        attempt,
        "--summary",
        str(summary),
        "--report-out",
        str(report_out),
    ]
    return args, summary, report_out


def test_a_rerun_attempt_names_the_attempt_the_timings_came_from(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, summary, report_out = slowed_run_args(tmp_path, attempt="2", measured_attempt="1")

    assert baseline.main(args) == 1

    text = summary.read_text(encoding="utf-8")
    assert "measured by attempt 1 of run 900" in text
    assert "this is attempt 2" in text
    assert "full workflow re-run" in text
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["timings_reused"] is True
    assert report["measured_run_attempt"] == "1"
    assert "re-run the whole workflow" in capsys.readouterr().out


def test_a_first_attempt_does_not_claim_reuse(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args, summary, report_out = slowed_run_args(tmp_path, attempt="1", measured_attempt="1")

    assert baseline.main(args) == 1

    assert "Timings were measured in this attempt" in summary.read_text(encoding="utf-8")
    assert json.loads(report_out.read_text(encoding="utf-8"))["timings_reused"] is False
    assert "re-run the whole workflow" not in capsys.readouterr().out


def test_reuse_never_changes_the_verdict_or_thresholds(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first, _, first_report = slowed_run_args(tmp_path / "a", attempt="1", measured_attempt="1")
    second, _, second_report = slowed_run_args(tmp_path / "b", attempt="3", measured_attempt="1")
    assert baseline.main(first) == baseline.main(second) == 1
    left = json.loads(first_report.read_text(encoding="utf-8"))
    right = json.loads(second_report.read_text(encoding="utf-8"))
    for key in ("verdict", "sum_ratio", "delta_seconds", "ratio_threshold", "delta_threshold_seconds"):
        assert left[key] == right[key]


def test_a_run_without_measurement_provenance_adds_no_note(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(tmp_path, "plain", cases(1000, 0.328))
    summary = tmp_path / "summary.md"
    assert (
        baseline.main(
            [
                "verify",
                "--baseline",
                str(baseline_dir),
                "--run-dir",
                str(run),
                *id_args(run),
                "--run-attempt",
                "2",
                "--summary",
                str(summary),
            ]
        )
        == 0
    )
    assert "attempt" not in summary.read_text(encoding="utf-8").lower()


def test_a_moved_test_is_charged_against_the_old_ids_baseline() -> None:
    base = {"tests/old/test_a.py::TestA::test_x[1]": 0.1, "tests/other.py::test_keep": 1.0}
    head_ids = {"tests/new/test_a.py::TestA::test_x[1]", "tests/other.py::test_keep"}
    pr = {"tests/new/test_a.py::TestA::test_x[1]": 9.0, "tests/other.py::test_keep": 1.0}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=head_ids)

    assert report["added_test_count"] == 0
    assert report["removed_test_count"] == 0
    assert report["moved_test_count"] == 1
    assert report["baseline_sum_seconds"] == pytest.approx(1.1)
    assert report["pr_sum_seconds"] == pytest.approx(10.0)
    assert report["sum_ratio"] == pytest.approx(10.0 / 1.1)


def test_a_slow_moved_test_blocks_through_the_ratio_rule() -> None:
    base = {"tests/old/test_a.py::test_x": 1.0, **ids(100, 3.0)}
    head_ids = {"tests/new/test_a.py::test_x", *ids(100, 3.0)}
    pr = {"tests/new/test_a.py::test_x": 700.0, **ids(100, 3.0)}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=head_ids)

    assert report["verdict"] == "would-block"


def test_pairing_requires_the_same_file_name_and_the_same_test_name() -> None:
    base_ids = {"tests/a/test_x.py::test_basic", "tests/a/test_y.py::test_other"}
    head_ids = {"tests/b/test_z.py::test_basic", "tests/b/test_y.py::test_basic"}
    added, removed, pairs = baseline.split_added_removed(base_ids, head_ids, set(base_ids), set())

    assert pairs == []
    assert len(added) == 2
    assert len(removed) == 2


def test_a_moved_directory_pairs_on_file_name_and_test_name() -> None:
    base_ids = {"tests/a/test_x.py::test_basic"}
    head_ids = {"tests/b/test_x.py::test_basic"}

    assert baseline.split_added_removed(base_ids, head_ids, set(base_ids), set()) == (
        [],
        [],
        [("tests/b/test_x.py::test_basic", "tests/a/test_x.py::test_basic")],
    )


def test_pairing_is_one_to_one() -> None:
    base_ids = {"tests/a/test_m.py::test_x"}
    head_ids = {"tests/b/test_m.py::test_x", "tests/c/test_m.py::test_x"}
    added, removed, pairs = baseline.split_added_removed(base_ids, head_ids, set(base_ids), set())

    assert len(added) == 1
    assert removed == []
    assert len(pairs) == 1


def test_parametrization_growth_counts_as_added() -> None:
    base = {f"tests/a.py::test_x[{index}]": 0.1 for index in range(3)}
    head_ids = {f"tests/a.py::test_x[{index}]" for index in range(5)}
    pr = dict.fromkeys(head_ids, 0.1)

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=head_ids)

    assert report["added_test_count"] == 2
    assert report["added_seconds"] == pytest.approx(0.2)


def test_a_marker_move_to_medium_is_removed_and_to_fast_is_added() -> None:
    base = {"tests/a.py::test_leaves": 2.0, "tests/b.py::test_keep": 1.0}
    to_medium = baseline.verify_durations(
        base,
        {"tests/b.py::test_keep": 1.0},
        base_ids=set(base),
        head_ids={"tests/b.py::test_keep"},
    )
    assert to_medium["removed_test_count"] == 1
    assert to_medium["removed_baseline_seconds"] == pytest.approx(2.0)
    assert to_medium["net_added_seconds"] == pytest.approx(-2.0)

    to_fast = baseline.verify_durations(
        {"tests/b.py::test_keep": 1.0},
        {"tests/b.py::test_keep": 1.0, "tests/m.py::test_arrives": 0.3},
        base_ids={"tests/b.py::test_keep"},
        head_ids={"tests/b.py::test_keep", "tests/m.py::test_arrives"},
    )
    assert to_fast["added_test_count"] == 1
    assert to_fast["added_seconds"] == pytest.approx(0.3)


def test_an_added_test_without_junit_is_reported_and_charged_zero() -> None:
    base = {"tests/a.py::test_keep": 1.0}
    head_ids = {"tests/a.py::test_keep", "tests/a.py::test_ghost"}

    report = baseline.verify_durations(base, dict(base), base_ids=set(base), head_ids=head_ids)

    assert report["added_test_count"] == 1
    assert report["added_without_junit"] == ["tests/a.py::test_ghost"]
    assert report["added_seconds"] == 0.0
    assert "tests/a.py::test_ghost" in baseline.verify_markdown(
        report | {"speed_factor": 1.0, "collection_max_seconds": None}
    )


def test_a_test_added_by_another_pull_request_is_not_charged() -> None:
    base_ids = {"tests/a.py::test_keep", "tests/other.py::test_merged_elsewhere"}
    baseline_tests = {"tests/a.py::test_keep": 1.0}
    pr = {"tests/a.py::test_keep": 1.0, "tests/other.py::test_merged_elsewhere": 5.0}

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids))

    assert report["added_test_count"] == 0
    assert report["net_added_seconds"] == 0.0
    assert report["verdict"] == "pass"
    assert report["bucket_would_block"] is False


def test_a_large_added_test_can_block_through_the_ratio_rule() -> None:
    base = {"tests/a.py::test_keep": 1000.0}
    pr = {**base, "tests/new.py::test_big": 5000.0}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=set(pr))

    assert report["verdict"] == "would-block"
    assert report["ratio_rule_fired"] is True
    assert report["net_budget_rule_fired"] is True
    assert report["new_test_excess_seconds"] == pytest.approx(4999.5)
    assert report["sum_ratio"] == pytest.approx(5999.5 / 1000.0)


def test_added_tests_within_the_per_test_allowance_do_not_move_the_ratio() -> None:
    base = {"tests/a.py::test_keep": 1000.0}
    pr = {**base, **{f"tests/new.py::test_{index}": 0.5 for index in range(8)}}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=set(pr))

    assert report["new_test_excess_seconds"] == 0.0
    assert report["verdict"] == "pass"


@pytest.mark.parametrize(
    ("seconds", "block", "warn"),
    [(1.0, 0, 0), (1.01, 0, 1), (3.0, 0, 1), (3.01, 1, 0)],
)
def test_the_per_test_bucket_edges(seconds: float, block: int, warn: int) -> None:
    base = {"tests/a.py::test_keep": 1.0}
    pr = {**base, "tests/new.py::test_one": seconds}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=set(pr))

    assert report["bucket_would_block_count"] == block
    assert report["bucket_warn_count"] == warn
    assert report["bucket_would_block"] is bool(block)


def test_the_net_budget_subtracts_removed_baseline_time() -> None:
    base = {"tests/a.py::test_keep": 1.0, "tests/gone.py::test_old": 4.0}
    added = {f"tests/new.py::test_{index}": 0.9 for index in range(8)}
    head_ids = {"tests/a.py::test_keep", *added}
    pr = {"tests/a.py::test_keep": 1.0, **added}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=head_ids)

    assert report["net_added_seconds"] == pytest.approx(3.2)
    assert report["net_budget_would_block"] is False

    without_removal = baseline.verify_durations(
        {"tests/a.py::test_keep": 1.0}, pr, base_ids={"tests/a.py::test_keep"}, head_ids=head_ids
    )
    assert without_removal["net_added_seconds"] == pytest.approx(7.2)
    assert without_removal["net_budget_would_block"] is True


def test_a_bucket_finding_alone_never_fails_the_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(100, 0.3))
    extra = {"test_slow_0": 3.48}
    run = write_run(tmp_path, "heavy_additions", {**cases(100, 0.3), **extra})
    base = {nodeid for nodeid in baseline.read_run_samples(run) if "test_slow_" not in nodeid}
    summary = tmp_path / "summary.md"
    report_out = tmp_path / "report.json"

    status = baseline.main(
        [
            "verify",
            "--mode",
            "block",
            "--baseline",
            str(baseline_dir),
            "--run-dir",
            str(run),
            *id_args(run, base=base),
            "--summary",
            str(summary),
            "--report-out",
            str(report_out),
        ]
    )

    assert status == 0
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["verdict"] == "pass"
    assert report["bucket_would_block"] is True
    assert report["net_budget_would_block"] is False
    assert report["report_only_would_block"] is True
    text = summary.read_text(encoding="utf-8")
    assert "Added tests | 1" in text
    assert "Slowest added tests" in text
    assert "Net added fast time" in text
    assert "report only" in capsys.readouterr().out


def test_the_calibration_factor_normalizes_the_run_and_ignores_collection_time(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    manifest_path = baseline_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["reference_collection_seconds"] = 8.0
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    run = write_run(tmp_path, "slow", cases(50, 3.4), best_seconds=0.85, collection_max=4.0)

    report = verify_files(baseline_dir, run)

    assert report["speed_factor"] == pytest.approx(0.5 / 0.85)
    assert report["collection_max_seconds"] == pytest.approx(4.0)
    assert "normalizer" not in report


def test_parallel_probe_is_reported_without_changing_the_verdict(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    run = write_run(tmp_path, "pr", cases(50, 3.4), best_seconds=0.85)
    plain = verify_files(baseline_dir, run)

    calibration_path = run / "calibration.json"
    payload = json.loads(calibration_path.read_text(encoding="utf-8"))
    payload["parallel_probe"] = {"processes": 4, "best_seconds": 1.5, "median_seconds": 1.7}
    calibration_path.write_text(json.dumps(payload), encoding="utf-8")
    probed = verify_files(baseline_dir, run)

    assert plain["parallel_probe_best_seconds"] is None
    assert probed["parallel_probe_best_seconds"] == pytest.approx(1.5)
    assert probed["parallel_probe_median_seconds"] == pytest.approx(1.7)
    ignored = {"parallel_probe_best_seconds", "parallel_probe_median_seconds"}
    assert {k: v for k, v in probed.items() if k not in ignored} == {k: v for k, v in plain.items() if k not in ignored}
    assert "Parallel probe best / median" in baseline.verify_markdown(probed)
    assert "n/a s / n/a s" in baseline.verify_markdown(plain)


def test_a_malformed_parallel_probe_is_treated_as_missing(tmp_path: Path) -> None:
    run = write_run(tmp_path, "pr", cases(5, 1.0))
    calibration_path = run / "calibration.json"
    payload = json.loads(calibration_path.read_text(encoding="utf-8"))
    payload["parallel_probe"] = {"best_seconds": "fast", "median_seconds": 1.0}
    calibration_path.write_text(json.dumps(payload), encoding="utf-8")

    assert baseline.read_parallel_probe(run) == {"best_seconds": None, "median_seconds": None}


def ceiling_case(ceiling: float, extra: dict[str, float], removed: tuple[str, ...] = ()) -> dict[str, object]:
    base = ids(1000, 1.0)
    pr = {nodeid: seconds for nodeid, seconds in base.items() if nodeid not in removed} | extra
    return baseline.verify_durations(base, pr, base_ids=set(base), head_ids=set(pr), ceiling_seconds=ceiling)


def test_a_pull_request_that_crosses_the_ceiling_would_block() -> None:
    report = ceiling_case(1010.0, {"tests/new.py::test_big": 20.0})

    assert report["tier_total_seconds"] == pytest.approx(1000.0)
    assert report["over_ceiling"] is False
    assert report["tier_after_seconds"] == pytest.approx(1020.0)
    assert report["ratio_rule_fired"] is False
    assert report["ceiling_rule_fired"] is True
    assert report["verdict"] == "would-block"


def test_a_pull_request_that_stays_under_the_ceiling_passes() -> None:
    report = ceiling_case(1005.0, {"tests/new.py::test_big": 4.0})

    assert report["ceiling_rule_fired"] is False
    assert report["verdict"] == "pass"


def test_a_non_positive_net_never_trips_the_ceiling() -> None:
    removed = ("tests/test_sample.py::test_0000",)

    for ceiling in (10.0, 500.0, 5000.0):
        assert ceiling_case(ceiling, {})["ceiling_rule_fired"] is False
        assert ceiling_case(ceiling, {}, removed=removed)["ceiling_rule_fired"] is False


def test_over_the_ceiling_a_pull_request_adding_nothing_passes() -> None:
    report = ceiling_case(500.0, {})

    assert report["over_ceiling"] is True
    assert report["added_test_count"] == 0
    assert report["verdict"] == "pass"


def test_over_the_ceiling_zero_or_negative_net_passes() -> None:
    removed = ("tests/test_sample.py::test_0000",)

    assert ceiling_case(500.0, {"tests/new.py::test_swap": 1.0}, removed=removed)["verdict"] == "pass"
    assert ceiling_case(500.0, {}, removed=removed)["verdict"] == "pass"


def test_over_the_ceiling_a_positive_net_addition_would_block() -> None:
    report = ceiling_case(500.0, {"tests/new.py::test_tiny": 0.3})

    assert report["over_ceiling"] is True
    assert report["ceiling_rule_fired"] is True
    assert report["net_added_seconds"] == pytest.approx(0.3)
    assert report["ratio_rule_fired"] is False
    assert report["verdict"] == "would-block"


def test_the_ceiling_total_counts_only_base_ids_present_in_the_baseline() -> None:
    base = {"tests/a.py::test_in": 10.0}
    pr = dict(base)

    report = baseline.verify_durations(
        base,
        pr,
        base_ids={"tests/a.py::test_in", "tests/b.py::test_unrecorded"},
        head_ids={"tests/a.py::test_in", "tests/b.py::test_unrecorded"},
        ceiling_seconds=100.0,
    )

    assert report["tier_total_seconds"] == pytest.approx(10.0)


def test_the_ceiling_applies_in_baseline_units_and_the_block_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 1.0), best_seconds=0.5)
    run = write_run(tmp_path, "grew", {**cases(1000, 1.0), "test_new": 0.3}, best_seconds=0.5)
    base = {nodeid for nodeid in baseline.read_run_samples(run) if not nodeid.endswith("test_new")}
    ceiling = ceiling_file(run, seconds=250.0)

    report = verify_files(baseline_dir, run, ceiling=ceiling, base=base)

    assert report["ceiling_seconds"] == pytest.approx(250.0)
    assert report["verdict"] == "would-block"
    text = baseline.verify_markdown(report, mode="block")
    assert "Absolute ceiling" in text
    assert "Fast tier total" in text


def test_a_ceiling_in_other_units_than_the_baseline_is_rejected(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "run", cases(5, 2.0))
    base_path, head_path = id_paths(run)
    other = ceiling_file(run, anchor="other cpu", units="anchor model other cpu")

    report = baseline.verify_run(baseline_dir, run, base_path, head_path, other)

    assert report["verdict"] == "rejected"
    assert "no usable fast-duration ceiling" in str(report["reason"])
    assert "other cpu" in str(report["reason"])


def test_a_legacy_baseline_is_rejected_against_the_anchor_model_ceiling(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    manifest_path = baseline_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["speed_model"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    run = write_run(tmp_path, "run", cases(5, 2.0))
    base_path, head_path = id_paths(run)

    report = baseline.verify_run(baseline_dir, run, base_path, head_path, ceiling_file(run))

    assert report["verdict"] == "rejected"
    assert "speed_model" in str(report["reason"])


def test_a_missing_or_invalid_ceiling_is_rejected(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(5, 2.0))
    run = write_run(tmp_path, "run", cases(5, 2.0))
    base_path, head_path = id_paths(run)

    missing = baseline.verify_run(baseline_dir, run, base_path, head_path, tmp_path / "absent.json")
    assert missing["verdict"] == "rejected"
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    assert baseline.verify_run(baseline_dir, run, base_path, head_path, bad)["verdict"] == "rejected"


def test_a_move_whose_old_id_is_not_in_the_baseline_stays_an_added_test() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1000.0}
    base_ids = {"tests/a.py::test_keep", "tests/old/test_m.py::test_x"}
    head_ids = {"tests/a.py::test_keep", "tests/new/test_m.py::test_x"}
    pr = {"tests/a.py::test_keep": 1000.0, "tests/new/test_m.py::test_x": 5000.0}

    added, removed, pairs = baseline.split_added_removed(base_ids, head_ids, set(baseline_tests), set())
    assert added == ["tests/new/test_m.py::test_x"]
    assert removed == ["tests/old/test_m.py::test_x"]
    assert pairs == []

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=head_ids)
    assert report["added_test_count"] == 1
    assert report["moved_test_count"] == 0
    assert report["new_test_excess_seconds"] == pytest.approx(4999.5)
    assert report["bucket_would_block"] is True
    assert report["verdict"] == "would-block"


def test_a_paired_new_id_without_junit_is_reported_like_an_added_one() -> None:
    baseline_tests = {"tests/old/test_m.py::test_x": 1.0, "tests/a.py::test_keep": 1.0}
    base_ids = set(baseline_tests)
    head_ids = {"tests/new/test_m.py::test_x", "tests/a.py::test_keep"}
    pr = {"tests/a.py::test_keep": 1.0}

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=head_ids)

    assert report["moved_test_count"] == 1
    assert report["added_without_junit"] == ["tests/new/test_m.py::test_x"]
    assert report["added_without_junit_count"] == 1


def measured_tier_case(extra: dict[str, float], removed: tuple[str, ...] = ()) -> dict[str, object]:
    recorded = {"tests/a.py::test_recorded": 100.0}
    padding = {"tests/pad.py::test_pad": 10000.0}
    baseline_tests = {**recorded, **padding}
    merged_elsewhere = {"tests/m.py::test_one": 300.0, "tests/m.py::test_two": 300.0}
    base_ids = {*recorded, *merged_elsewhere}
    pr = {**baseline_tests, **merged_elsewhere, **extra}
    head_ids = (base_ids - set(removed)) | set(extra)
    return baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=head_ids, ceiling_seconds=500.0)


def test_the_tier_total_adds_the_time_measured_for_base_ids_missing_from_the_baseline() -> None:
    report = measured_tier_case({})

    assert report["tier_baseline_seconds"] == pytest.approx(100.0)
    assert report["tier_measured_seconds"] == pytest.approx(600.0)
    assert report["tier_total_seconds"] == pytest.approx(700.0)
    assert report["tier_unmeasured_count"] == 0
    assert report["over_ceiling"] is True
    assert report["verdict"] == "pass"


def test_a_ceiling_reached_only_through_measured_time_blocks_a_positive_net() -> None:
    report = measured_tier_case({"tests/new.py::test_tiny": 0.2})

    assert report["tier_baseline_seconds"] < 500.0
    assert report["ceiling_rule_fired"] is True
    assert report["verdict"] == "would-block"


def test_a_ceiling_reached_only_through_measured_time_passes_a_non_positive_net() -> None:
    assert measured_tier_case({})["verdict"] == "pass"
    removed = measured_tier_case({}, removed=("tests/a.py::test_recorded",))
    assert removed["verdict"] == "pass"


def test_base_ids_missing_from_the_baseline_and_not_measured_count_zero_and_are_reported() -> None:
    baseline_tests = {"tests/a.py::test_recorded": 100.0}
    base_ids = {"tests/a.py::test_recorded", "tests/m.py::test_removed", "tests/m.py::test_no_junit"}
    head_ids = {"tests/a.py::test_recorded", "tests/m.py::test_no_junit"}

    report = baseline.verify_durations(
        baseline_tests, dict(baseline_tests), base_ids=base_ids, head_ids=head_ids, ceiling_seconds=50.0
    )

    assert report["tier_measured_seconds"] == 0.0
    assert report["tier_unmeasured_count"] == 2
    assert "not measured" in baseline.verify_markdown(report | {"speed_factor": 1.0, "collection_max_seconds": None})


def test_a_measured_test_missing_from_the_collected_ids_is_charged_like_an_added_test() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1000.0}
    base_ids = {"tests/a.py::test_keep", "tests/other.py::test_merged_elsewhere"}
    pr = {
        "tests/a.py::test_keep": 1000.0,
        "tests/other.py::test_merged_elsewhere": 700.0,
        "tests/env.py::test_only_measured": 5000.0,
    }

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids))

    assert report["uncollected_measured_count"] == 1
    assert report["uncollected_measured"] == ["tests/env.py::test_only_measured"]
    assert report["added_test_count"] == 1
    assert report["added_seconds"] == pytest.approx(5000.0)
    assert report["new_test_excess_seconds"] == pytest.approx(4999.5)
    assert report["bucket_would_block"] is True
    assert report["net_budget_would_block"] is True
    assert report["verdict"] == "would-block"
    text = baseline.verify_markdown(report | {"speed_factor": 1.0, "collection_max_seconds": None})
    assert "measured but not in the collected head ids" in text
    assert "tests/env.py::test_only_measured" in text


def collection_skip_case(touched_paths: list[str] | None) -> dict[str, object]:
    baseline_tests = {"tests/a.py::test_keep": 1000.0}
    base_ids = {"tests/a.py::test_keep"}
    pr = {**baseline_tests, "tests/integration/test_native_skip.py": 0.0}
    return baseline.verify_durations(
        baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids), touched_paths=touched_paths
    )


def test_a_collection_skipped_file_the_pr_did_not_touch_is_not_charged_as_added() -> None:
    report = collection_skip_case(["tests/a.py"])

    assert report["uncollected_measured_count"] == 0
    assert report["added_test_count"] == 0
    assert report["verdict"] == "pass"


def test_a_collection_skipped_file_the_pr_did_not_touch_is_listed_with_its_seconds() -> None:
    report = collection_skip_case(["tests/a.py"])

    assert report["collection_skipped_dropped"] == ["tests/integration/test_native_skip.py"]
    assert report["collection_skipped_dropped_seconds"] == pytest.approx(0.0)
    text = baseline.verify_markdown(report | {"speed_factor": 1.0, "collection_max_seconds": None})
    assert "tests/integration/test_native_skip.py" in text


def test_a_collection_skipped_file_with_measured_time_is_still_charged() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1000.0}
    base_ids = {"tests/a.py::test_keep"}
    pr = {**baseline_tests, "tests/integration/test_native_skip.py": 3.0}

    report = baseline.verify_durations(
        baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids), touched_paths=["tests/a.py"]
    )

    assert report["uncollected_measured"] == ["tests/integration/test_native_skip.py"]
    assert report["added_test_count"] == 1


def test_a_global_test_change_keeps_charging_collection_skipped_files() -> None:
    report = collection_skip_case(["tests/conftest.py"])

    assert report["uncollected_measured"] == ["tests/integration/test_native_skip.py"]
    assert report["added_test_count"] == 1


def test_a_test_level_id_under_an_untouched_path_is_still_charged() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1000.0}
    base_ids = {"tests/a.py::test_keep"}
    pr = {**baseline_tests, "tests/x.py::test_y": 3.0}

    report = baseline.verify_durations(
        baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids), touched_paths=["tests/a.py"]
    )

    assert report["uncollected_measured"] == ["tests/x.py::test_y"]
    assert report["added_test_count"] == 1


def test_a_collection_skipped_file_the_pr_touches_is_still_charged_as_added() -> None:
    report = collection_skip_case(["tests/a.py", "tests/integration/test_native_skip.py"])

    assert report["uncollected_measured"] == ["tests/integration/test_native_skip.py"]
    assert report["added_test_count"] == 1


def test_a_collection_skipped_file_is_charged_when_no_path_decision_exists() -> None:
    report = collection_skip_case(None)

    assert report["uncollected_measured"] == ["tests/integration/test_native_skip.py"]
    assert report["added_test_count"] == 1


def test_base_ids_absent_from_the_baseline_are_not_reported_as_uncollected() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1000.0}
    base_ids = {"tests/a.py::test_keep", "tests/other.py::test_merged_elsewhere"}
    pr = {**baseline_tests, "tests/other.py::test_merged_elsewhere": 5.0}

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids))

    assert report["uncollected_measured_count"] == 0
    assert report["added_test_count"] == 0
    assert report["verdict"] == "pass"


def moved_case(new_seconds: float, ceiling: float) -> dict[str, object]:
    base = {**ids(1000, 1.0), "tests/old/test_m.py::test_x": 0.01}
    head_ids = {*ids(1000, 1.0), "tests/new/test_m.py::test_x"}
    pr = {**ids(1000, 1.0), "tests/new/test_m.py::test_x": new_seconds}
    return baseline.verify_durations(base, pr, base_ids=set(base), head_ids=head_ids, ceiling_seconds=ceiling)


def test_a_paired_move_that_grows_counts_in_the_net_and_can_trip_the_ceiling() -> None:
    report = moved_case(100.0, 1050.0)

    assert report["moved_test_count"] == 1
    assert report["added_test_count"] == 0
    assert report["moved_growth_seconds"] == pytest.approx(99.99)
    assert report["net_added_seconds"] == pytest.approx(99.99)
    assert report["ceiling_rule_fired"] is True
    assert report["verdict"] == "would-block"
    assert "Moved-test growth" in baseline.verify_markdown(
        report | {"speed_factor": 1.0, "collection_max_seconds": None}
    )


def test_a_paired_move_that_shrinks_adds_nothing() -> None:
    base = {**ids(1000, 1.0), "tests/old/test_m.py::test_x": 5.0}
    head_ids = {*ids(1000, 1.0), "tests/new/test_m.py::test_x"}
    pr = {**ids(1000, 1.0), "tests/new/test_m.py::test_x": 0.5}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=head_ids, ceiling_seconds=10.0)

    assert report["moved_growth_seconds"] == 0.0
    assert report["net_added_seconds"] == 0.0
    assert report["ceiling_rule_fired"] is False


def test_a_test_merged_since_the_refresh_that_this_pr_slows_trips_the_ratio_rule() -> None:
    baseline_tests = ids(100, 10.0)
    merged = "tests/other.py::test_merged_elsewhere"
    base_ids = {*baseline_tests, merged}
    pr = {**baseline_tests, merged: 600.0}

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids))

    assert report["merged_since_refresh_count"] == 1
    assert report["merged_since_refresh_excess_seconds"] == pytest.approx(599.5)
    assert report["added_test_count"] == 0
    assert report["net_added_seconds"] == 0.0
    assert report["bucket_would_block"] is False
    assert report["ratio_rule_fired"] is True
    assert report["verdict"] == "would-block"


def test_modest_tests_merged_since_the_refresh_do_not_block_an_unrelated_pr() -> None:
    baseline_tests = ids(1000, 1.0)
    merged = {f"tests/other.py::test_merged_{index}": 1.5 for index in range(20)}
    base_ids = {*baseline_tests, *merged}
    pr = {**baseline_tests, **merged}

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=set(base_ids))

    assert report["merged_since_refresh_count"] == 20
    assert report["merged_since_refresh_excess_seconds"] == pytest.approx(20.0)
    assert report["verdict"] == "pass"
    assert "Tests merged since the baseline refresh" in baseline.verify_markdown(
        report | {"speed_factor": 1.0, "collection_max_seconds": None}
    )


def test_a_base_id_missing_from_head_but_still_measured_is_not_a_removal() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1.0, "tests/gone.py::test_phantom": 50.0}
    base_ids = set(baseline_tests)
    head_ids = {"tests/a.py::test_keep"}
    pr = dict(baseline_tests)

    report = baseline.verify_durations(baseline_tests, pr, base_ids=base_ids, head_ids=head_ids)

    assert report["removed_test_count"] == 0
    assert report["removed_baseline_seconds"] == 0.0
    assert report["net_added_seconds"] == 0.0
    assert report["shared_test_count"] == 2


def test_a_base_id_absent_from_head_and_the_junit_is_a_removal() -> None:
    baseline_tests = {"tests/a.py::test_keep": 1.0, "tests/gone.py::test_real": 50.0}
    report = baseline.verify_durations(
        baseline_tests,
        {"tests/a.py::test_keep": 1.0},
        base_ids=set(baseline_tests),
        head_ids={"tests/a.py::test_keep"},
    )

    assert report["removed_test_count"] == 1
    assert report["removed_baseline_seconds"] == pytest.approx(50.0)


def ceiling_verdict_for_uniform_slowdown(slowdown: float) -> dict[str, object]:
    recorded = {f"tests/a.py::test_{index}": 1.0 for index in range(100)}
    merged = {f"tests/m.py::test_{index}": 10.0 for index in range(10)}
    added = {"tests/new.py::test_tiny": 0.1}
    baseline_tests = {**recorded, "tests/pad.py::test_pad": 10000.0}
    base_ids = {*recorded, *merged}
    pr = {nodeid: seconds * slowdown for nodeid, seconds in {**baseline_tests, **merged}.items()}
    pr.update(added)
    return baseline.verify_durations(
        baseline_tests, pr, base_ids=base_ids, head_ids=base_ids | set(added), ceiling_seconds=215.0
    )


def test_the_ceiling_verdict_does_not_depend_on_runner_speed() -> None:
    steady = ceiling_verdict_for_uniform_slowdown(1.0)
    slower = ceiling_verdict_for_uniform_slowdown(1.3)

    assert steady["tier_measured_seconds"] == pytest.approx(100.0)
    assert slower["tier_measured_seconds"] == pytest.approx(steady["tier_measured_seconds"])
    assert slower["tier_measured_divisor"] == pytest.approx(1.3)
    assert slower["tier_total_seconds"] == pytest.approx(steady["tier_total_seconds"])
    assert slower["ceiling_rule_fired"] is steady["ceiling_rule_fired"] is False
    assert slower["over_ceiling"] is steady["over_ceiling"] is False


def test_the_measured_tier_time_is_left_raw_without_a_median_ratio() -> None:
    report = baseline.verify_durations(
        {"tests/pad.py::test_pad": 5.0},
        {"tests/m.py::test_one": 7.0},
        base_ids={"tests/m.py::test_one"},
        head_ids={"tests/m.py::test_one"},
    )

    assert report["median_test_ratio"] is None
    assert report["tier_measured_divisor"] == 1.0
    assert report["tier_measured_seconds"] == pytest.approx(7.0)


def test_the_base_fast_set_is_derived_from_the_marker_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    items = [
        {"id": "t.py::fast_only", "markers": ["fast", "unit"]},
        {"id": "t.py::fast_slow", "markers": ["fast", "slow"]},
        {"id": "t.py::fast_stress", "markers": ["fast", "stress"]},
        {"id": "t.py::fast_heavy", "markers": ["fast", "resource_heavy"]},
        {"id": "t.py::fast_live", "markers": ["fast", "live_integration"]},
        {"id": "t.py::medium", "markers": ["medium"]},
        {"id": "t.py::unmarked", "markers": []},
    ]
    manifest.write_text(json.dumps({"version": 1, "items": items}), encoding="utf-8")

    assert baseline.read_base_fast_ids(manifest) == {"t.py::fast_only"}


@pytest.mark.parametrize("content", ["not json", "[]", '{"items": 3}', '{"items": [{"id": "a"}]}'])
def test_a_malformed_base_manifest_is_rejected(tmp_path: Path, content: str) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(content, encoding="utf-8")

    with pytest.raises(baseline.BaselineError):
        baseline.read_base_fast_ids(manifest)


def test_head_ids_read_the_collected_list_and_ignore_the_deselected_one(tmp_path: Path) -> None:
    path = tmp_path / "head-ids.json"
    path.write_text(json.dumps({"schema": 1, "collected": ["a::x"], "deselected": ["b::y"]}), encoding="utf-8")

    assert baseline.read_head_fast_ids(path) == {"a::x"}
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(baseline.BaselineError):
        baseline.read_head_fast_ids(path)


def module_ids(modules: int, per_module: int, seconds: float) -> dict[str, float]:
    return {
        f"tests/test_mod_{module:02d}.py::test_{index:03d}": seconds
        for module in range(modules)
        for index in range(per_module)
    }


def test_conftest_change_slowing_every_shared_test_ten_percent_is_charged_about_ten_percent_of_the_tier() -> None:
    base = module_ids(20, 10, 4.0)
    slowed = {nodeid: seconds * 1.1 for nodeid, seconds in base.items()}

    report = check(base, slowed, touched_paths=["tests/unit/conftest.py"])

    assert report["shared_growth_available"] is True
    assert report["shared_growth_global_trigger"] is True
    assert report["shared_growth_seconds"] == pytest.approx(0.1 * sum(base.values()))
    assert report["shared_growth_would_block"] is True


@pytest.mark.parametrize("trigger", ["pyproject.toml", "pytest.ini", "uv.lock"])
def test_pytest_settings_and_lockfile_changes_charge_all_shared_tests(trigger: str) -> None:
    base = module_ids(20, 10, 4.0)
    slowed = {nodeid: seconds * 1.1 for nodeid, seconds in base.items()}

    report = check(base, slowed, touched_paths=[trigger])

    assert report["shared_growth_global_trigger"] is True
    assert report["shared_growth_seconds"] == pytest.approx(80.0)


def test_runner_slowdown_without_code_change_is_charged_about_zero(tmp_path: Path) -> None:
    base = module_ids(20, 10, 4.0)
    baseline_dir = tmp_path / "baseline"
    source = write_run(tmp_path, "source", {}, best_seconds=0.5)
    (source / "junit.xml").write_text(
        '<testsuite name="fast">\n'
        + "\n".join(
            f'<testcase classname="x" file="{nodeid.partition("::")[0]}" name="{nodeid.partition("::")[2]}" '
            f'time="{seconds}" />'
            for nodeid, seconds in base.items()
        )
        + "\n</testsuite>\n",
        encoding="utf-8",
    )
    built, _rejected = baseline.build_baseline(
        [{"run_id": 1, "pr": 1, "sha": "a", "artifact_id": 1, "dir": str(source)}], GENERATED_AT
    )
    baseline.write_sharded_baseline(baseline_dir, anchored(built))
    slow = write_run(tmp_path, "slow", {}, best_seconds=0.65)
    (slow / "junit.xml").write_text(
        '<testsuite name="fast">\n'
        + "\n".join(
            f'<testcase classname="x" file="{nodeid.partition("::")[0]}" name="{nodeid.partition("::")[2]}" '
            f'time="{seconds * 1.3}" />'
            for nodeid, seconds in base.items()
        )
        + "\n</testsuite>\n",
        encoding="utf-8",
    )
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"changed_paths": ["tests/conftest.py"]}), encoding="utf-8")
    base_path, head_path = id_paths(slow, base=set(base), head=set(base))

    report = baseline.verify_run(baseline_dir, slow, base_path, head_path, ceiling_file(slow), decision)

    assert report["shared_growth_seconds"] == pytest.approx(0.0, abs=1.0)
    assert report["shared_growth_would_block"] is False


def test_untouched_module_slowdown_is_not_charged() -> None:
    base = module_ids(20, 10, 4.0)
    slowed = {
        nodeid: seconds * 1.5 if nodeid.startswith("tests/test_mod_07.py") else seconds
        for nodeid, seconds in base.items()
    }

    report = check(base, slowed, touched_paths=["tests/test_mod_00.py"])

    assert report["shared_growth_seconds"] == 0.0
    assert report["shared_growth_module_count"] == 0


def test_touched_module_slowdown_is_charged_after_control_normalization() -> None:
    base = module_ids(20, 10, 4.0)
    slowed = {
        nodeid: seconds * 1.05 * (1.5 if nodeid.startswith("tests/test_mod_03.py") else 1.0)
        for nodeid, seconds in base.items()
    }

    report = check(base, slowed, touched_paths=["tests/test_mod_03.py"])

    assert report["shared_growth_divisor"] == pytest.approx(1.05)
    assert report["shared_growth_seconds"] == pytest.approx(20.0)
    assert report["shared_growth_modules"] == [{"module": "tests/test_mod_03.py", "seconds": pytest.approx(20.0)}]


def test_module_growth_under_the_floor_is_not_charged() -> None:
    base = module_ids(20, 10, 4.0)
    slowed = dict(base)
    slowed["tests/test_mod_03.py::test_000"] = 4.2

    report = check(base, slowed, touched_paths=["tests/test_mod_03.py"])

    assert report["shared_growth_seconds"] == 0.0


def test_shared_growth_is_unavailable_without_the_path_decision() -> None:
    base = module_ids(20, 10, 4.0)

    report = check(base, {nodeid: seconds * 1.1 for nodeid, seconds in base.items()})

    assert report["shared_growth_available"] is False
    assert report["shared_growth_seconds"] == 0.0
    assert report["ratio_divisor"] == 1.0


def test_tight_ratio_rule_would_block_without_changing_the_verdict() -> None:
    base = module_ids(100, 10, 4.0)
    slowed = {nodeid: seconds * 1.12 for nodeid, seconds in base.items()}

    report = check(base, slowed)

    assert report["verdict"] == "pass"
    assert report["tight_ratio_would_block"] is True


def test_tight_ratio_rule_reports_calibration_only_and_control_normalized_variants() -> None:
    base = module_ids(100, 10, 4.0)
    slowed = {nodeid: seconds * 1.12 for nodeid, seconds in base.items()}

    report = check(base, slowed, touched_paths=["tests/test_mod_00.py"])

    assert report["ratio_divisor"] == pytest.approx(1.12)
    assert report["tight_ratio_would_block"] is True
    assert report["tight_ratio_control_would_block"] is False
    assert report["control_sum_ratio"] == pytest.approx(1.0)
    assert report["sum_ratio"] == pytest.approx(1.12)


def test_product_only_slowdown_of_all_shared_tests_still_blocks_with_touched_paths_known() -> None:
    base = module_ids(100, 10, 4.0)
    slowed = {nodeid: seconds * 1.35 for nodeid, seconds in base.items()}

    report = check(base, slowed, touched_paths=["benchbox/core/engine.py"])

    assert report["delta_seconds"] > 360.0
    assert report["sum_ratio"] == pytest.approx(1.35)
    assert report["ratio_rule_fired"] is True
    assert report["verdict"] == "would-block"
    assert report["control_sum_ratio"] == pytest.approx(1.0)


def test_removed_test_still_collected_under_deselected_markers_gets_no_marker_credit() -> None:
    base = ids(10, 2.0)
    moved_out = "tests/test_sample.py::test_0003"
    gone = "tests/test_sample.py::test_0004"
    current = {nodeid: seconds for nodeid, seconds in base.items() if nodeid not in {moved_out, gone}}

    report = baseline.verify_durations(
        base, current, base_ids=set(base), head_ids=set(current), head_deselected={moved_out}
    )

    assert report["removed_test_count"] == 2
    assert report["marker_credit_refused"] == [moved_out]
    assert report["marker_credit_refused_seconds"] == pytest.approx(2.0)
    assert report["net_added_seconds"] == pytest.approx(-4.0)
    assert report["net_added_without_marker_credit_seconds"] == pytest.approx(-2.0)
    assert report["verdict"] == "pass"


def test_marker_escape_alone_never_changes_the_verdict_or_exit_code() -> None:
    base = ids(10, 2.0)
    escaped = [f"tests/test_sample.py::test_{index:04d}" for index in range(1, 5)]
    current = {nodeid: seconds for nodeid, seconds in base.items() if nodeid not in escaped}
    added = {"tests/test_new.py::test_new": 9.0}

    report = baseline.verify_durations(
        base,
        {**current, **added},
        base_ids=set(base),
        head_ids=set(current) | set(added),
        head_deselected=set(escaped),
    )

    assert report["marker_credit_refused_count"] == 4
    assert report["marker_escape_would_block"] is True
    assert report["verdict"] == "pass"


def test_junit_and_head_manifest_mismatches_are_counted() -> None:
    base = ids(10, 2.0)
    head = set(base) - {"tests/test_sample.py::test_0001"}
    head.add("tests/test_sample.py::test_0099")
    current = {nodeid: seconds for nodeid, seconds in base.items() if nodeid != "tests/test_sample.py::test_0002"}

    report = baseline.verify_durations(base, current, base_ids=set(base), head_ids=head)

    assert report["junit_not_in_head_count"] == 1
    assert report["junit_not_in_head"] == ["tests/test_sample.py::test_0001"]
    assert report["head_not_in_junit_count"] == 2


def test_markdown_summarizes_shared_growth_marker_credit_and_mismatch_counts() -> None:
    base = module_ids(20, 10, 4.0)
    slowed = {nodeid: seconds * 1.1 for nodeid, seconds in base.items()}
    report = check(base, slowed, touched_paths=["pyproject.toml"], head_deselected={"tests/gone.py::test_a"})
    report.update({"speed_factor": 1.0, "collection_max_seconds": 1.0})

    text = baseline.verify_markdown(report, mode="block")

    assert "Shared-test growth" in text
    assert "`pyproject.toml`" in text
    assert "Removed tests still in the head manifest under deselected markers" in text
    assert "Junit ids missing from the head manifest | 0" in text
    assert "Head manifest ids missing from junit | 0" in text
    assert "1.10 and 150 s" in text


def test_marker_escape_for_a_removed_id_missing_from_the_baseline_is_listed_as_unpriced() -> None:
    base = ids(10, 2.0)
    unbaselined = "tests/test_sample.py::test_merged_since_refresh"
    base_ids = set(base) | {unbaselined}
    current = {nodeid: seconds for nodeid, seconds in base.items() if nodeid != "tests/test_sample.py::test_0003"}

    report = baseline.verify_durations(
        base,
        current,
        base_ids=base_ids,
        head_ids=set(current),
        head_deselected={unbaselined, "tests/test_sample.py::test_0003"},
    )

    assert report["marker_credit_refused_count"] == 2
    assert report["marker_credit_refused_unpriced"] == [unbaselined]
    assert report["marker_credit_refused_unpriced_count"] == 1
    assert report["marker_credit_refused_seconds"] == pytest.approx(2.0)


FIRST_USER = "tests/test_sample.py::TestSample::test_first_user"


def write_phases(run: Path, fixtures: list[dict[str, object]]) -> None:
    lines = [json.dumps({"kind": "header", "schema": 1})]
    lines += [json.dumps({"kind": "fixture", "scope": "module", "worker": "main", **item}) for item in fixtures]
    (run / "phases.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def fixture_run(
    tmp_path: Path, fixtures: list[dict[str, object]], first_user_seconds: float
) -> tuple[Path, dict[str, object]]:
    baseline_dir = committed_baseline(tmp_path, cases(1000, 0.328))
    run = write_run(
        tmp_path,
        "fixture_run",
        {**cases(1000, 0.328), "test_first_user": first_user_seconds, "test_second_user": 0.1},
        best_seconds=0.5,
    )
    write_phases(run, fixtures)
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"changed_paths": ["tests/test_sample.py"]}), encoding="utf-8")
    base_ids = {nodeid for nodeid in baseline.read_run_samples(run) if "_user" not in nodeid}
    base_path, head_path = id_paths(run, base=base_ids)
    report = baseline.verify_run(baseline_dir, run, base_path, head_path, ceiling_file(run), decision)
    return run, report


def new_fixture(seconds: float, location: str = "tests/test_sample.py:7") -> dict[str, object]:
    return {"name": "corpus", "location": location, "seconds": seconds, "test": FIRST_USER}


def test_new_module_fixture_stays_in_the_net_and_the_users_bucket_and_is_listed(tmp_path: Path) -> None:
    _run, report = fixture_run(tmp_path, [new_fixture(2.9)], first_user_seconds=3.0)

    assert report["new_fixture_count"] == 1
    assert report["new_fixture_seconds"] == pytest.approx(2.9)
    slowest_added = report["slowest_added"]
    assert isinstance(slowest_added, list)
    slowest = {item["id"]: item for item in slowest_added}
    assert slowest[FIRST_USER]["seconds"] == pytest.approx(3.0)
    assert slowest[FIRST_USER]["new_fixture_seconds"] == pytest.approx(2.9)
    assert report["added_seconds"] == pytest.approx(3.1)
    assert report["net_added_seconds"] == pytest.approx(3.1)
    assert report["bucket_would_block_count"] == 0
    assert report["bucket_warn_count"] == 1
    assert report["new_fixture_warn_count"] == 1
    assert report["new_fixture_would_block"] is False
    assert report["verdict"] == "pass"


@pytest.mark.parametrize(
    ("seconds", "blocking", "warning"), [(3.5, 1, 0), (3.0, 0, 1), (1.5, 0, 1), (1.0, 0, 0), (0.4, 0, 0)]
)
def test_new_fixture_setup_buckets_are_report_only(tmp_path: Path, seconds: float, blocking: int, warning: int) -> None:
    _run, report = fixture_run(tmp_path, [new_fixture(seconds)], first_user_seconds=seconds + 0.1)

    assert report["new_fixture_would_block_count"] == blocking
    assert report["new_fixture_warn_count"] == warning
    assert report["new_fixture_would_block"] is bool(blocking)
    assert report["verdict"] == "pass"
    assert "New non-function fixtures" in baseline.verify_markdown(report)


BUCKET_KEYS = (
    "added_seconds",
    "net_added_seconds",
    "bucket_would_block_count",
    "bucket_warn_count",
    "report_only_would_block",
    "verdict",
)
FIXTURE_CASES = {
    "split": [{**new_fixture(0.9), "name": f"small{index}"} for index in range(3)],
    "two_warn": [{**new_fixture(1.5), "name": f"warn{index}"} for index in range(2)],
    "single_flagged": [new_fixture(2.0)],
    "unchanged_file": [new_fixture(2.0, "tests/other.py:3")],
    "nested": [new_fixture(0.3, "tests/test_sample.py:3"), {**new_fixture(0.2), "name": "outer"}],
}


@pytest.mark.parametrize("case", sorted(FIXTURE_CASES))
def test_phases_never_change_the_bucket_or_net(tmp_path: Path, case: str) -> None:
    run, with_phases = fixture_run(tmp_path, FIXTURE_CASES[case], first_user_seconds=3.2)
    (run / "phases.jsonl").unlink()
    baseline_dir = tmp_path / "baseline"
    base_path, head_path = run.parent / "fixture_run-base-manifest.json", run.parent / "fixture_run-head-ids.json"
    decision = tmp_path / "decision.json"

    without = baseline.verify_run(baseline_dir, run, base_path, head_path, ceiling_file(run), decision)

    for key in BUCKET_KEYS:
        assert with_phases[key] == without[key]
    slowest_added = with_phases["slowest_added"]
    assert isinstance(slowest_added, list)
    assert slowest_added[0]["seconds"] == pytest.approx(3.2)
    assert with_phases["bucket_would_block_count"] == 1


def test_fixture_in_an_unchanged_file_is_not_listed(tmp_path: Path) -> None:
    _run, report = fixture_run(tmp_path, [new_fixture(2.9, "tests/other.py:3")], first_user_seconds=3.0)

    assert report["new_fixture_count"] == 0
    assert report["new_fixture_seconds"] == 0.0


def test_ceiling_rule_is_identical_with_and_without_phases() -> None:
    base = ids(100, 0.3)
    first = "tests/test_sample.py::test_new_first"
    head = {**base, first: 3.0}
    phases = {
        "fixtures": [{"name": "corpus", "location": "tests/test_sample.py:7", "test": first, "seconds": 2.9}],
    }
    tier = sum(base.values())
    kwargs = {"base_ids": set(base), "head_ids": set(head), "ceiling_seconds": tier + 2.0}

    plain = baseline.verify_durations(base, head, **kwargs)
    touched = ["tests/test_sample.py"]
    fixtures = baseline.new_fixture_report(phases, touched, block_seconds=3.0, warn_seconds=1.0)
    phased = baseline.verify_durations(base, head, **kwargs, touched_paths=touched)
    baseline.attach_fixture_report(phased, fixtures)

    assert plain["ceiling_rule_fired"] is True
    for key in ("ceiling_rule_fired", "verdict", "net_added_seconds", "tier_after_seconds", "net_budget_would_block"):
        assert phased[key] == plain[key]


def test_run_without_phases_keeps_junit_time_and_says_fixtures_were_not_computed(tmp_path: Path) -> None:
    run, _report = fixture_run(tmp_path, [new_fixture(2.9)], first_user_seconds=3.0)
    (run / "phases.jsonl").unlink()
    baseline_dir = tmp_path / "baseline"
    base_path, head_path = run.parent / "fixture_run-base-manifest.json", run.parent / "fixture_run-head-ids.json"

    report = baseline.verify_run(baseline_dir, run, base_path, head_path, ceiling_file(run))

    assert report["added_seconds"] == pytest.approx(3.1)
    assert report["fixture_phases_available"] is False
    assert "no phases.jsonl" in baseline.verify_markdown(report)


def test_unreadable_phases_are_reported_and_do_not_change_the_verdict(tmp_path: Path) -> None:
    run, _report = fixture_run(tmp_path, [new_fixture(2.9)], first_user_seconds=3.0)
    (run / "phases.jsonl").write_text("not json\n", encoding="utf-8")
    baseline_dir = tmp_path / "baseline"
    base_path, head_path = run.parent / "fixture_run-base-manifest.json", run.parent / "fixture_run-head-ids.json"

    report = baseline.verify_run(baseline_dir, run, base_path, head_path, ceiling_file(run))

    assert report["verdict"] == "pass"
    assert "not JSON" in baseline.verify_markdown(report)


def net_case(extra: dict[str, float], *, tier_over: bool | None, tmp_path: Path) -> dict[str, object]:
    baseline_dir = committed_baseline(tmp_path, cases(100, 0.3))
    if tier_over is not None:
        manifest_path = baseline_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["ceiling_state"] = {"over": tier_over}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    run = write_run(tmp_path, "net_case", {**cases(100, 0.3), **extra})
    base = {nodeid for nodeid in baseline.read_run_samples(run) if nodeid.rsplit("::", 1)[-1] in cases(100, 0)}
    return verify_files(baseline_dir, run, base=base)


def spread(total: float, count: int) -> dict[str, float]:
    return {f"test_added_{index}": total / count for index in range(count)}


def test_a_pull_request_adding_six_seconds_net_blocks(tmp_path: Path) -> None:
    report = net_case(spread(6.0, 12), tier_over=None, tmp_path=tmp_path)

    assert report["net_added_seconds"] == pytest.approx(6.0)
    assert report["net_budget_rule_fired"] is True
    assert report["verdict"] == "would-block"


def test_a_pull_request_adding_under_the_budget_passes(tmp_path: Path) -> None:
    report = net_case(spread(4.9, 10), tier_over=None, tmp_path=tmp_path)

    assert report["net_budget_seconds"] == 5.0
    assert report["net_budget_rule_fired"] is False
    assert report["verdict"] == "pass"


def test_a_tier_over_its_ceiling_gets_a_zero_budget(tmp_path: Path) -> None:
    report = net_case(spread(1.0, 4), tier_over=True, tmp_path=tmp_path)

    assert report["net_budget_seconds"] == 0.0
    assert report["net_budget_rule_fired"] is True
    assert report["verdict"] == "would-block"


def test_a_tier_within_its_ceiling_keeps_the_five_second_budget(tmp_path: Path) -> None:
    report = net_case(spread(1.0, 4), tier_over=False, tmp_path=tmp_path)

    assert report["net_budget_seconds"] == 5.0
    assert report["verdict"] == "pass"


def test_a_single_3_48_second_test_with_a_net_under_budget_passes() -> None:
    base = {"tests/a.py::test_keep": 1.0}
    pr = {**base, "tests/new.py::test_big": 3.48}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=set(pr))

    assert report["bucket_would_block"] is True
    assert report["net_added_seconds"] == pytest.approx(3.48)
    assert report["verdict"] == "pass"


def test_the_bucket_never_blocks_however_slow_the_added_test() -> None:
    base = ids(10, 1.0)
    removed = {f"tests/gone.py::test_{index}": 20.0 for index in range(2)}
    pr = {**base, "tests/new.py::test_big": 30.0}

    report = baseline.verify_durations({**base, **removed}, pr, base_ids={*base, *removed}, head_ids=set(pr))

    assert report["bucket_would_block"] is True
    assert report["net_added_seconds"] < 0
    assert report["verdict"] == "pass"


def test_the_marker_flag_does_not_echo_a_net_budget_hit() -> None:
    base = ids(10, 1.0)
    pr = {**base, "tests/new.py::test_big": 9.0}

    report = baseline.verify_durations(base, pr, base_ids=set(base), head_ids=set(pr))

    assert report["net_budget_would_block"] is True
    assert report["marker_escape_would_block"] is False


def test_the_marker_flag_fires_when_refused_credit_moves_net_over_budget() -> None:
    base = ids(10, 2.0)
    escaped = [f"tests/test_sample.py::test_{index:04d}" for index in range(1, 4)]
    kept = {nodeid: seconds for nodeid, seconds in base.items() if nodeid not in escaped}
    added = {"tests/new.py::test_new": 3.0, "tests/new.py::test_new2": 3.0}

    report = baseline.verify_durations(
        base,
        {**kept, **added},
        base_ids=set(base),
        head_ids=set(kept) | set(added),
        head_deselected=set(escaped),
    )

    assert report["net_added_seconds"] == pytest.approx(0.0)
    assert report["net_added_without_marker_credit_seconds"] == pytest.approx(6.0)
    assert report["marker_escape_would_block"] is True
    assert report["verdict"] == "pass"


def test_the_summary_labels_each_rule_blocking_or_report_only() -> None:
    base = {"tests/a.py::test_keep": 1.0}
    report = check(base, base)
    report.update({"speed_factor": 1.0, "collection_max_seconds": None})

    text = baseline.verify_markdown(report, mode="block")

    assert "Net budget (blocking)" in text
    assert "Per-test bucket (report only)" in text


def set_exponent(baseline_dir: Path, exponent: float | None) -> None:
    path = baseline_dir / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if exponent is None:
        manifest.pop("calibration_exponent", None)
    else:
        manifest["calibration_exponent"] = exponent
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def test_verify_normalizes_with_the_manifest_exponent(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    set_exponent(baseline_dir, 1.6)
    slow = write_run(tmp_path, "slow", cases(50, 2.0 * (0.85 / 0.5) ** 1.6), best_seconds=0.85)

    report = verify_files(baseline_dir, slow)

    assert report["speed_factor"] == pytest.approx((0.5 / 0.85) ** 1.6)
    assert report["sum_ratio"] == pytest.approx(1.0)
    assert report["verdict"] == "pass"


def test_verify_without_a_manifest_exponent_normalizes_linearly(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    set_exponent(baseline_dir, None)
    slow = write_run(tmp_path, "slow", cases(50, 3.4), best_seconds=0.85)

    report = verify_files(baseline_dir, slow)

    assert report["speed_factor"] == pytest.approx(0.5 / 0.85)
    assert report["sum_ratio"] == pytest.approx(1.0)


def set_speed_model(
    baseline_dir: Path, factors: dict[str, float], intercept: float = 0.0, exponent: float = 1.0
) -> None:
    path = baseline_dir / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["calibration_exponent"] = exponent
    manifest["speed_model"] = {
        "anchor": baseline.ANCHOR_MODEL,
        "anchor_kind": "model",
        "calibration_intercept": intercept,
        "factors": {model: {"factor": factor, "runs": 3} for model, factor in factors.items()},
    }
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def label_cpu(run: Path, model: object) -> None:
    path = run / "calibration.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**payload, "cpu_model": model}), encoding="utf-8")


@pytest.mark.parametrize("model", [["cpu"], {"name": "cpu"}])
def test_verify_rejects_malformed_cpu_model(tmp_path: Path, model: object) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0))
    run = write_run(tmp_path, "invalid", cases(50, 2.0))
    label_cpu(run, model)

    report = verify_files(baseline_dir, run)
    assert report["verdict"] == "rejected"
    assert "cpu_model" in report["reason"]


def test_verify_divides_a_known_cpu_model_by_its_factor_whatever_its_calibration(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    set_speed_model(baseline_dir, {"fast cpu": 0.5})
    run = write_run(tmp_path, "fast", cases(50, 1.0), best_seconds=3.0)
    label_cpu(run, "fast cpu")

    report = verify_files(baseline_dir, run)

    assert report["speed_source"] == "model"
    assert report["speed_factor"] == pytest.approx(2.0)
    assert report["sum_ratio"] == pytest.approx(1.0)


@pytest.mark.parametrize("model", ["unseen cpu", None])
def test_verify_maps_an_unknown_cpu_model_through_the_calibration_law_in_anchor_units(
    tmp_path: Path, model: str | None
) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    set_speed_model(baseline_dir, {"fast cpu": 0.5}, intercept=0.2, exponent=1.5)
    run = write_run(tmp_path, "other", cases(50, 2.0), best_seconds=0.5)
    label_cpu(run, model)

    report = verify_files(baseline_dir, run)

    assert report["speed_source"] == "calibration"
    assert report["speed_factor"] == pytest.approx(math.exp(-0.2))


def test_verify_applies_the_anchor_model_ceiling_without_conversion(tmp_path: Path) -> None:
    baseline_dir = committed_baseline(tmp_path, cases(50, 2.0), best_seconds=0.5)
    set_speed_model(baseline_dir, {}, intercept=0.2, exponent=1.5)
    run = write_run(tmp_path, "other", cases(50, 2.0), best_seconds=0.5)
    ceiling = ceiling_file(run, seconds=1000.0)

    report = verify_files(baseline_dir, run, ceiling=ceiling)

    assert report["ceiling_seconds"] == 1000.0
