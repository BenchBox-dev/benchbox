#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DATA_PATH_PREFIX = "results-data/"
CI_WORKFLOW_FILE = "ci.yml"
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
        threshold=f"results-data/ larger than {RESULTS_DATA_LIMIT_BYTES // 1_000_000} MB (du -sb) on develop",
        held=size_bytes > RESULTS_DATA_LIMIT_BYTES,
        detail={"bytes": size_bytes, "mb": round(size_bytes / 1_000_000, 2)},
    )


def ci_run_seconds(run: dict[str, Any]) -> float:
    return (parse_time(run["updated_at"]) - parse_time(run["created_at"])).total_seconds()


def latest_run_by_sha(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        known = latest.get(run["head_sha"])
        if known is None or parse_time(run["created_at"]) > parse_time(known["created_at"]):
            latest[run["head_sha"]] = run
    return latest


def code_pr_delays(merged_prs: list[dict[str, Any]], runs: list[dict[str, Any]]) -> list[tuple[date, float]]:
    latest = latest_run_by_sha(runs)
    return [
        (week_start(parse_time(pr["mergedAt"]).date()), ci_run_seconds(latest[pr["headRefOid"]]))
        for pr in merged_prs
        if not touches_data(pr) and pr["headRefOid"] in latest
    ]


def weekly_data_merges(merged_prs: list[dict[str, Any]]) -> dict[date, int]:
    counts: dict[date, int] = {}
    for pr in merged_prs:
        if touches_data(pr):
            week = week_start(parse_time(pr["mergedAt"]).date())
            counts[week] = counts.get(week, 0) + 1
    return counts


def month_delay_ratio(
    delays: list[tuple[date, float]],
    data_merges: dict[date, int],
    month: date,
    today: date,
) -> dict[str, Any]:
    end = next_month(month)
    busy: list[float] = []
    quiet: list[float] = []
    for week, seconds in delays:
        if not month <= week < end or week + timedelta(days=7) > today:
            continue
        merges = data_merges.get(week, 0)
        if merges >= BUSY_WEEK_MIN_DATA_MERGES:
            busy.append(seconds)
        elif merges == 0:
            quiet.append(seconds)
    result: dict[str, Any] = {
        "busy_samples": len(busy),
        "quiet_samples": len(quiet),
        "busy_median_s": statistics.median(busy) if busy else None,
        "quiet_median_s": statistics.median(quiet) if quiet else None,
        "ratio": None,
        "elevated": False,
    }
    if len(busy) >= MIN_PRS_PER_GROUP and len(quiet) >= MIN_PRS_PER_GROUP and result["quiet_median_s"] > 0:
        result["ratio"] = round(result["busy_median_s"] / result["quiet_median_s"], 3)
        result["elevated"] = result["ratio"] >= CI_DELAY_MIN_RATIO
    return result


def ci_delay_signal(
    delays: list[tuple[date, float]],
    data_merges: dict[date, int],
    months: list[date],
    today: date,
) -> Signal:
    per_month = {month: month_delay_ratio(delays, data_merges, month, today) for month in months}
    recent = months[-CI_DELAY_CONSECUTIVE_MONTHS:]
    held = len(recent) == CI_DELAY_CONSECUTIVE_MONTHS and all(per_month[month]["elevated"] for month in recent)
    notes = [
        f"{month.strftime('%Y-%m')}: no verdict, needs {MIN_PRS_PER_GROUP} code PRs in weeks with and in weeks without data merges"
        for month in months
        if per_month[month]["ratio"] is None
    ]
    return Signal(
        name="ci_delay",
        threshold=(
            f"median CI workflow creation to completion (required checks) at least {round((CI_DELAY_MIN_RATIO - 1) * 100)}% higher in weeks with "
            f"{BUSY_WEEK_MIN_DATA_MERGES} or more data merges than in weeks with none, "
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
    delays: list[tuple[date, float]],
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


def list_ci_runs(repo: str, start: date, end: date) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for window in day_slices(start, end, 1):
        endpoint = (
            f"repos/{repo}/actions/workflows/{CI_WORKFLOW_FILE}/runs"
            f"?event=pull_request&status=success&created={window}&per_page=100"
        )
        runs += gh_lines("api", "--paginate", endpoint, "--jq", ".workflow_runs[] | {head_sha, created_at, updated_at}")
    return runs


def collect(repo: str, today: date, results_data: Path) -> list[Signal]:
    start = last_complete_months(today, CI_WINDOW_MONTHS)[0] - timedelta(days=7)
    all_prs = list_prs(repo, "created", start, today)
    merged_prs = [pr for pr in list_prs(repo, "merged", start, today) if pr.get("mergedAt")]
    return evaluate(
        today=today,
        all_prs=all_prs,
        merged_prs=merged_prs,
        delays=code_pr_delays(merged_prs, list_ci_runs(repo, start, today)),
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
