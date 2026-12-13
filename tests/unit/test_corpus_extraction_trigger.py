from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import corpus_extraction_trigger as trigger

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TODAY = date(2026, 12, 10)
MONTHS = [date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)]
DATA_FILE = [{"path": "results-data/bundles/duckdb/run.json"}]
CODE_FILE = [{"path": "benchbox/core/x.py"}]
PR = {"number": 7, "headRefOid": "head", "createdAt": "2026-11-02T09:00:00Z"}


def _pr(created: str, *, fork: bool = True, files: list[dict[str, str]] = DATA_FILE) -> dict[str, object]:
    return {"createdAt": f"{created}T10:00:00Z", "isCrossRepository": fork, "files": files}


def _fork_prs(per_month: dict[str, int]) -> list[dict[str, object]]:
    return [_pr(f"{month}-10") for month, count in per_month.items() for _ in range(count)]


def test_last_complete_months_skips_the_running_month() -> None:
    assert trigger.last_complete_months(TODAY, 3) == MONTHS
    assert trigger.last_complete_months(date(2027, 1, 2), 3) == [
        date(2026, 10, 1),
        date(2026, 11, 1),
        date(2026, 12, 1),
    ]


def test_fork_signal_needs_five_in_each_of_three_months() -> None:
    held = trigger.fork_data_signal(_fork_prs({"2026-09": 5, "2026-10": 6, "2026-11": 5}), MONTHS)
    assert held.held
    short = trigger.fork_data_signal(_fork_prs({"2026-09": 5, "2026-10": 4, "2026-11": 5}), MONTHS)
    assert not short.held
    assert short.detail["per_month"] == {"2026-09": 5, "2026-10": 4, "2026-11": 5}


def test_fork_signal_ignores_same_repo_and_non_data_prs() -> None:
    prs = _fork_prs({"2026-09": 5, "2026-10": 5, "2026-11": 4})
    prs.append(_pr("2026-11-12", fork=False))
    prs.append(_pr("2026-11-12", files=CODE_FILE))
    assert not trigger.fork_data_signal(prs, MONTHS).held


def test_results_data_signal_is_strictly_over_250_mb() -> None:
    limit = 250_000_000
    assert not trigger.results_data_signal(limit).held
    assert trigger.results_data_signal(limit + 1).held


def test_tree_size_sums_regular_files(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "one").write_bytes(b"x" * 10)
    (tmp_path / "two").write_bytes(b"y" * 5)
    assert trigger.tree_size_bytes(tmp_path) == 15


@pytest.mark.parametrize(
    "core_result",
    ["success", "failure", "missing", "stale", "after_merge", "at_merge", "retried", "split", "ambiguous"],
)
def test_initial_ci_uses_required_jobs_on_exact_head(core_result: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [
        {"head_sha": "old", "created_at": "2026-11-01T10:00:00Z", "id": 0, "display_title": "CI"},
        {"head_sha": "head", "created_at": "2026-11-02T11:00:00Z", "id": 2, "display_title": "CI", "run_attempt": 1},
        {"head_sha": "head", "created_at": "2026-11-02T10:00:00Z", "id": 1, "display_title": "CI", "run_attempt": 2},
        {"head_sha": "head", "created_at": "2026-11-02T09:00:00Z", "id": 3, "display_title": "CI (text edit)"},
    ]
    for run in runs:
        run["prs"] = [7]
    runs.extend(
        [
            {**runs[2], "id": 4, "created_at": "2026-11-02T09:30:00Z", "prs": [8]},
            {**runs[2], "id": 5, "created_at": "2026-11-02T08:30:00Z"},
        ]
    )
    if core_result == "ambiguous":
        runs.append({**runs[2], "id": 6, "created_at": "2026-11-02T09:05:00Z", "prs": []})
    jobs = [
        {
            "name": name,
            "head_sha": "head",
            "conclusion": "success",
            "completed_at": "2026-11-02T10:02:00Z",
            "run_attempt": 1,
        }
        for name in trigger.UNITS
        if name != "core"
    ]
    if core_result == "split":
        jobs.append({**jobs[0], "name": "core", "conclusion": "failure"})
    if core_result == "retried":
        jobs.extend([{**job, "run_attempt": 2} for job in jobs])
    if core_result != "missing":
        jobs.append(
            {
                "name": "core",
                "head_sha": "old" if core_result == "stale" else "head",
                "conclusion": "failure" if core_result == "failure" else "success",
                "run_attempt": 2 if core_result in {"retried", "split"} else 1,
                "completed_at": "2026-11-04T10:20:00Z" if core_result == "after_merge" else "2026-11-02T10:20:00Z",
            }
        )
    jobs.append(
        {"name": "optional", "head_sha": "head", "conclusion": "failure", "completed_at": "2026-11-03T10:00:00Z"}
    )

    def lines(*args: str) -> list[dict[str, object]]:
        if "head_sha=head" in args[2]:
            return runs
        if "/runs/2/" in args[2]:
            return []
        assert args[2] in {
            "repos/o/r/actions/runs/1/attempts/1/jobs?per_page=100",
            "repos/o/r/actions/runs/1/attempts/2/jobs?per_page=100",
        }
        attempt = int(args[2].split("/")[-2])
        return [job for job in jobs if job.get("run_attempt", attempt) == attempt]

    monkeypatch.setattr(trigger, "gh_lines", lines)
    merged_at = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    if core_result == "at_merge":
        merged_at = datetime(2026, 11, 2, 10, 20, tzinfo=timezone.utc)
    expected = 1200 if core_result in {"success", "retried", "split"} else None
    assert trigger.initial_ci_seconds("o/r", PR.copy(), merged_at) == expected


def test_replacement_run_preserves_initial_start_without_combining_run_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    run = {"head_sha": "head", "run_attempt": 1, "display_title": "CI", "prs": [7]}
    runs = [{**run, "id": i, "created_at": f"2026-11-02T10:0{i}:00Z"} for i in range(3)]

    def jobs(*args: str) -> list[dict[str, str]]:
        run_id = int(args[2].split("/runs/")[1].split("/")[0])
        names = [trigger.UNITS[:1], trigger.UNITS[1:], trigger.UNITS][run_id]
        return [
            {"name": name, "head_sha": "head", "conclusion": "success", "completed_at": f"2026-11-02T10:1{run_id}:00Z"}
            for name in names
        ]

    monkeypatch.setattr(trigger, "gh_lines", jobs)
    assert trigger.initial_ci_seconds("o/r", PR, datetime(2026, 11, 3, tzinfo=timezone.utc), runs) == 720


@pytest.mark.parametrize("new_run", [True, False])
@pytest.mark.parametrize("simultaneous", [True, False])
def test_only_the_final_develop_target_counts(
    new_run: bool, simultaneous: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = {"head_sha": "head", "run_attempt": 1, "display_title": "CI", "prs": [7]}
    runs = [{**run, "id": 1, "created_at": "2026-11-02T09:30:00Z"}]
    if simultaneous:
        runs.append({**run, "id": 3, "created_at": "2026-11-02T10:30:00Z"})
    if new_run:
        runs.append({**run, "id": 2, "created_at": "2026-11-02T11:00:00Z"})

    def lines(*args: str) -> list[dict[str, str]]:
        end = "2026-11-02T09:32:00Z" if "/runs/1/" in args[2] else "2026-11-02T11:30:00Z"
        return [
            {"name": name, "head_sha": "head", "conclusion": "success", "completed_at": end} for name in trigger.UNITS
        ]

    monkeypatch.setattr(trigger, "gh_lines", lines)
    pr = {**PR, "retarget": "2026-11-02T10:30:00Z"}
    actual = trigger.initial_ci_seconds("o/r", pr, datetime(2026, 11, 3, tzinfo=timezone.utc), runs)
    assert actual == (1800 if new_run and not simultaneous else None)


def test_initial_ci_without_matching_run_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        trigger, "gh_lines", lambda *_: [{"head_sha": "old", "created_at": "2026-11-01T10:00:00Z", "id": 0}]
    )
    assert trigger.initial_ci_seconds("o/r", PR, datetime(2026, 11, 3, tzinfo=timezone.utc)) is None


def test_day_slices_cover_the_range_without_overlap() -> None:
    assert trigger.day_slices(date(2026, 11, 1), date(2026, 11, 9), 7) == [
        "2026-11-01..2026-11-07",
        "2026-11-08..2026-11-09",
    ]


def _month_inputs(busy_s: float, quiet_s: float, month: date) -> tuple[list[tuple[date, float]], dict[date, int]]:
    first = month + timedelta(days=(7 - month.weekday()) % 7)
    mondays = [first + timedelta(weeks=offset) for offset in range(4)]
    delays = [(mondays[0], busy_s)] * 3 + [(mondays[1], quiet_s)] * 3
    delays += [(mondays[2], busy_s)] * 3 + [(mondays[3], quiet_s)] * 3
    merges = {mondays[0]: 3, mondays[1]: 0, mondays[2]: 4, mondays[3]: 0}
    return delays, merges


def _combine(
    *parts: tuple[list[tuple[date, float]], dict[date, int]],
) -> tuple[list[tuple[date, float]], dict[date, int]]:
    delays: list[tuple[date, float]] = []
    merges: dict[date, int] = {}
    for part_delays, part_merges in parts:
        delays += part_delays
        merges.update(part_merges)
    return delays, merges


def test_ci_delay_holds_when_two_recent_months_are_25_percent_slower() -> None:
    delays, merges = _combine(
        _month_inputs(1000, 1000, MONTHS[0]),
        _month_inputs(1250, 1000, MONTHS[1]),
        _month_inputs(1300, 1000, MONTHS[2]),
    )
    signal = trigger.ci_delay_signal(delays, merges, MONTHS, TODAY)
    assert signal.held
    assert signal.detail["per_month"]["2026-10"]["ratio"] == 1.25


@pytest.mark.parametrize(("ratio", "elevated"), [(1.2496, False), (1.25, True)])
def test_month_delay_threshold_does_not_round(ratio: float, elevated: bool) -> None:
    delays, merges = _month_inputs(ratio * 5000, 5000, MONTHS[2])
    result = trigger.month_delay_ratio(delays, merges, MONTHS[2], TODAY)
    assert result["ratio"] == ratio
    assert result["elevated"] is elevated


def test_month_delay_counts_only_complete_busy_and_quiet_weeks_by_monday() -> None:
    october = date(2026, 10, 26)
    busy, mixed, quiet, partial = (date(2026, 11, day) for day in (2, 9, 16, 30))
    result = trigger.month_delay_ratio(
        [(october, 500), (busy, 12), (busy, None), (mixed, 500), (quiet, 8), (quiet, None), (partial, 500)],
        {busy: 3, mixed: 2},
        MONTHS[2],
        date(2026, 12, 2),
    )
    assert (result["busy_samples"], result["quiet_samples"]) == (1, 1)
    assert (result["busy_missing"], result["quiet_missing"]) == (1, 1)
    assert (result["busy_median_s"], result["quiet_median_s"]) == (12, 8)
    assert result["ratio"] is None
    assert result["elevated"] is None


def test_insufficient_candidates_leave_timings_uncollected(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*_: object) -> float:
        pytest.fail("no CI query can make this month comparable")

    monkeypatch.setattr(trigger, "initial_ci_seconds", unexpected)
    merged = [
        {"mergedAt": "2026-11-02T12:00:00Z", "files": CODE_FILE, "headRefOid": "a"},
        {"mergedAt": "2026-11-10T12:00:00Z", "files": DATA_FILE, "headRefOid": "b"},
        {"mergedAt": "2026-11-10T12:00:00Z", "files": CODE_FILE, "headRefOid": "c"},
    ]
    delays = trigger.code_pr_delays("o/r", merged, MONTHS, TODAY)
    result = trigger.ci_delay_signal(delays, trigger.weekly_data_merges(merged), MONTHS, TODAY)
    november = result.detail["per_month"]["2026-11"]
    assert november["quiet_not_collected"] == 1
    assert november["quiet_missing"] == 0
    assert november["ratio"] is None


def test_code_pr_opened_before_bulk_window_still_uses_its_first_run(monkeypatch: pytest.MonkeyPatch) -> None:
    head = "head"
    merged_at = datetime(2026, 11, 3, tzinfo=timezone.utc)
    candidate = (merged_at.date(), merged_at, {**PR, "createdAt": "2026-10-01T09:00:00Z"})
    newer_run = {
        "head_sha": head,
        "created_at": "2026-11-02T10:00:00Z",
        "id": 2,
        "display_title": "CI",
        "run_attempt": 1,
        "prs": [7],
    }
    earlier_run = {**newer_run, "created_at": "2026-10-01T12:00:00Z", "id": 1}

    def lines(*args: str) -> list[dict[str, object]]:
        if "head_sha=head" in args[2]:
            return [newer_run, earlier_run]
        assert "/runs/1/" in args[2]
        return [
            {"name": unit, "head_sha": head, "conclusion": "success", "completed_at": "2026-10-01T12:20:00Z"}
            for unit in trigger.UNITS
        ]

    monkeypatch.setattr(trigger, "gh_lines", lines)
    monkeypatch.setattr(trigger, "_batch_evidence", lambda *_: None)
    indexed = trigger._candidate_runs("o/r", [candidate[2]], date(2026, 10, 25), candidate[0])
    assert trigger.time_code_pr("o/r", candidate, indexed) == (candidate[0], 1200)
    assert candidate[2]["timing"]["start_run"] == 1


def test_ci_delay_needs_both_recent_months() -> None:
    delays, merges = _combine(
        _month_inputs(1500, 1000, MONTHS[0]),
        _month_inputs(1249, 1000, MONTHS[1]),
        _month_inputs(1300, 1000, MONTHS[2]),
    )
    assert not trigger.ci_delay_signal(delays, merges, MONTHS, TODAY).held


def test_one_elevated_month_and_one_unmeasured_month_leave_delay_unknown() -> None:
    delays, merges = _month_inputs(1300, 1000, MONTHS[2])
    signal = trigger.ci_delay_signal(delays, merges, MONTHS, TODAY)
    assert signal.held is None
    assert any("2026-09" in note for note in signal.notes)


def test_weekly_data_merges_counts_only_data_prs_by_monday() -> None:
    merged = [
        {"mergedAt": "2026-11-04T08:00:00Z", "files": DATA_FILE},
        {"mergedAt": "2026-11-06T08:00:00Z", "files": DATA_FILE},
        {"mergedAt": "2026-11-06T09:00:00Z", "files": CODE_FILE},
    ]
    assert trigger.weekly_data_merges(merged) == {date(2026, 11, 2): 2}


def test_evaluate_and_render_report_every_verdict() -> None:
    signals = trigger.evaluate(
        today=TODAY,
        all_prs=_fork_prs({"2026-09": 5, "2026-10": 5, "2026-11": 5}),
        merged_prs=[],
        delays=[],
        results_data_bytes=1024,
    )
    assert [s.held for s in signals] == [True, False, None]
    text = trigger.render_markdown(signals, TODAY, "abc")
    assert text.count("| MET |") == 1
    assert text.count("| not met |") == 1
    assert text.count("| unknown |") == 1
    assert "| fork_data_prs |" in text and "| ci_delay |" in text


@pytest.mark.parametrize("failed", [False, True])
def test_batched_cohort_records_reproducible_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    prs = [
        {
            **PR,
            "number": i,
            "files": CODE_FILE,
            "headRefOid": str(i),
            "mergedAt": f"2026-11-{2 if i < 5 else 9:02}T12:00:00Z",
        }
        for i in range(10)
    ]
    prs.extend([{"files": DATA_FILE, "mergedAt": "2026-11-02T11:00:00Z"} for _ in range(3)])

    def search(_repo, qualifier, start, end):
        if qualifier == "merged":
            assert (start, end) == (date(2026, 9, 7), date(2026, 12, 6))
            return prs
        return []

    def runs(_repo, query):
        if not query.startswith("head_sha=") and "2026-11-02" not in query:
            return []
        return [
            {
                "id": 40_071_524_792 + i,
                "node_id": str(i),
                "head_sha": str(i),
                "prs": [i],
                "run_attempt": 1,
                "display_title": "CI",
                "created_at": "2026-11-02T10:00:00Z",
            }
            for i in range(10)
            if not query.startswith("head_sha=") or query == f"head_sha={i}"
        ]

    def graphql(*args):
        if failed:
            raise trigger.CITimingUnavailable("incomplete batch")
        if "timelineItems" in args[3]:
            return {"data": {"repository": {f"p{i}": {"timelineItems": {"nodes": []}} for i in range(10)}}}
        ids = json.loads(args[3].split("ids:")[1].split(")")[0])
        jobs = [
            {"name": name, "id": f"CR_{j}", "conclusion": "SUCCESS", "completedAt": "2026-11-02T10:15:00Z"}
            for j, name in enumerate(trigger.UNITS)
        ]
        return {
            "data": {
                "nodes": [
                    {
                        "id": i,
                        "runAttempt": 1,
                        "checkSuite": {"commit": {"oid": i}, "checkRuns": {"nodes": jobs, "totalCount": len(jobs)}},
                    }
                    for i in ids
                ]
            }
        }

    monkeypatch.setattr(trigger, "list_prs", search)
    monkeypatch.setattr(trigger, "ci_runs", runs)
    monkeypatch.setattr(trigger, "gh_json", graphql)
    monkeypatch.setattr(trigger, "gh_lines", lambda *_: pytest.fail("unexpected per-PR REST request"))
    evidence = tmp_path / "evidence.json"
    signal = trigger.collect("o/r", date(2026, 12, 28), tmp_path, evidence)[-1]
    document = json.loads(evidence.read_text(encoding="utf-8"))
    samples = document["samples"]
    assert {sample["pr"] for sample in samples} == set(range(10))
    if failed:
        assert document["failure"] == {"stage": "CI timing collection", "reason": "incomplete batch"}
        assert all(sample["reason"] == "not collected: CI timing collection failed" for sample in samples)
        assert signal.held is None
        return
    assert signal.detail["per_month"]["2026-11"]["ratio"] == 1
    assert all(sample["start_run"] == 40_071_524_792 + sample["pr"] for sample in samples)
    assert all(sample["jobs"]["core"]["job"].startswith("CR_") for sample in samples)
    assert all(sample["seconds"] == 900 and sample["jobs"]["core"]["attempt"] == 1 for sample in samples)


def test_main_writes_summary_and_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "results-data"
    data.mkdir()
    (data / "f").write_bytes(b"z")
    monkeypatch.setattr(trigger, "list_prs", lambda repo, qualifier, start, end: [])
    out = tmp_path / "out"
    assert (
        trigger.main(["--repo", "o/r", "--results-data", str(data), "--out-dir", str(out), "--today", "2026-12-10"])
        == 0
    )
    payload = json.loads((out / "signals.json").read_text(encoding="utf-8"))
    assert payload["any_held"] is False
    assert (out / "summary.md").read_text(encoding="utf-8").startswith("# Corpus extraction trigger signals")


def test_ci_collection_error_does_not_discard_other_signals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trigger, "list_prs", lambda *_: _fork_prs({"2026-09": 5, "2026-10": 5, "2026-11": 5}))

    def unavailable(*_: object) -> None:
        raise trigger.CITimingUnavailable("incomplete Actions results")

    monkeypatch.setattr(trigger, "code_pr_delays", unavailable)
    signals = trigger.collect("o/r", TODAY, tmp_path)
    assert [signal.held for signal in signals] == [True, False, None]
    assert signals[-1].detail == {}
    assert "did not complete" in signals[-1].notes[0]


@pytest.mark.parametrize("renamed", [True, False])
def test_file_search_counts_data_outside_the_first_projection(renamed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    files = [{"path": "archive/a", "changeType": "RENAMED" if renamed else "ADDED"}]
    pr = {**PR, "files": files, "changedFiles": 1 if renamed else 2}
    paths = [{"path": "archive/a", "previous_filename": "results-data/a"}] if renamed else files + DATA_FILE
    monkeypatch.setattr(trigger, "gh_json", lambda *_: [pr])
    monkeypatch.setattr(trigger, "gh_lines", lambda *_: paths)
    assert trigger.touches_data(trigger.list_prs("o/r", "merged", TODAY, TODAY)[0])


@pytest.mark.parametrize("changed", [True, False])
def test_large_pr_uses_its_own_diff_even_if_squash_dropped_the_data(
    changed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pr = {**PR, "files": CODE_FILE, "changedFiles": 3807, "baseRefOid": "target", "mergeCommit": {"oid": "merged"}}

    def fetch(_command: str, path: str) -> dict[str, object]:
        if path.endswith("/compare/target...head?per_page=1"):
            return {"merge_base_commit": {"sha": "common"}}
        digest = "new" if path.endswith("/trees/target") or (changed and path.endswith("/trees/head")) else "old"
        return {"truncated": False, "tree": [{"path": "results-data", "sha": digest}]}

    monkeypatch.setattr(trigger, "gh_json", fetch)
    trigger._complete_file_evidence("o/r", pr)
    assert trigger.touches_data(pr) is changed


@pytest.mark.parametrize("missing", ["created", "merged"])
def test_incomplete_search_preserves_independent_signals(
    missing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def search(_repo: str, qualifier: str, *_dates: date) -> list[dict[str, object]]:
        if qualifier == missing:
            raise trigger.CITimingUnavailable("truncated search")
        return [] if qualifier == "merged" else _fork_prs({"2026-09": 5, "2026-10": 5, "2026-11": 5})

    monkeypatch.setattr(trigger, "list_prs", search)
    evidence = tmp_path / "evidence.json"
    signals = trigger.collect("o/r", TODAY, tmp_path, evidence)
    if missing == "merged":
        failure = json.loads(evidence.read_text(encoding="utf-8"))["failure"]
        assert failure == {"stage": "merged PR discovery", "reason": "truncated search"}
    assert [s.held for s in signals] == [None if missing == "created" else True, False, None]


def test_ci_delay_needs_five_code_prs_in_each_group() -> None:
    delays, merges = _month_inputs(2000, 1000, MONTHS[2])
    delays = delays[:4] + delays[6:10]
    signal = trigger.ci_delay_signal(delays, merges, MONTHS, TODAY)
    assert signal.detail["per_month"]["2026-11"]["ratio"] is None
    assert not signal.held


def test_tree_size_refuses_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        trigger.tree_size_bytes(tmp_path / "absent")
