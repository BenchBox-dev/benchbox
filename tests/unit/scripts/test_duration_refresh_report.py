from __future__ import annotations

import json
import math
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts import build_fast_duration_baseline as baseline, duration_refresh_report as report

pytestmark = [pytest.mark.unit, pytest.mark.fast]

FAST_DIR = report.FAST_BASELINE_PATH
MEDIUM_FILE = report.MEDIUM_DURATIONS_PATH
START = datetime(2026, 10, 1, tzinfo=timezone.utc)


def stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def git(repo: Path, *args: str, date: datetime | None = None) -> str:
    env = {"GIT_COMMITTER_DATE": stamp(date), "GIT_AUTHOR_DATE": stamp(date)} if date else {}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env={**os.environ, **env},
    ).stdout


def job(name: str, start: int, end: int, steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    base = START
    return {
        "name": name,
        "started_at": stamp(base + timedelta(seconds=start)),
        "completed_at": stamp(base + timedelta(seconds=end)),
        "steps": steps or [],
    }


def fast_jobs(seconds: int) -> dict[str, Any]:
    step = job("Run fast tests", 10, 10 + seconds)
    return {"jobs": [job("fast", 0, seconds + 100, [step])]}


def test_step_seconds_reads_the_named_step_and_ignores_other_jobs() -> None:
    assert report.step_seconds(fast_jobs(535)) == 535.0
    assert report.step_seconds({"jobs": [job("other", 0, 5)]}) is None
    assert report.step_seconds(None) is None
    assert report.step_seconds({"jobs": [{"steps": [{"name": "Run fast tests", "started_at": "x"}]}]}) is None


def test_medium_path_is_collect_plus_the_slowest_shard() -> None:
    jobs = {
        "jobs": [
            job("medium-collect", 0, 100),
            *(job(f"medium-test (shard {index})", 100, 100 + 200 + index * 10) for index in range(4)),
            job("fast", 0, 9999),
        ]
    }
    assert report.medium_path_seconds(jobs) == 100 + 230
    jobs["jobs"].pop(1)
    assert report.medium_path_seconds(jobs) is None


def write_source_run(root: Path, run_id: int, model: str | None, collection: float | None) -> Path:
    run_dir = root / f"run-{run_id}"
    run_dir.mkdir(parents=True)
    payload: dict[str, Any] = {"schema": 1, "workload": {"best_seconds": 1.0}}
    if model:
        payload["cpu_model"] = model
    if collection is not None:
        payload["collection"] = {"max_seconds": collection}
    (run_dir / "calibration.json").write_text(json.dumps(payload), encoding="utf-8")
    return run_dir


@pytest.fixture
def samples(tmp_path: Path) -> list[report.StepSample]:
    runs = tmp_path / "runs"
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    entries = []
    plan = [(1, "Fast CPU", 500, 10.0), (2, "Slow CPU", 860, 11.0), (3, "Fast CPU", 540, 12.0), (4, None, 600, None)]
    for run_id, model, seconds, collection in plan:
        run_dir = write_source_run(runs, run_id, model, collection)
        entries.append({"run_id": run_id, "pr": run_id, "sha": "a", "artifact_id": run_id, "dir": str(run_dir)})
        (jobs / f"pr-{run_id}.json").write_text(json.dumps(fast_jobs(seconds)), encoding="utf-8")
    (tmp_path / "manifest.json").write_text(json.dumps(entries), encoding="utf-8")
    trunk = tmp_path / "trunk"
    write_source_run(trunk, 9, "Fast CPU", 9.0)
    trunk.joinpath("jobs-9.json").write_text(json.dumps(fast_jobs(520)), encoding="utf-8")
    loaded = report.load_pr_samples(tmp_path / "manifest.json", jobs)
    return loaded + report.load_trunk_samples(trunk)


def test_samples_carry_cpu_model_step_and_collection_time(samples: list[report.StepSample]) -> None:
    assert [(s.source, s.cpu_model, s.step_seconds) for s in samples] == [
        ("pr", "Fast CPU", 500.0),
        ("pr", "Slow CPU", 860.0),
        ("pr", "Fast CPU", 540.0),
        ("pr", "unknown", 600.0),
        ("trunk", "Fast CPU", 520.0),
    ]


def test_cpu_model_table_reports_medians_per_source_and_model(samples: list[report.StepSample]) -> None:
    lines = report.cpu_model_markdown(samples)
    assert "| pr | `Fast CPU` | 2 | 520.0 | 500.0 | 540.0 | 11.00 |" in lines
    assert "| pr | `Slow CPU` | 1 | 860.0 | 860.0 | 860.0 | 11.00 |" in lines
    assert "| trunk | `Fast CPU` | 1 | 520.0 | 520.0 | 520.0 | 9.00 |" in lines
    assert any(line.startswith("| pr | `unknown` | 1 | 600.0") for line in lines)


def test_collection_trend_compares_older_and_newer_halves(samples: list[report.StepSample]) -> None:
    assert report.collection_trend_markdown(samples)[0].startswith("Collection time trend: fewer than 4")
    more = [report.StepSample("pr", index, "m", None, value) for index, value in enumerate([10.0, 10.0, 12.0, 14.0], 1)]
    assert "older half median 10.00 s, newer half median 13.00 s (+30.0%)" in report.collection_trend_markdown(more)[0]


def commit_manifest(
    repo: Path, when: datetime, total: float | None, reference: float = 1.0, medium_sum: float | None = None
) -> None:
    fast = repo / FAST_DIR
    fast.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema": 1,
        "generated_at": stamp(when),
        "reference_calibration_best_seconds": reference,
    }
    if total is not None:
        manifest["ceiling_state"] = {"over": False, "total_seconds": total, "ceiling_seconds": 9999.0, "issue": None}
    (fast / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    paths = [FAST_DIR]
    if medium_sum is not None:
        (repo / MEDIUM_FILE).write_text(
            json.dumps(
                {
                    "tests": {"tests/m.py::t": {"p95_seconds": 1.0}},
                    "default_seconds": 0.1,
                    "normalized_trend": {
                        "generated_at": stamp(when),
                        "normalized_sum": medium_sum / 2.0,
                        "median_raw_seconds": medium_sum,
                        "runs": 5,
                        "skipped_runs": 0,
                    },
                }
            ),
            encoding="utf-8",
        )
        paths.append(MEDIUM_FILE)
    git(repo, "add", *paths)
    git(repo, "commit", "-q", "-m", "refresh", date=when)


def history_repo(tmp_path: Path, weeks: list[tuple[float | None, float | None]]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    for index, (total, medium) in enumerate(weeks):
        commit_manifest(repo, START + timedelta(days=7 * index), total, 2.0, medium)
    return repo


def trends_for(repo: Path) -> dict[str, report.Trend]:
    history = report.history_points(repo, repo / FAST_DIR, repo / MEDIUM_FILE)
    return {trend.tier: trend for trend in report.evaluate_trends(history)}


def test_trend_keeps_fast_totals_in_the_common_baseline_units(tmp_path: Path) -> None:
    repo = history_repo(tmp_path, [(1000.0, 200.0), (1000.0, 200.0)])
    trends = trends_for(repo)
    assert [point.normalized for point in trends["fast"].points] == [1000.0, 1000.0]
    assert [point.normalized for point in trends["medium"].points] == [100.0, 100.0]


def trend_manifest(when: datetime, total: float, reference: float, exponent: float | None, anchor_kind: str | None):
    manifest: dict[str, Any] = {
        "generated_at": stamp(when),
        "reference_calibration_best_seconds": reference,
        "ceiling_state": {"total_seconds": total},
    }
    if exponent is not None:
        manifest["calibration_exponent"] = exponent
    if anchor_kind is not None:
        manifest["speed_model"] = {
            "anchor": "m",
            "anchor_kind": anchor_kind,
            "calibration_intercept": 0.0,
            "factors": {},
        }
    return manifest


def test_trend_points_carry_the_raw_total_the_anchor_flag_and_the_effective_reference() -> None:
    legacy = report._fast_point(trend_manifest(START, 1000.0, 2.0, None, None))
    squared = report._fast_point(trend_manifest(START, 1000.0, 2.0, 2.0, "median"))
    assert legacy is not None and squared is not None
    assert (legacy.normalized, legacy.reference, legacy.exponent, legacy.anchored) == (1000.0, 2.0, 1.0, False)
    assert (squared.normalized, squared.reference, squared.exponent, squared.anchored) == (1000.0, 2.0, 2.0, False)


def test_an_anchored_trend_point_is_the_recorded_total_and_earlier_points_align_to_the_first_one() -> None:
    older = report._fast_point(trend_manifest(START, 1000.0, 2.0, None, None))
    first = report._fast_point(trend_manifest(START + timedelta(days=7), 1250.0, 2.5, 1.0, "model"))
    second = report._fast_point(trend_manifest(START + timedelta(days=14), 1300.0, 2.5, 1.0, "model"))
    assert older is not None and first is not None and second is not None
    assert first.anchored and first.normalized == 1250.0

    aligned = report._align_fast_points({point.date: point for point in (older, first, second)})

    assert [aligned[date].normalized for date in sorted(aligned)] == pytest.approx([1250.0, 1250.0, 1300.0])


@pytest.mark.parametrize("exponent", [1.45, 2.0])
@pytest.mark.parametrize("kind", [None, "median"])
def test_a_constant_tier_gives_a_flat_trend_without_an_anchored_baseline(exponent: float, kind: str | None) -> None:
    tier = 40.0
    refs = [1.0, 1.3, 0.8, 1.1]
    points = {}
    for index, ref in enumerate(refs):
        point = report._fast_point(
            trend_manifest(START + timedelta(days=7 * index), tier * ref**exponent, ref, exponent, kind)
        )
        assert point is not None and not point.anchored
        points[point.date] = point

    aligned = report._align_fast_points(points)

    values = [aligned[date].normalized for date in sorted(aligned)]
    assert values == pytest.approx([values[0]] * len(refs))
    assert values[0] == pytest.approx(tier * refs[0] ** exponent)


@pytest.mark.parametrize("exponent", [1.45, 2.0])
def test_a_constant_tier_gives_a_flat_trend_across_the_move_to_an_anchored_baseline(exponent: float) -> None:
    tier = 40.0
    manifests = [
        trend_manifest(START, tier * 1.0**exponent, 1.0, exponent, None),
        trend_manifest(START + timedelta(days=7), tier * 1.3**exponent, 1.3, exponent, "median"),
        trend_manifest(START + timedelta(days=14), tier * 0.9**exponent, 0.9, exponent, "model"),
        trend_manifest(START + timedelta(days=21), tier * 0.9**exponent, 0.9, exponent, "model"),
    ]
    points = {}
    for manifest in manifests:
        point = report._fast_point(manifest)
        assert point is not None
        points[point.date] = point

    aligned = report._align_fast_points(points)

    values = [aligned[date].normalized for date in sorted(aligned)]
    assert values == pytest.approx([tier * 0.9**exponent] * 4)


def test_alarm_stays_silent_until_four_weeks_of_normalized_history(tmp_path: Path) -> None:
    repo = history_repo(tmp_path, [(1000.0, 200.0), (1000.0, 200.0), (2000.0, 400.0), (3000.0, 600.0)])
    trends = trends_for(repo)
    assert trends["fast"].span_days == 21
    assert not trends["fast"].armed
    assert not trends["fast"].alarm
    assert not report.alarm_payload(list(trends.values()))["alarm"]
    assert "silent (needs 28 days" in "\n".join(report.trend_markdown(list(trends.values())))


def test_alarm_fires_on_a_normalized_rise_once_history_spans_four_weeks(tmp_path: Path) -> None:
    repo = history_repo(tmp_path, [(1000.0, 200.0), (1010.0, 200.0), (990.0, 200.0), (1000.0, 200.0), (1300.0, 200.0)])
    trends = trends_for(repo)
    assert trends["fast"].armed
    assert trends["fast"].alarm
    assert trends["fast"].change == pytest.approx(0.3)
    assert not trends["medium"].alarm
    payload = report.alarm_payload(list(trends.values()))
    assert payload["alarm"] is True
    assert "rising" in "\n".join(report.trend_markdown(list(trends.values())))


def test_alarm_ignores_a_rise_within_the_threshold(tmp_path: Path) -> None:
    repo = history_repo(tmp_path, [(1000.0, 200.0)] * 4 + [(1100.0, 200.0)])
    assert trends_for(repo)["fast"].armed
    assert not trends_for(repo)["fast"].alarm


def test_history_before_the_first_recorded_ceiling_state_is_not_normalized_history(tmp_path: Path) -> None:
    repo = history_repo(tmp_path, [(None, 200.0), (None, 220.0), (1000.0, 240.0), (1000.0, 240.0)])
    trends = trends_for(repo)
    assert len(trends["fast"].points) == 2
    assert len(trends["medium"].points) == 2
    assert not trends["fast"].armed


def test_history_points_include_the_working_tree_refresh(tmp_path: Path) -> None:
    repo = history_repo(tmp_path, [(1000.0, 200.0)])
    later = START + timedelta(days=40)
    fast = repo / FAST_DIR
    manifest = json.loads((fast / "manifest.json").read_text(encoding="utf-8"))
    manifest["generated_at"] = stamp(later)
    manifest["ceiling_state"]["total_seconds"] = 1500.0
    (fast / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    trends = trends_for(repo)
    assert trends["fast"].armed
    assert trends["fast"].alarm


def write_medium_run(root: Path, run_id: int, sha: str, ids: list[str], timings: dict[str, float]) -> None:
    run_dir = root / f"run-{run_id}"
    (run_dir / "nodeids").mkdir(parents=True)
    (run_dir / "nodeids" / "medium-nodeids.txt").write_text("\n".join(ids) + "\n", encoding="utf-8")
    (run_dir / "sha.txt").write_text(sha + "\n", encoding="utf-8")
    for shard in range(4):
        shard_dir = run_dir / f"shard-{shard}"
        shard_dir.mkdir()
        cases = "".join(
            f'<testcase classname="tests.test_m" file="tests/test_m.py" name="{name}" time="{seconds}"/>'
            for name, seconds in (timings if shard == 0 else {}).items()
        )
        (shard_dir / f"shard-{shard}-junit.xml").write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
    jobs = {
        "jobs": [
            job("medium-collect", 0, 60),
            *(job(f"medium-test (shard {index})", 60, 60 + 100 * (index + 1)) for index in range(4)),
        ]
    }
    (run_dir / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")


def test_medium_growth_prices_added_and_removed_tests_by_trunk_shard_p50(tmp_path: Path) -> None:
    prefix = "tests/test_m.py::"
    write_medium_run(tmp_path, 1, "a" * 40, [prefix + "a", prefix + "b"], {"a": 1.0, "b": 2.0})
    write_medium_run(tmp_path, 2, "b" * 40, [prefix + "a", prefix + "b", prefix + "c"], {"a": 1.0, "b": 2.0, "c": 4.0})
    write_medium_run(tmp_path, 3, "c" * 40, [prefix + "a", prefix + "c", prefix + "d"], {"a": 1.0, "c": 6.0})
    runs = report.load_medium_runs(tmp_path, [3, 1, 2, 99])
    assert [run.run_id for run in runs] == [1, 2, 3]
    rows = report.medium_growth(runs, 0.5)
    assert [(row["from_sha"][0], row["to_sha"][0]) for row in rows] == [("a", "b"), ("b", "c")]
    assert (rows[0]["added"], rows[0]["removed"], rows[0]["added_seconds"]) == (1, 0, 5.0)
    assert (rows[1]["added"], rows[1]["removed"]) == (1, 1)
    assert rows[1]["added_seconds"] == 0.5
    assert rows[1]["removed_seconds"] == 2.0
    assert rows[1]["net_seconds"] == -1.5
    assert rows[1]["unpriced"] == 1


def test_medium_report_lists_path_median_growth_and_trends(tmp_path: Path) -> None:
    prefix = "tests/test_m.py::"
    write_medium_run(tmp_path, 1, "a" * 40, [prefix + "a"], {"a": 1.0})
    write_medium_run(tmp_path, 2, "b" * 40, [prefix + "a", prefix + "b"], {"a": 1.0, "b": 3.0})
    repo = history_repo(tmp_path / "h", [(1000.0, 200.0)])
    (tmp_path / "ids.txt").write_text("1\n2\n", encoding="utf-8")
    out = tmp_path / "medium.md"
    assert (
        report.main(
            [
                "medium-report",
                "--medium-dir",
                str(tmp_path),
                "--run-ids",
                str(tmp_path / "ids.txt"),
                "--baseline",
                str(repo / FAST_DIR),
                "--medium-durations",
                str(repo / MEDIUM_FILE),
                "--repo",
                str(repo),
                "--out",
                str(out),
            ]
        )
        == 0
    )
    text = out.read_text(encoding="utf-8")
    assert "## Medium path" in text
    assert "over 2 of 2 Trunk runs: 460.0 s" in text
    assert "## Medium growth per merge commit" in text
    assert "| aaaaaaaaaa | bbbbbbbbbb | 1 | 0 | 3.00 | 0.00 | +3.00 | 0 |" in text
    assert "## Normalized tier sum trend" in text


def test_fast_report_command_writes_every_section_and_the_alarm_state(tmp_path: Path, samples: list[Any]) -> None:
    repo = history_repo(tmp_path / "h", [(1000.0, 200.0)] * 4 + [(1400.0, 200.0)])
    out, alarm = tmp_path / "fast.md", tmp_path / "alarm.json"
    argv = [
        "fast-report",
        "--manifest",
        str(tmp_path / "manifest.json"),
        "--jobs-dir",
        str(tmp_path / "jobs"),
        "--trunk-dir",
        str(tmp_path / "trunk"),
        "--baseline",
        str(repo / FAST_DIR),
        "--medium-durations",
        str(repo / MEDIUM_FILE),
        "--repo",
        str(repo),
        "--out",
        str(out),
        "--alarm-out",
        str(alarm),
    ]
    assert report.main(argv) == 0
    text = out.read_text(encoding="utf-8")
    for heading in ("## Fast-step medians by CPU model", "Collection time", "## Normalized tier sum trend"):
        assert heading in text
    assert "| trunk | `Fast CPU` |" in text
    assert json.loads(alarm.read_text(encoding="utf-8"))["alarm"] is True


def test_attribution_covers_added_tests_slowdowns_shared_files_and_unattributed_growth() -> None:
    current = {
        "tests/a.py::t1": 3.0,
        "tests/a.py::t2": 2.0,
        "tests/b.py::t": 5.0,
        "tests/c.py::t": 1.0,
        "tests/d.py::t": 4.0,
    }
    previous = {"tests/a.py::t1": 1.0, "tests/b.py::t": 5.0, "tests/c.py::t": 1.0, "tests/d.py::t": 1.0}
    growth = report.file_growth(current, previous, set(current))
    assert growth == {"tests/a.py": {"added": 2.0, "slowed": 2.0}, "tests/d.py": {"added": 0.0, "slowed": 3.0}}
    pulls = [
        report.MergedPull(11, "1" * 40, frozenset({"tests/a.py"})),
        report.MergedPull(12, "2" * 40, frozenset({"tests/a.py", "README.md"})),
    ]
    result = report.attribute_growth(growth, pulls)
    assert [(row["pr"], row["added"], row["slowed"], row["shared"]) for row in result["pulls"]] == [
        (11, 2.0, 2.0, 1),
        (12, 2.0, 2.0, 1),
    ]
    assert result["unattributed"] == {"files": ["tests/d.py"], "added": 0.0, "slowed": 3.0}


def test_merged_pulls_since_reads_squash_subjects_and_changed_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for index, (subject, name) in enumerate(
        [
            ("old (#1)", "old.py"),
            ("feat: new test (#42)", "tests/a.py"),
            ("no number", "x.py"),
            ("fix (#43)", "tests/b.py"),
        ]
    ):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text("x", encoding="utf-8")
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", subject, date=START + timedelta(days=index))
    pulls = report.merged_pulls_since(repo, stamp(START + timedelta(hours=12)))
    assert [(pull.number, sorted(pull.files)) for pull in pulls] == [(43, ["tests/b.py"]), (42, ["tests/a.py"])]


def test_over_ceiling_issue_lists_slow_tests_and_attributes_growth_to_pull_requests() -> None:
    current_tests = {"tests/a.py::slow": 2.5, "tests/a.py::fast": 0.2, "tests/b.py::t": 1.6, "tests/c.py::t": 0.4}
    previous_tests = {"tests/a.py::slow": 1.0, "tests/a.py::fast": 0.2, "tests/b.py::t": 1.6}
    base = {"reference_calibration_best_seconds": 1.0, "generated_at": GENERATED}
    current = {**base, "tests": [{"id": k, "p50_seconds": v} for k, v in current_tests.items()]}
    previous = {**base, "tests": [{"id": k, "p50_seconds": v} for k, v in previous_tests.items()]}
    summary = {"total": 4.7, "ceiling": 3.0, "over": True, "top_growth_files": []}
    pulls = [report.MergedPull(77, "f" * 40, frozenset({"tests/a.py"}))]
    text = report.over_ceiling_issue_markdown(current, previous, set(current_tests), summary, pulls, "https://run/1")
    assert "over the ceiling of 3.0 s" in text
    assert "## Tests over 1.0 s p50" in text
    assert text.index("tests/a.py::slow") < text.index("tests/b.py::t")
    assert "tests/a.py::fast" not in text
    assert "tests/c.py::t" not in text
    assert "| #77 | 0.0 s | 1.5 s | 1 | 0 |" in text
    assert "0.4 s added, 0.0 s slowdowns across 1 files" in text
    assert text.rstrip().endswith("Workflow run: https://run/1")


GENERATED = "2026-10-01T00:00:00Z"


def test_over_ceiling_issue_command_reads_the_baselines_and_the_merge_history(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "tests").mkdir()
    (repo / "tests" / "a.py").write_text("x", encoding="utf-8")
    git(repo, "add", "tests/a.py")
    git(repo, "commit", "-q", "-m", "feat: slower test (#88)", date=START + timedelta(days=2))
    base = {"schema": 1, "reference_calibration_best_seconds": 1.0, "test_shard_count": baseline.TEST_SHARD_COUNT}
    previous = {**base, "generated_at": stamp(START), "tests": [{"id": "tests/a.py::t", "p50_seconds": 0.5}]}
    current = {
        **base,
        "generated_at": stamp(START + timedelta(days=7)),
        "tests": [{"id": "tests/a.py::t", "p50_seconds": 2.0}],
    }
    baseline.write_sharded_baseline(tmp_path / "previous", previous)
    baseline.write_sharded_baseline(tmp_path / "current", current)
    (tmp_path / "ids.txt").write_text("tests/a.py::t\n", encoding="utf-8")
    (tmp_path / "ceiling.json").write_text(
        json.dumps({"total": 2.0, "ceiling": 1.0, "over": True, "top_growth_files": []}), encoding="utf-8"
    )
    out = tmp_path / "body.md"
    argv = [
        "over-ceiling-issue",
        "--baseline",
        str(tmp_path / "current"),
        "--previous",
        str(tmp_path / "previous"),
        "--collected-ids",
        str(tmp_path / "ids.txt"),
        "--ceiling-report",
        str(tmp_path / "ceiling.json"),
        "--repo",
        str(repo),
        "--run-url",
        "https://run/2",
        "--out",
        str(out),
    ]
    assert report.main(argv) == 0
    text = out.read_text(encoding="utf-8")
    assert "| `tests/a.py::t` | 2.00 s |" in text
    assert "| #88 | 0.0 s | 1.5 s | 1 | 0 |" in text


SHARD_TESTS = 60


def recorded_p95() -> dict[str, float]:
    return {f"tests/test_m.py::s{shard}_{index}": 1.0 for shard in range(4) for index in range(SHARD_TESTS)}


def write_shard_run(
    root: Path, run_id: int, *, speed: float = 1.0, extra_tests: int = 0, comparable: int = SHARD_TESTS
) -> None:
    run_dir = root / f"run-{run_id}"
    (run_dir / "nodeids").mkdir(parents=True)
    (run_dir / "nodeids" / "medium-nodeids.txt").write_text("tests/test_m.py::s0_0\n", encoding="utf-8")
    (run_dir / "sha.txt").write_text(f"{run_id:040x}\n", encoding="utf-8")
    for shard in range(4):
        shard_dir = run_dir / f"shard-{shard}"
        shard_dir.mkdir()
        names = [f"s{shard}_{index}" for index in range(comparable)]
        names += [f"new{shard}_{index}" for index in range(extra_tests)]
        cases = "".join(
            f'<testcase classname="tests.test_m" file="tests/test_m.py" name="{name}" time="{speed}"/>'
            for name in names
        )
        (shard_dir / f"shard-{shard}-junit.xml").write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")


def point_for(tmp_path: Path, **kwargs: Any) -> dict[str, object] | None:
    write_shard_run(tmp_path, 1, **kwargs)
    return report.medium_normalized_trend(
        report.load_medium_runs(tmp_path, [1]), recorded_p95(), "2026-12-01T00:00:00Z"
    )


def test_a_uniformly_slower_shard_normalizes_to_the_same_point(tmp_path: Path) -> None:
    baseline_point = point_for(tmp_path / "a")
    slower_point = point_for(tmp_path / "b", speed=1.3)
    assert baseline_point is not None and slower_point is not None
    assert baseline_point["normalized_sum"] == pytest.approx(4 * SHARD_TESTS)
    assert slower_point["normalized_sum"] == pytest.approx(baseline_point["normalized_sum"])
    assert slower_point["median_raw_seconds"] == pytest.approx(1.3 * baseline_point["median_raw_seconds"])


def test_ten_percent_content_growth_shows_as_about_ten_percent(tmp_path: Path) -> None:
    before = point_for(tmp_path / "a", speed=1.3)
    after = point_for(tmp_path / "b", speed=1.3, extra_tests=SHARD_TESTS // 10)
    assert before is not None and after is not None
    assert after["normalized_sum"] / before["normalized_sum"] == pytest.approx(1.1, rel=0.01)


def test_shards_with_too_few_comparable_tests_skip_their_run_and_are_counted(tmp_path: Path) -> None:
    write_shard_run(tmp_path, 1)
    write_shard_run(tmp_path, 2, comparable=report.MEDIUM_MIN_COMPARABLE_TESTS - 1)
    runs = report.load_medium_runs(tmp_path, [1, 2])
    point = report.medium_normalized_trend(runs, recorded_p95(), "2026-12-01T00:00:00Z")
    assert point is not None
    assert (point["runs"], point["skipped_runs"], point["skipped_shards"]) == (1, 1, 4)
    assert report.medium_normalized_trend(runs[1:], recorded_p95(), "2026-12-01T00:00:00Z") is None


def test_tests_at_or_below_the_p95_floor_do_not_set_the_speed_factor() -> None:
    recorded = {f"t{i}": 0.05 for i in range(60)}
    assert report.shard_speed_factor({f"t{i}": 9.0 for i in range(60)}, recorded) is None


def test_medium_report_records_the_point_in_the_durations_file_and_reports_skips(tmp_path: Path) -> None:
    write_shard_run(tmp_path, 1)
    write_shard_run(tmp_path, 2, comparable=10)
    repo = history_repo(tmp_path / "h", [(1000.0, 200.0)])
    durations = repo / MEDIUM_FILE
    payload = json.loads(durations.read_text(encoding="utf-8"))
    payload["tests"] = {nodeid: {"p95_seconds": value} for nodeid, value in recorded_p95().items()}
    durations.write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "ids.txt").write_text("1\n2\n", encoding="utf-8")
    out = tmp_path / "medium.md"
    argv = [
        "medium-report",
        "--medium-dir",
        str(tmp_path),
        "--run-ids",
        str(tmp_path / "ids.txt"),
        "--baseline",
        str(repo / FAST_DIR),
        "--medium-durations",
        str(durations),
        "--recorded",
        str(durations),
        "--repo",
        str(repo),
        "--out",
        str(out),
        "--generated-at",
        "2026-12-01T00:00:00Z",
    ]
    assert report.main(argv) == 0
    recorded = json.loads(durations.read_text(encoding="utf-8"))["normalized_trend"]
    assert recorded["normalized_sum"] == pytest.approx(4 * SHARD_TESTS)
    assert (recorded["skipped_runs"], recorded["skipped_shards"]) == (1, 4)
    assert "1 skipped, 4 shards with fewer than 50 comparable tests" in out.read_text(encoding="utf-8")


def test_a_medium_file_without_a_recorded_point_yields_no_trend_point() -> None:
    assert report._medium_point({"tests": {"x": {"p95_seconds": 1.0}}}) is None
    assert report._medium_point({"normalized_trend": {"generated_at": "bad", "normalized_sum": 1}}) is None
