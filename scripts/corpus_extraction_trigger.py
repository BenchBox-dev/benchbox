#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_text_edit_verdict import TEXT_EDIT_RUN_NAME, WORKFLOW_FILE
from ci_units import UNITS

DATA_PATH_PREFIX = "results-data/"
FORK_PRS_PER_MONTH = 5
FORK_CONSECUTIVE_MONTHS = 3
RESULTS_DATA_LIMIT_BYTES = 250_000_000
BUSY_WEEK_MIN_DATA_MERGES = 3
MIN_PRS_PER_GROUP = 5
CI_DELAY_MIN_RATIO = 1.25
CI_DELAY_CONSECUTIVE_MONTHS = 2
CI_WINDOW_MONTHS = 3
PR_LIMIT = 1000
GH_ATTEMPTS = 3
GH_RETRY_SECONDS = 20

Delay = tuple[date, float | None | Literal["not_collected"]]


@dataclass
class Signal:
    name: str
    threshold: str
    held: bool
    detail: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def month_start(day: date) -> date:
    return day.replace(day=1)


def previous_month(first: date) -> date:
    return month_start(first - timedelta(days=1))


def next_month(first: date) -> date:
    return month_start(first + timedelta(days=32))


def last_complete_months(today: date, count: int) -> list[date]:
    months: list[date] = []
    cursor = month_start(today)
    for _ in range(count):
        cursor = previous_month(cursor)
        months.append(cursor)
    return sorted(months)


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def touches_data(pr: dict[str, Any]) -> bool:
    return any(str(item.get("path", "")).startswith(DATA_PATH_PREFIX) for item in pr.get("files") or [])


def fork_data_signal(prs: list[dict[str, Any]], months: list[date]) -> Signal:
    counts = dict.fromkeys(months, 0)
    for pr in prs:
        if not pr.get("isCrossRepository") or not touches_data(pr):
            continue
        opened = month_start(parse_time(pr["createdAt"]).date())
        if opened in counts:
            counts[opened] += 1
    held = len(months) >= FORK_CONSECUTIVE_MONTHS and all(
        counts[month] >= FORK_PRS_PER_MONTH for month in months[-FORK_CONSECUTIVE_MONTHS:]
    )
    return Signal(
        name="fork_data_prs",
        threshold=f"{FORK_PRS_PER_MONTH} or more fork data PRs in each of {FORK_CONSECUTIVE_MONTHS} consecutive months",
        held=held,
        detail={"per_month": {month.strftime("%Y-%m"): counts[month] for month in months}},
    )


def tree_size_bytes(root: Path) -> int:
    if not root.is_dir():
        raise FileNotFoundError(f"{root} is not a directory")
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file() and not path.is_symlink())


def results_data_signal(size_bytes: int) -> Signal:
    return Signal(
        name="results_data_size",
        threshold=f"results-data/ larger than {RESULTS_DATA_LIMIT_BYTES // 1_000_000} MB on develop",
        held=size_bytes > RESULTS_DATA_LIMIT_BYTES,
        detail={"bytes": size_bytes, "mb": round(size_bytes / 1_000_000, 2)},
    )


def required_ci_seconds(run: dict[str, Any], jobs: list[dict[str, Any]], merged_at: datetime) -> float | None:
    completed = {
        job["name"]: parse_time(job["completed_at"])
        for job in jobs
        if job["name"] in UNITS
        and job["head_sha"] == run["head_sha"]
        and job["conclusion"] == "success"
        and job["completed_at"]
    }
    if len(completed) != len(UNITS):
        return None
    created_at = parse_time(run["created_at"])
    if min(completed.values()) < created_at or max(completed.values()) > merged_at:
        return None
    return (max(completed.values()) - created_at).total_seconds()


def initial_ci_seconds(repo: str, head: str, merged_at: datetime) -> float | None:
    endpoint = f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?event=pull_request&head_sha={head}&per_page=100"
    runs = gh_lines(
        "api", "--paginate", endpoint, "--jq", ".workflow_runs[] | {id, head_sha, created_at, display_title}"
    )
    matching = (
        run
        for run in runs
        if run["head_sha"] == head
        and run["display_title"] != TEXT_EDIT_RUN_NAME
        and parse_time(run["created_at"]) <= merged_at
    )
    initial = min(matching, key=lambda run: (parse_time(run["created_at"]), run["id"]), default=None)
    if initial is None:
        return None
    jobs = gh_lines(
        "api",
        "--paginate",
        f"repos/{repo}/actions/runs/{initial['id']}/jobs?filter=all&per_page=100",
        "--jq",
        ".jobs[] | {name, head_sha, conclusion, completed_at, run_attempt}",
    )
    attempts: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for job in jobs:
        if job["name"] in UNITS:
            attempts[job["run_attempt"]].append(job)
    elapsed = (required_ci_seconds(initial, jobs, merged_at) for jobs in attempts.values())
    return min((seconds for seconds in elapsed if seconds is not None), default=None)


def delay_group(data_merges: dict[date, int], week: date) -> str | None:
    merges = data_merges.get(week, 0)
    if merges >= BUSY_WEEK_MIN_DATA_MERGES:
        return "busy"
    return "quiet" if merges == 0 else None


def code_pr_delays(repo: str, merged_prs: list[dict[str, Any]], months: list[date], today: date) -> list[Delay]:
    data_merges = weekly_data_merges(merged_prs)
    candidates: list[tuple[date, datetime, str]] = []
    counts: Counter[tuple[date, str]] = Counter()
    for pr in merged_prs:
        merged_at = parse_time(pr["mergedAt"])
        week = week_start(merged_at.date())
        if month_start(week) not in months or week + timedelta(days=7) > today:
            continue
        group = delay_group(data_merges, week)
        if not touches_data(pr) and group is not None:
            candidates.append((week, merged_at, pr["headRefOid"]))
            counts[month_start(week), group] += 1
    comparable = {month for month in months if min(counts[month, "busy"], counts[month, "quiet"]) >= MIN_PRS_PER_GROUP}
    return [
        (week, initial_ci_seconds(repo, head, merged_at) if month_start(week) in comparable else "not_collected")
        for week, merged_at, head in candidates
    ]


def weekly_data_merges(merged_prs: list[dict[str, Any]]) -> dict[date, int]:
    counts: dict[date, int] = {}
    for pr in merged_prs:
        if touches_data(pr):
            week = week_start(parse_time(pr["mergedAt"]).date())
            counts[week] = counts.get(week, 0) + 1
    return counts


def month_delay_ratio(
    delays: list[Delay],
    data_merges: dict[date, int],
    month: date,
    today: date,
) -> dict[str, Any]:
    end = next_month(month)
    samples: dict[str, list[float]] = {"busy": [], "quiet": []}
    missing = dict.fromkeys(samples, 0)
    not_collected = dict.fromkeys(samples, 0)
    for week, seconds in delays:
        if not month <= week < end or week + timedelta(days=7) > today:
            continue
        group = delay_group(data_merges, week)
        if group is None:
            continue
        if seconds is None:
            missing[group] += 1
        elif seconds == "not_collected":
            not_collected[group] += 1
        else:
            samples[group].append(seconds)
    busy, quiet = samples["busy"], samples["quiet"]
    result: dict[str, Any] = {
        "busy_samples": len(busy),
        "quiet_samples": len(quiet),
        "busy_missing": missing["busy"],
        "quiet_missing": missing["quiet"],
        "busy_not_collected": not_collected["busy"],
        "quiet_not_collected": not_collected["quiet"],
        "busy_median_s": statistics.median(busy) if busy else None,
        "quiet_median_s": statistics.median(quiet) if quiet else None,
        "ratio": None,
        "elevated": False,
    }
    if len(busy) >= MIN_PRS_PER_GROUP and len(quiet) >= MIN_PRS_PER_GROUP and result["quiet_median_s"] > 0:
        result["ratio"] = result["busy_median_s"] / result["quiet_median_s"]
        result["elevated"] = result["ratio"] >= CI_DELAY_MIN_RATIO
    return result


def ci_delay_signal(
    delays: list[Delay],
    data_merges: dict[date, int],
    months: list[date],
    today: date,
) -> Signal:
    per_month = {month: month_delay_ratio(delays, data_merges, month, today) for month in months}
    recent = months[-CI_DELAY_CONSECUTIVE_MONTHS:]
    held = len(recent) == CI_DELAY_CONSECUTIVE_MONTHS and all(per_month[month]["elevated"] for month in recent)
    notes = [
        f"{month:%Y-%m}: no verdict, needs at least {MIN_PRS_PER_GROUP} usable code PR timings per group "
        "and a positive quiet median"
        for month in months
        if per_month[month]["ratio"] is None
    ]
    return Signal(
        name="ci_delay",
        threshold=(
            f"median creation to required CI completion at least {round((CI_DELAY_MIN_RATIO - 1) * 100)}% higher "
            f"in weeks with {BUSY_WEEK_MIN_DATA_MERGES} or more data merges than in weeks with none, "
            f"{CI_DELAY_CONSECUTIVE_MONTHS} consecutive months"
        ),
        held=held,
        detail={"per_month": {month.strftime("%Y-%m"): per_month[month] for month in months}},
        notes=notes,
    )


def render_markdown(signals: list[Signal], today: date, develop_sha: str) -> str:
    lines = [
        "# Corpus extraction trigger signals",
        "",
        f"Computed {today.isoformat()} against develop {develop_sha or 'unknown'}. Months are complete calendar months.",
        "",
        "| Signal | Threshold | Verdict |",
        "|---|---|---|",
    ]
    for signal in signals:
        lines.append(f"| {signal.name} | {signal.threshold} | {'MET' if signal.held else 'not met'} |")
    for signal in signals:
        lines += ["", f"## {signal.name}", "", "```json", json.dumps(signal.detail, indent=2, sort_keys=True), "```"]
        lines += [f"- {note}" for note in signal.notes]
    return "\n".join(lines) + "\n"


def evaluate(
    *,
    today: date,
    all_prs: list[dict[str, Any]],
    merged_prs: list[dict[str, Any]],
    delays: list[Delay],
    results_data_bytes: int,
) -> list[Signal]:
    months = last_complete_months(today, CI_WINDOW_MONTHS)
    return [
        fork_data_signal(all_prs, months),
        results_data_signal(results_data_bytes),
        ci_delay_signal(delays, weekly_data_merges(merged_prs), months, today),
    ]


def gh_output(*args: str) -> str:
    for attempt in range(GH_ATTEMPTS):
        try:
            return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
        except subprocess.CalledProcessError:
            if attempt == GH_ATTEMPTS - 1:
                raise
            time.sleep(GH_RETRY_SECONDS * (attempt + 1))
    raise AssertionError("unreachable")


def gh_json(*args: str) -> Any:
    output = gh_output(*args)
    return json.loads(output) if output.strip() else None


def gh_lines(*args: str) -> list[dict[str, Any]]:
    output = gh_output(*args)
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def day_slices(start: date, end: date, step_days: int) -> list[str]:
    slices: list[str] = []
    cursor = start
    while cursor <= end:
        last = min(cursor + timedelta(days=step_days - 1), end)
        slices.append(f"{cursor.isoformat()}..{last.isoformat()}")
        cursor = last + timedelta(days=1)
    return slices


def list_prs(repo: str, qualifier: str, start: date, end: date) -> list[dict[str, Any]]:
    fields = "number,createdAt,mergedAt,isCrossRepository,files,headRefOid"
    prs: list[dict[str, Any]] = []
    for window in day_slices(start, end, 1):
        found = gh_json(
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "all",
            "--search",
            f"base:develop {qualifier}:{window}",
            "--limit",
            str(PR_LIMIT),
            "--json",
            fields,
        )
        if len(found) >= PR_LIMIT:
            raise RuntimeError(
                f"{qualifier} {window} reached the {PR_LIMIT} pull request limit; results would be truncated"
            )
        prs += found
    return prs


def collect(repo: str, today: date, results_data: Path) -> list[Signal]:
    months = last_complete_months(today, CI_WINDOW_MONTHS)
    start = months[0]
    all_prs = list_prs(repo, "created", start, month_start(today) - timedelta(days=1))
    merged_prs = [
        pr for pr in list_prs(repo, "merged", start, week_start(today) - timedelta(days=1)) if pr.get("mergedAt")
    ]
    return evaluate(
        today=today,
        all_prs=all_prs,
        merged_prs=merged_prs,
        delays=code_pr_delays(repo, merged_prs, months, today),
        results_data_bytes=tree_size_bytes(results_data),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute the corpus extraction trigger signals.")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "BenchBox-dev/BenchBox"))
    parser.add_argument("--results-data", type=Path, default=Path("results-data"))
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--develop-sha", default="")
    parser.add_argument("--today", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    args = parser.parse_args(argv)
    signals = collect(args.repo, args.today, args.results_data)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    markdown = render_markdown(signals, args.today, args.develop_sha)
    (args.out_dir / "summary.md").write_text(markdown, encoding="utf-8")
    payload = {
        "computed": args.today.isoformat(),
        "any_held": any(s.held for s in signals),
        "signals": [asdict(s) for s in signals],
    }
    (args.out_dir / "signals.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
