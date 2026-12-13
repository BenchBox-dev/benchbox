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
from concurrent.futures import ThreadPoolExecutor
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
PR_FILES_LIMIT = 3000
GH_ATTEMPTS = 3
GH_RETRY_SECONDS = 20
CI_READ_WORKERS = 4
RUN_FIELDS = (
    ".workflow_runs[] | {id, node_id, head_sha, created_at, display_title, run_attempt, "
    'prs: [.pull_requests[] | if .base.ref == "develop" then .number else null end]}'
)

Delay = tuple[date, float | None | Literal["not_collected"]]


class CITimingUnavailable(RuntimeError):
    pass


@dataclass
class Signal:
    name: str
    threshold: str
    held: bool | None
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
    if "data_tree_changed" in pr:
        return pr["data_tree_changed"]
    return any(
        path.startswith(DATA_PATH_PREFIX)
        for item in pr["files"]
        for path in (item["path"], item.get("previous_filename") or "")
    )


def fork_data_signal(prs: list[dict[str, Any]] | None, months: list[date]) -> Signal:
    signal = Signal(
        name="fork_data_prs",
        threshold=f"{FORK_PRS_PER_MONTH} or more fork data PRs in each of {FORK_CONSECUTIVE_MONTHS} consecutive months",
        held=None,
    )
    if prs is None:
        signal.notes.append("Fork PR collection did not complete; no threshold verdict.")
        return signal
    counts = dict.fromkeys(months, 0)
    for pr in prs:
        if not pr.get("isCrossRepository") or not touches_data(pr):
            continue
        opened = month_start(parse_time(pr["createdAt"]).date())
        if opened in counts:
            counts[opened] += 1
    signal.held = len(months) >= FORK_CONSECUTIVE_MONTHS and all(
        counts[month] >= FORK_PRS_PER_MONTH for month in months[-FORK_CONSECUTIVE_MONTHS:]
    )
    signal.detail = {"per_month": {month.strftime("%Y-%m"): counts[month] for month in months}}
    return signal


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


def _batch_evidence(repo: str, prs: list[dict[str, Any]], runs: list[dict[str, Any]]) -> None:
    owner, name = repo.split("/")
    for offset in range(0, len(prs), 40):
        batch = prs[offset : offset + 40]
        fields = " ".join(
            f"p{pr['number']}:pullRequest(number:{pr['number']})"
            "{timelineItems(last:1,itemTypes:[BASE_REF_CHANGED_EVENT]){nodes{...on BaseRefChangedEvent{createdAt}}}}"
            for pr in batch
        )
        query = "query($o:String!,$n:String!){repository(owner:$o,name:$n){" + fields + "}}"
        result = gh_json("api", "graphql", "-f", f"query={query}", "-f", f"o={owner}", "-f", f"n={name}")
        for pr in batch:
            events = result["data"]["repository"][f"p{pr['number']}"]["timelineItems"]["nodes"]
            pr["retarget"] = events[0]["createdAt"] if events else None
    for offset in range(0, len(runs), 20):
        group = runs[offset : offset + 20]
        ids = json.dumps([run["node_id"] for run in group])
        query = (
            "{nodes(ids:" + ids + "){...on WorkflowRun{id runAttempt checkSuite{commit{oid}"
            "checkRuns(first:100){totalCount nodes{id name conclusion completedAt}}}}}}"
        )
        nodes = gh_json("api", "graphql", "-f", f"query={query}")["data"]["nodes"]
        for run, node in zip(group, nodes, strict=True):
            if not node or node["id"] != run["node_id"] or node["runAttempt"] != 1 or not node["checkSuite"]:
                continue
            suite = node["checkSuite"]
            checks = suite["checkRuns"]
            if len(checks["nodes"]) == checks["totalCount"]:
                run["jobs"] = [
                    {
                        "id": job["id"],
                        "name": job["name"],
                        "head_sha": suite["commit"]["oid"],
                        "conclusion": (job["conclusion"] or "").lower(),
                        "completed_at": job["completedAt"],
                    }
                    for job in checks["nodes"]
                    if job["name"] in UNITS
                ]


def _required_completion(repo: str, run: dict[str, Any], merged_at: datetime) -> datetime | None:
    completed: dict[str, datetime] = {}
    evidence: dict[str, Any] = {}
    created_at = parse_time(run["created_at"])
    for attempt in range(1, run["run_attempt"] + 1):
        jobs = run.get("jobs")
        if jobs is None:
            jobs = gh_lines(
                "api",
                "--paginate",
                f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100",
                "--jq",
                ".jobs[] | {id, name, head_sha, conclusion, completed_at}",
            )
        for job in jobs:
            name = job["name"]
            if name not in UNITS:
                continue
            completed.pop(name, None)
            if job["head_sha"] != run["head_sha"] or job["conclusion"] != "success" or not job["completed_at"]:
                continue
            end = parse_time(job["completed_at"])
            if created_at <= end < merged_at:
                completed[name] = end
                evidence[name] = {"job": job.get("id"), "attempt": attempt, "completed_at": job["completed_at"]}
        if len(completed) == len(UNITS):
            run["completion"] = evidence
            return max(completed.values())
    return None


def ci_runs(repo: str, query: str) -> list[dict[str, Any]]:
    endpoint = f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?event=pull_request&{query}&per_page=100"
    runs = gh_lines("api", "--paginate", endpoint, "--jq", RUN_FIELDS)
    if len(runs) >= PR_LIMIT:
        raise CITimingUnavailable(f"CI run search {query} reached the {PR_LIMIT} result limit")
    return runs


def initial_ci_seconds(
    repo: str, pr: dict[str, Any], merged_at: datetime, runs: list[dict[str, Any]] | None = None
) -> float | None:
    head = pr["headRefOid"]
    opened = parse_time(pr["createdAt"])
    if runs is None:
        runs = ci_runs(repo, f"head_sha={head}")
    matching = (
        run
        for run in runs
        if run["head_sha"] == head
        and run["display_title"] != TEXT_EDIT_RUN_NAME
        and opened <= parse_time(run["created_at"]) < merged_at
        and (not run["prs"] or pr["number"] in run["prs"])
    )
    ordered = sorted(matching, key=lambda run: (run["created_at"], run["id"]))
    proof = pr.setdefault("timing", {})
    if pr.get("retarget"):
        retarget = parse_time(pr["retarget"])
        ordered = [run for run in ordered if parse_time(run["created_at"]) >= retarget]
        if ordered and parse_time(ordered[0]["created_at"]) == retarget:
            proof["reason"] = "run coincides with retarget"
            return None
    if not ordered:
        proof["reason"] = "no matching full run"
        return None
    earliest = None
    for run in ordered:
        if earliest is not None and parse_time(run["created_at"]) >= earliest:
            break
        if run["prs"] != [pr["number"]]:
            proof.update(reason="ambiguous PR association", run=run["id"])
            return None
        completion = _required_completion(repo, run, merged_at)
        if completion is not None and (earliest is None or completion < earliest):
            earliest = completion
            proof.update(completion_run=run["id"], jobs=run["completion"])
    proof.update(start_run=ordered[0]["id"], started_at=ordered[0]["created_at"])
    if earliest is None:
        proof["reason"] = "no complete required success before merge"
    return (earliest - parse_time(ordered[0]["created_at"])).total_seconds() if earliest is not None else None


def delay_group(data_merges: dict[date, int], week: date) -> str | None:
    merges = data_merges.get(week, 0)
    if merges >= BUSY_WEEK_MIN_DATA_MERGES:
        return "busy"
    return "quiet" if merges == 0 else None


def code_pr_delays(repo: str, merged_prs: list[dict[str, Any]], months: list[date], today: date) -> list[Delay]:
    data_merges = weekly_data_merges(merged_prs)
    candidates: list[tuple[date, datetime, dict[str, Any]]] = []
    counts: Counter[tuple[date, str]] = Counter()
    for pr in merged_prs:
        merged_at = parse_time(pr["mergedAt"])
        week = week_start(merged_at.date())
        if month_start(week) not in months or week + timedelta(days=7) > today:
            continue
        group = delay_group(data_merges, week)
        if not touches_data(pr) and group is not None:
            pr["timing"] = {
                "pr": pr.get("number"),
                "head": pr["headRefOid"],
                "merged_at": pr["mergedAt"],
                "week": week.isoformat(),
                "group": group,
                "data_merges": data_merges.get(week, 0),
            }
            candidates.append((week, merged_at, pr))
            counts[month_start(week), group] += 1
    comparable = {month for month in months if min(counts[month, "busy"], counts[month, "quiet"]) >= MIN_PRS_PER_GROUP}
    timed = [(week, merged_at, pr) for week, merged_at, pr in candidates if month_start(week) in comparable]
    untimed: list[Delay] = [(week, "not_collected") for week, _, _ in candidates if month_start(week) not in comparable]
    for week, _, pr in candidates:
        if month_start(week) not in comparable:
            pr["timing"]["reason"] = "insufficient candidates for comparison"
    if not timed:
        return untimed

    start, end = min(comparable) - timedelta(days=7), max(merged_at.date() for _, merged_at, _ in timed)
    by_head = _candidate_runs(repo, [pr for _, _, pr in timed], start, end)
    with ThreadPoolExecutor(max_workers=CI_READ_WORKERS) as pool:
        timings = pool.map(lambda candidate: time_code_pr(repo, candidate, by_head), timed)
        try:
            return untimed + list(timings)
        except subprocess.CalledProcessError:
            pool.shutdown(wait=False, cancel_futures=True)
            raise


def _candidate_runs(repo: str, prs: list[dict[str, Any]], start: date, end: date) -> dict[str, list[dict[str, Any]]]:
    windows = day_slices(start, end, 1)
    by_head: dict[str, list[dict[str, Any]]] = defaultdict(list)
    heads = {pr["headRefOid"] for pr in prs}
    older = {pr["headRefOid"] for pr in prs if parse_time(pr["createdAt"]).date() < start}
    queries = []
    if len(heads - older) > len(windows):
        queries = [f"created={window}" for window in windows]
    else:
        older = heads
    queries.extend(f"head_sha={head}" for head in sorted(older))
    with ThreadPoolExecutor(max_workers=CI_READ_WORKERS) as pool:
        for query, runs in zip(queries, pool.map(lambda q: ci_runs(repo, q), queries), strict=True):
            for run in runs:
                if run["head_sha"] in heads and (query.startswith("head_sha=") or run["head_sha"] not in older):
                    by_head[run["head_sha"]].append(run)
    numbers = {pr["number"] for pr in prs}
    linked = [
        run
        for runs in by_head.values()
        for run in runs
        if len(run["prs"]) == 1
        and run["prs"][0] in numbers
        and run["run_attempt"] == 1
        and run["display_title"] != TEXT_EDIT_RUN_NAME
    ]
    _batch_evidence(repo, prs, linked)
    return by_head


def time_code_pr(
    repo: str,
    candidate: tuple[date, datetime, dict[str, Any]],
    by_head: dict[str, list[dict[str, Any]]],
) -> Delay:
    week, merged_at, pr = candidate
    seconds = initial_ci_seconds(repo, pr, merged_at, by_head.get(pr["headRefOid"], []))
    pr["timing"]["seconds"] = seconds
    return week, seconds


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
        "elevated": None,
    }
    if len(busy) >= MIN_PRS_PER_GROUP and len(quiet) >= MIN_PRS_PER_GROUP and result["quiet_median_s"] > 0:
        result["ratio"] = result["busy_median_s"] / result["quiet_median_s"]
        result["elevated"] = result["ratio"] >= CI_DELAY_MIN_RATIO
    return result


def ci_delay_signal(
    delays: list[Delay] | None,
    data_merges: dict[date, int],
    months: list[date],
    today: date,
) -> Signal:
    signal = Signal(
        name="ci_delay",
        threshold=(
            f"median creation to required CI completion at least {round((CI_DELAY_MIN_RATIO - 1) * 100)}% higher "
            f"in weeks with {BUSY_WEEK_MIN_DATA_MERGES} or more data merges than in weeks with none, "
            f"{CI_DELAY_CONSECUTIVE_MONTHS} consecutive months"
        ),
        held=None,
    )
    if delays is None:
        signal.notes.append("CI timing collection did not complete; no threshold verdict.")
        return signal
    per_month = {month.strftime("%Y-%m"): month_delay_ratio(delays, data_merges, month, today) for month in months}
    recent = list(per_month.values())[-CI_DELAY_CONSECUTIVE_MONTHS:]
    if any(month["ratio"] is not None and not month["elevated"] for month in recent):
        signal.held = False
    elif len(recent) == CI_DELAY_CONSECUTIVE_MONTHS and all(month["elevated"] for month in recent):
        signal.held = True
    signal.detail = {"per_month": per_month}
    signal.notes = [
        f"{month}: no verdict, needs at least {MIN_PRS_PER_GROUP} usable code PR timings per group "
        "and a positive quiet median"
        for month, result in per_month.items()
        if result["ratio"] is None
    ]
    return signal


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
        verdict = {None: "unknown", True: "MET", False: "not met"}[signal.held]
        lines.append(f"| {signal.name} | {signal.threshold} | {verdict} |")
    for signal in signals:
        lines += ["", f"## {signal.name}", "", "```json", json.dumps(signal.detail, indent=2, sort_keys=True), "```"]
        lines += [f"- {note}" for note in signal.notes]
    return "\n".join(lines) + "\n"


def evaluate(
    *,
    today: date,
    all_prs: list[dict[str, Any]] | None,
    merged_prs: list[dict[str, Any]],
    delays: list[Delay] | None,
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


def _data_tree(repo: str, sha: str) -> str | None:
    tree = gh_json("api", f"repos/{repo}/git/trees/{sha}")
    if tree["truncated"]:
        raise CITimingUnavailable(f"Incomplete root tree for {sha}")
    return next((entry["sha"] for entry in tree["tree"] if entry["path"] == DATA_PATH_PREFIX.rstrip("/")), None)


def _complete_file_evidence(repo: str, pr: dict[str, Any]) -> None:
    if touches_data(pr):
        return
    count = pr["changedFiles"]
    if len(pr["files"]) == count and not any(f["changeType"] == "RENAMED" for f in pr["files"]):
        return
    if count > PR_FILES_LIMIT:
        head = pr["headRefOid"]
        comparison = gh_json("api", f"repos/{repo}/compare/{pr['baseRefOid']}...{head}?per_page=1")
        base = comparison["merge_base_commit"]["sha"]
        pr["data_tree_changed"] = _data_tree(repo, base) != _data_tree(repo, head)
        return
    pr["files"] = gh_lines(
        "api",
        "--paginate",
        f"repos/{repo}/pulls/{pr['number']}/files?per_page=100",
        "--jq",
        ".[] | {path: .filename, previous_filename}",
    )
    if len(pr["files"]) != count and not touches_data(pr):
        raise CITimingUnavailable(f"Incomplete changed files for PR #{pr['number']}")


def list_prs(repo: str, qualifier: str, start: date, end: date) -> list[dict[str, Any]]:
    fields = "number,createdAt,mergedAt,isCrossRepository,files,changedFiles,headRefOid,baseRefOid"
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
            raise CITimingUnavailable(
                f"{qualifier} {window} reached the {PR_LIMIT} pull request limit; results would be truncated"
            )
        for pr in found:
            if qualifier == "created" and not pr["isCrossRepository"]:
                continue
            _complete_file_evidence(repo, pr)
            prs.append(pr)
    return prs


def collect(repo: str, today: date, results_data: Path, evidence: Path | None = None) -> list[Signal]:
    months = last_complete_months(today, CI_WINDOW_MONTHS)
    start = months[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        created = pool.submit(list_prs, repo, "created", start, month_start(today) - timedelta(days=1))
        last_week = week_start(month_start(today) - timedelta(days=1))
        end = min(week_start(today), last_week + timedelta(days=7)) - timedelta(days=1)
        merged = pool.submit(list_prs, repo, "merged", start + timedelta(days=(-start.weekday()) % 7), end)
    try:
        all_prs = created.result()
    except (CITimingUnavailable, subprocess.CalledProcessError) as exc:
        print(f"Fork evidence unavailable: {exc}", file=sys.stderr)
        all_prs = None
    merged_prs = []
    failure = None
    stage = "merged PR discovery"
    try:
        merged_prs = [pr for pr in merged.result() if pr.get("mergedAt")]
        stage = "CI timing collection"
        delays = code_pr_delays(repo, merged_prs, months, today)
    except (CITimingUnavailable, subprocess.CalledProcessError) as exc:
        reason = (
            f"GitHub CLI exited with status {exc.returncode}"
            if isinstance(exc, subprocess.CalledProcessError)
            else str(exc)
        )
        failure = {"stage": stage, "reason": reason}
        print(f"{stage} failed: {reason}", file=sys.stderr)
        delays = None
    if evidence is not None:
        rows = [pr["timing"] for pr in merged_prs if "timing" in pr]
        if failure:
            for row in rows:
                if "seconds" not in row:
                    row.setdefault("reason", f"not collected: {stage} failed")
        evidence.write_text(
            json.dumps({"complete": delays is not None, "failure": failure, "samples": rows}, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return evaluate(
        today=today,
        all_prs=all_prs,
        merged_prs=merged_prs,
        delays=delays,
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
    args.out_dir.mkdir(parents=True, exist_ok=True)
    signals = collect(args.repo, args.today, args.results_data, args.out_dir / "ci-evidence.json")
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
