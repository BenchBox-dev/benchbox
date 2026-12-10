from __future__ import annotations

import json
from datetime import date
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


def test_results_data_signal_is_strictly_over_250_mib() -> None:
    limit = 250 * 1024 * 1024
    assert not trigger.results_data_signal(limit).held
    assert trigger.results_data_signal(limit + 1).held


def test_tree_size_sums_regular_files(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "one").write_bytes(b"x" * 10)
    (tmp_path / "two").write_bytes(b"y" * 5)
    assert trigger.tree_size_bytes(tmp_path) == 15


def _run(name: str, start: str, end: str, conclusion: str = "success") -> dict[str, str]:
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "started_at": f"2026-11-02T{start}:00Z",
        "completed_at": f"2026-11-02T{end}:00Z",
    }


def test_required_gate_spans_first_start_to_last_required_end() -> None:
    runs = [_run("core", "10:00", "10:20"), _run("tooling", "10:05", "10:30"), _run("unrelated", "09:00", "11:00")]
    assert trigger.required_gate_seconds(runs) == 30 * 60


def test_required_gate_skips_skipped_lanes_and_rejects_failures() -> None:
    assert (
        trigger.required_gate_seconds([_run("core", "10:00", "10:10"), _run("explorer", "10:00", "10:00", "skipped")])
        == 600
    )
    assert trigger.required_gate_seconds([_run("core", "10:00", "10:10", "failure")]) is None
    assert trigger.required_gate_seconds([_run("unrelated", "10:00", "10:10")]) is None


def _month_inputs(busy_s: float, quiet_s: float, month: date) -> tuple[list[tuple[date, float]], dict[date, int]]:
    weeks = [month.replace(day=day) for day in (2, 9, 16, 23)]
    mondays = [trigger.week_start(week) for week in weeks]
    delays = [(mondays[0], busy_s), (mondays[1], quiet_s), (mondays[2], busy_s), (mondays[3], quiet_s)]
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
    monkeypatch.setattr(trigger, "list_prs", lambda repo, search: [])
    out = tmp_path / "out"
    assert (
        trigger.main(["--repo", "o/r", "--results-data", str(data), "--out-dir", str(out), "--today", "2026-12-10"])
        == 0
    )
    payload = json.loads((out / "signals.json").read_text(encoding="utf-8"))
    assert payload["any_held"] is False
    assert (out / "summary.md").read_text(encoding="utf-8").startswith("# Corpus extraction trigger signals")
