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


def _ci_run(sha: str, created: str, updated: str) -> dict[str, str]:
    return {"head_sha": sha, "created_at": f"2026-11-02T{created}:00Z", "updated_at": f"2026-11-02T{updated}:00Z"}


def test_ci_run_seconds_spans_creation_to_completion() -> None:
    assert trigger.ci_run_seconds(_ci_run("a", "10:00", "10:40")) == 40 * 60


def test_first_run_per_head_wins_so_a_later_text_edit_run_cannot_replace_it() -> None:
    runs = [_ci_run("a", "10:00", "10:10"), _ci_run("a", "11:00", "11:30"), _ci_run("b", "09:00", "09:05")]
    first = trigger.first_run_by_sha(runs)
    assert first["a"]["created_at"].endswith("10:00:00Z")
    assert set(first) == {"a", "b"}


def test_code_pr_delays_skip_data_prs_and_prs_without_a_run() -> None:
    merged = [
        {"mergedAt": "2026-11-04T08:00:00Z", "files": CODE_FILE, "headRefOid": "a"},
        {"mergedAt": "2026-11-04T08:00:00Z", "files": DATA_FILE, "headRefOid": "b"},
        {"mergedAt": "2026-11-05T08:00:00Z", "files": CODE_FILE, "headRefOid": "c"},
    ]
    runs = [_ci_run("a", "10:00", "10:20"), _ci_run("b", "10:00", "10:20")]
    assert trigger.code_pr_delays(merged, runs) == [(date(2026, 11, 2), 1200.0)]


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


def test_ci_delay_needs_both_recent_months() -> None:
    delays, merges = _combine(
        _month_inputs(1500, 1000, MONTHS[0]),
        _month_inputs(1249, 1000, MONTHS[1]),
        _month_inputs(1300, 1000, MONTHS[2]),
    )
    assert not trigger.ci_delay_signal(delays, merges, MONTHS, TODAY).held


def test_ci_delay_without_comparable_weeks_is_not_met_and_says_why() -> None:
    delays, merges = _month_inputs(1300, 1000, MONTHS[2])
    signal = trigger.ci_delay_signal(delays, merges, MONTHS, TODAY)
    assert not signal.held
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
    assert [s.held for s in signals] == [True, False, False]
    text = trigger.render_markdown(signals, TODAY, "abc")
    assert text.count("| MET |") == 1
    assert text.count("| not met |") == 2
    assert "| fork_data_prs |" in text and "| ci_delay |" in text


def test_main_writes_summary_and_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "results-data"
    data.mkdir()
    (data / "f").write_bytes(b"z")
    monkeypatch.setattr(trigger, "list_prs", lambda repo, qualifier, start, end: [])
    monkeypatch.setattr(trigger, "list_ci_runs", lambda repo, start, end: [])
    out = tmp_path / "out"
    assert (
        trigger.main(["--repo", "o/r", "--results-data", str(data), "--out-dir", str(out), "--today", "2026-12-10"])
        == 0
    )
    payload = json.loads((out / "signals.json").read_text(encoding="utf-8"))
    assert payload["any_held"] is False
    assert (out / "summary.md").read_text(encoding="utf-8").startswith("# Corpus extraction trigger signals")


def test_ci_delay_needs_five_code_prs_in_each_group() -> None:
    delays, merges = _month_inputs(2000, 1000, MONTHS[2])
    delays = delays[:4] + delays[6:10]
    signal = trigger.ci_delay_signal(delays, merges, MONTHS, TODAY)
    assert signal.detail["per_month"]["2026-11"]["ratio"] is None
    assert not signal.held


def test_tree_size_refuses_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        trigger.tree_size_bytes(tmp_path / "absent")
