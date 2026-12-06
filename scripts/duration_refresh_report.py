from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.build_fast_duration_baseline import (
    VERIFY_TEST_WARN_SECONDS,
    BaselineError,
    _cell,
    _utc,
    anchor_calibration_seconds,
    baseline_exponent,
    baseline_speed_model,
    baseline_tests_map,
    calibration_factor,
    ceiling_markdown,
    previous_units_scale,
    read_collected_ids,
    read_medium_recorded,
    read_shard_measured,
    read_sharded_baseline,
)
from tests.duration_policy import _percentile

FAST_BASELINE_PATH = "tests/fixtures/fast_tier_baseline"
MEDIUM_DURATIONS_PATH = "tests/fixtures/medium_shard_durations.json"
FAST_STEP_NAME = "Run fast tests"
MEDIUM_COLLECT_JOB = "medium-collect"
MEDIUM_SHARD_JOB = re.compile(r"^medium-test \(shard \d+\)$")
MEDIUM_SHARD_COUNT = 4
TREND_MIN_HISTORY_DAYS = 28
TREND_RISE_THRESHOLD = 0.15
MEDIUM_COMPARABLE_MIN_P95_SECONDS = 0.05
MEDIUM_MIN_COMPARABLE_TESTS = 50
HISTORY_COMMIT_LIMIT = 16
LIST_LIMIT = 15
SLOW_TEST_LIST_LIMIT = 50
UNKNOWN_CPU_MODEL = "unknown"
PR_NUMBER = re.compile(r"\(#(\d+)\)\s*$")
RECORD_SEPARATOR = "\x1e"
FIELD_SEPARATOR = "\x1f"


def _median(values: list[float]) -> float | None:
    return float(statistics.median(values)) if values else None


def _fmt(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _change(old: float, new: float) -> str:
    return "n/a" if old <= 0 else f"{(new - old) / old * 100:+.1f}%"


def _duration(started: object, completed: object) -> float | None:
    begin, end = _utc(started), _utc(completed)
    if begin is None or end is None or end < begin:
        return None
    return (end - begin).total_seconds()


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(f"missing or unreadable {path}: {exc}") from exc


def step_seconds(jobs_payload: object, step_name: str = FAST_STEP_NAME) -> float | None:
    jobs = jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
    for job in jobs if isinstance(jobs, list) else []:
        for step in job.get("steps") or []:
            if step.get("name") == step_name:
                return _duration(step.get("started_at"), step.get("completed_at"))
    return None


def medium_path_seconds(jobs_payload: object) -> float | None:
    jobs = jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
    collect: float | None = None
    shards: list[float] = []
    for job in jobs if isinstance(jobs, list) else []:
        seconds = _duration(job.get("started_at"), job.get("completed_at"))
        name = job.get("name", "")
        if seconds is None:
            continue
        if name == MEDIUM_COLLECT_JOB:
            collect = seconds
        elif MEDIUM_SHARD_JOB.fullmatch(name):
            shards.append(seconds)
    if collect is None or len(shards) < MEDIUM_SHARD_COUNT:
        return None
    return collect + max(shards)


@dataclass(frozen=True)
class StepSample:
    source: str
    run_id: int
    cpu_model: str
    step_seconds: float | None
    collection_seconds: float | None


def read_calibration_facts(run_dir: Path) -> tuple[str, float | None]:
    try:
        payload = json.loads((run_dir / "calibration.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UNKNOWN_CPU_MODEL, None
    if not isinstance(payload, dict):
        return UNKNOWN_CPU_MODEL, None
    model = payload.get("cpu_model")
    collection = payload.get("collection")
    seconds = collection.get("max_seconds") if isinstance(collection, dict) else None
    usable = isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and math.isfinite(seconds)
    return (model if isinstance(model, str) and model else UNKNOWN_CPU_MODEL), (float(seconds) if usable else None)


def _optional_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_pr_samples(manifest_path: Path, jobs_dir: Path) -> list[StepSample]:
    entries = read_json(manifest_path)
    if not isinstance(entries, list):
        raise BaselineError("refresh manifest must be a list of run entries")
    samples = []
    for entry in sorted(entries, key=lambda item: int(item["run_id"])):
        run_id = int(entry["run_id"])
        model, collection = read_calibration_facts(Path(str(entry["dir"])))
        step = step_seconds(_optional_json(jobs_dir / f"pr-{run_id}.json"))
        samples.append(StepSample("pr", run_id, model, step, collection))
    return samples


def load_trunk_samples(trunk_dir: Path) -> list[StepSample]:
    samples = []
    for run_dir in sorted(trunk_dir.glob("run-*"), key=lambda path: int(path.name.removeprefix("run-"))):
        run_id = int(run_dir.name.removeprefix("run-"))
        model, collection = read_calibration_facts(run_dir)
        step = step_seconds(_optional_json(trunk_dir / f"jobs-{run_id}.json"))
        samples.append(StepSample("trunk", run_id, model, step, collection))
    return samples


def cpu_model_markdown(samples: list[StepSample]) -> list[str]:
    lines = [
        "| source | cpu model | runs | median step s | min | max | median collection s |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    groups: dict[tuple[str, str], list[StepSample]] = {}
    for sample in samples:
        groups.setdefault((sample.source, sample.cpu_model), []).append(sample)
    for (source, model), group in sorted(groups.items()):
        steps = [item.step_seconds for item in group if item.step_seconds is not None]
        collection = [item.collection_seconds for item in group if item.collection_seconds is not None]
        lines.append(
            f"| {source} | {_cell(model)} | {len(steps)} | {_fmt(_median(steps))} | "
            f"{_fmt(min(steps) if steps else None)} | {_fmt(max(steps) if steps else None)} | "
            f"{_fmt(_median(collection), 2)} |"
        )
    return lines


def collection_trend_markdown(samples: list[StepSample]) -> list[str]:
    ordered = [item.collection_seconds for item in samples if item.source == "pr" and item.collection_seconds]
    if len(ordered) < 4:
        return ["Collection time trend: fewer than 4 source runs recorded a collection time."]
    half = len(ordered) // 2
    older, newer = statistics.median(ordered[:half]), statistics.median(ordered[-half:])
    return [
        f"Collection time (max seconds per run, {len(ordered)} source runs by run id): older half median "
        f"{older:.2f} s, newer half median {newer:.2f} s ({_change(older, newer)}).",
    ]


@dataclass(frozen=True)
class TrendPoint:
    date: datetime
    normalized: float
    raw_seconds: float
    reference: float
    anchored: bool = False
    exponent: float = 1.0


@dataclass(frozen=True)
class Trend:
    tier: str
    points: list[TrendPoint]
    armed: bool
    span_days: float
    previous_median: float | None
    latest: float | None
    change: float | None
    alarm: bool


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if result.returncode != 0:
        raise BaselineError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _git_blob(repo: Path, rev: str, path: str) -> object:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def _fast_point(manifest: object) -> TrendPoint | None:
    if not isinstance(manifest, dict):
        return None
    state = manifest.get("ceiling_state")
    reference = manifest.get("reference_calibration_best_seconds")
    date = _utc(manifest.get("generated_at"))
    total = state.get("total_seconds") if isinstance(state, dict) else None
    numbers = (total, reference)
    if date is None or any(isinstance(n, bool) or not isinstance(n, (int, float)) or n <= 0 for n in numbers):
        return None
    try:
        exponent = baseline_exponent(manifest)
        effective = anchor_calibration_seconds(manifest)
    except BaselineError:
        return None
    model = baseline_speed_model(manifest)
    anchored = model is not None and model["anchor_kind"] == "model"
    return TrendPoint(date, float(total), float(total), effective, anchored, exponent)


def _align_fast_points(points: dict[datetime, TrendPoint]) -> dict[datetime, TrendPoint]:
    if not points:
        return points
    ordered = [points[date] for date in sorted(points)]
    target = next((point for point in ordered if point.anchored), ordered[0])
    return {
        date: point
        if point.anchored
        else replace(
            point,
            normalized=point.raw_seconds * calibration_factor(target.reference, point.reference, target.exponent),
        )
        for date, point in points.items()
    }


def _medium_point(durations: object) -> TrendPoint | None:
    trend = durations.get("normalized_trend") if isinstance(durations, dict) else None
    if not isinstance(trend, dict):
        return None
    date = _utc(trend.get("generated_at"))
    normalized, raw = trend.get("normalized_sum"), trend.get("median_raw_seconds")
    numbers = (normalized, raw)
    if date is None or any(isinstance(n, bool) or not isinstance(n, (int, float)) or n <= 0 for n in numbers):
        return None
    return TrendPoint(date, float(normalized), float(raw), float(raw) / float(normalized))


def history_points(
    repo: Path, current_baseline: Path, current_medium: Path, limit: int = HISTORY_COMMIT_LIMIT
) -> dict[str, list[TrendPoint]]:
    fast_manifest_path = f"{FAST_BASELINE_PATH}/manifest.json"
    fast: dict[datetime, TrendPoint] = {}
    medium: dict[datetime, TrendPoint] = {}
    for rev in _git(repo, "log", f"-n{limit}", "--format=%H", "--", fast_manifest_path).split():
        point = _fast_point(_git_blob(repo, rev, fast_manifest_path))
        if point is not None:
            fast[point.date] = point
    for rev in _git(repo, "log", f"-n{limit}", "--format=%H", "--", MEDIUM_DURATIONS_PATH).split():
        medium_point = _medium_point(_git_blob(repo, rev, MEDIUM_DURATIONS_PATH))
        if medium_point is not None:
            medium[medium_point.date] = medium_point
    current_manifest = _optional_json(current_baseline / "manifest.json")
    current_fast = _fast_point(current_manifest)
    if current_fast is not None:
        fast[current_fast.date] = current_fast
    current_medium_point = _medium_point(_optional_json(current_medium))
    if current_medium_point is not None:
        medium[current_medium_point.date] = current_medium_point
    if not fast:
        return {"fast": [], "medium": []}
    since = min(fast)
    fast = _align_fast_points(fast)
    return {
        "fast": [fast[date] for date in sorted(fast)],
        "medium": [medium[date] for date in sorted(medium) if date >= since],
    }


def evaluate_trend(tier: str, points: list[TrendPoint], fast_history_days: float) -> Trend:
    ordered = sorted(points, key=lambda point: point.date)
    span = (ordered[-1].date - ordered[0].date).total_seconds() / 86400 if len(ordered) > 1 else 0.0
    armed = len(ordered) >= 2 and fast_history_days >= TREND_MIN_HISTORY_DAYS
    previous = _median([point.normalized for point in ordered[:-1]])
    latest = ordered[-1].normalized if ordered else None
    change = (latest - previous) / previous if armed and previous and latest is not None else None
    return Trend(
        tier, ordered, armed, span, previous, latest, change, change is not None and change > TREND_RISE_THRESHOLD
    )


def evaluate_trends(history: dict[str, list[TrendPoint]]) -> list[Trend]:
    fast = history["fast"]
    days = (max(p.date for p in fast) - min(p.date for p in fast)).total_seconds() / 86400 if fast else 0.0
    return [evaluate_trend(tier, history[tier], days) for tier in ("fast", "medium")]


def trend_markdown(trends: list[Trend]) -> list[str]:
    lines = [
        f"Normalized sum is in runner-speed units: fast = sum of per-test p50 seconds over the collected tier in the "
        f"baseline's anchor-runner seconds (baselines without a model anchor are converted from their calibration seconds to "
        f"the first anchored baseline's, or the earliest baseline's when none is anchored, by the ratio raised to "
        f"its recorded exponent); medium = median over Trunk runs of the summed shard test "
        f"seconds divided by each shard's own speed factor (median of its tests' seconds over their committed p95, "
        f"tests above {MEDIUM_COMPARABLE_MIN_P95_SECONDS} s). The alarm stays silent until "
        f"{TREND_MIN_HISTORY_DAYS} days of normalized history exist and fires when the latest sum is more than "
        f"{TREND_RISE_THRESHOLD:.0%} above the median of the earlier points.",
        "",
        "| tier | points | history days | previous median | latest | change | alarm |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for trend in trends:
        if trend.alarm:
            status = "rising"
        elif trend.armed:
            status = "ok"
        else:
            status = f"silent (needs {TREND_MIN_HISTORY_DAYS} days of normalized history)"
        change = "n/a" if trend.change is None else f"{trend.change * 100:+.1f}%"
        lines.append(
            f"| {trend.tier} | {len(trend.points)} | {trend.span_days:.1f} | {_fmt(trend.previous_median, 1)} | "
            f"{_fmt(trend.latest, 1)} | {change} | {status} |"
        )
    for trend in trends:
        if trend.points:
            lines += ["", f"{trend.tier} points (generated at, normalized sum, raw seconds):", ""]
            lines += [
                f"- {point.date.strftime('%Y-%m-%dT%H:%M:%SZ')}: {point.normalized:.1f} ({point.raw_seconds:.1f} s)"
                for point in trend.points
            ]
    return lines


def alarm_payload(trends: list[Trend]) -> dict[str, object]:
    return {
        "alarm": any(trend.alarm for trend in trends),
        "armed": any(trend.armed for trend in trends),
        "tiers": [
            {
                "tier": trend.tier,
                "armed": trend.armed,
                "alarm": trend.alarm,
                "latest": trend.latest,
                "previous_median": trend.previous_median,
                "change": trend.change,
            }
            for trend in trends
        ],
    }


def fast_report_markdown(samples: list[StepSample], trends: list[Trend]) -> str:
    lines = [
        "## Fast-step medians by CPU model",
        "",
        f"Median of the `{FAST_STEP_NAME}` step per source (pr = source pull-request runs, trunk = recent Trunk "
        "runs on develop) and runner CPU model.",
        "",
        *cpu_model_markdown(samples),
        "",
        *collection_trend_markdown(samples),
        "",
        "## Normalized tier sum trend",
        "",
        *trend_markdown(trends),
    ]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class MediumRun:
    run_id: int
    sha: str
    ids: set[str]
    measured: dict[str, float]
    path_seconds: float | None
    shards: dict[str, dict[str, float]]


def shard_speed_factor(tests: dict[str, float], recorded: dict[str, float]) -> float | None:
    ratios = [
        seconds / recorded[nodeid]
        for nodeid, seconds in tests.items()
        if recorded.get(nodeid, 0.0) > MEDIUM_COMPARABLE_MIN_P95_SECONDS
    ]
    if len(ratios) < MEDIUM_MIN_COMPARABLE_TESTS:
        return None
    factor = float(statistics.median(ratios))
    return factor if factor > 0 else None


def medium_run_normalized(run: MediumRun, recorded: dict[str, float]) -> tuple[float | None, int]:
    factors = [shard_speed_factor(tests, recorded) for tests in run.shards.values()]
    skipped = sum(1 for factor in factors if factor is None)
    if skipped or len(factors) < MEDIUM_SHARD_COUNT:
        return None, skipped
    return sum(sum(tests.values()) / factor for tests, factor in zip(run.shards.values(), factors)), 0


def medium_normalized_trend(
    runs: list[MediumRun], recorded: dict[str, float], generated_at: str
) -> dict[str, object] | None:
    normalized: list[float] = []
    raw: list[float] = []
    skipped_shards = 0
    for run in runs:
        value, skipped = medium_run_normalized(run, recorded)
        skipped_shards += skipped
        if value is not None:
            normalized.append(value)
            raw.append(sum(run.measured.values()))
    if not normalized:
        return None
    return {
        "generated_at": generated_at,
        "normalized_sum": round(float(statistics.median(normalized)), 3),
        "median_raw_seconds": round(float(statistics.median(raw)), 3),
        "runs": len(normalized),
        "skipped_runs": len(runs) - len(normalized),
        "skipped_shards": skipped_shards,
    }


def load_medium_runs(root: Path, run_ids: list[int]) -> list[MediumRun]:
    runs = []
    for run_id in sorted(run_ids):
        run_dir = root / f"run-{run_id}"
        sha_path = run_dir / "sha.txt"
        ids_paths = sorted(run_dir.glob("nodeids/medium-nodeids.txt"))
        shards = sorted(run_dir.glob("shard-*/shard-*-junit.xml"))
        if not sha_path.is_file() or not ids_paths or not shards:
            continue
        measured: dict[str, float] = {}
        shard_tests = read_shard_measured(shards)
        for tests in shard_tests.values():
            for nodeid, seconds in tests.items():
                measured[nodeid] = measured.get(nodeid, 0.0) + seconds
        runs.append(
            MediumRun(
                run_id,
                sha_path.read_text(encoding="utf-8").strip(),
                read_collected_ids(ids_paths[0]),
                measured,
                medium_path_seconds(_optional_json(run_dir / "jobs.json")),
                shard_tests,
            )
        )
    return runs


def medium_growth(runs: list[MediumRun], default_seconds: float) -> list[dict[str, object]]:
    samples: dict[str, list[float]] = {}
    for run in runs:
        for nodeid, seconds in run.measured.items():
            samples.setdefault(nodeid, []).append(seconds)
    p50 = {nodeid: _percentile(values, 50) for nodeid, values in samples.items()}

    def price(ids: set[str]) -> tuple[float, int]:
        unpriced = sum(1 for nodeid in ids if nodeid not in p50)
        return sum(p50.get(nodeid, default_seconds) for nodeid in ids), unpriced

    rows: list[dict[str, object]] = []
    for before, after in zip(runs, runs[1:]):
        added_seconds, added_unpriced = price(after.ids - before.ids)
        removed_seconds, removed_unpriced = price(before.ids - after.ids)
        rows.append(
            {
                "from_sha": before.sha,
                "to_sha": after.sha,
                "run_id": after.run_id,
                "added": len(after.ids - before.ids),
                "removed": len(before.ids - after.ids),
                "added_seconds": added_seconds,
                "removed_seconds": removed_seconds,
                "net_seconds": added_seconds - removed_seconds,
                "unpriced": added_unpriced + removed_unpriced,
            }
        )
    return rows


def medium_report_markdown(
    runs: list[MediumRun], default_seconds: float, trends: list[Trend], point: dict[str, object] | None = None
) -> str:
    paths = [run.path_seconds for run in runs if run.path_seconds is not None]
    lines = [
        "## Medium path",
        "",
        f"Median medium path (medium-collect job plus the slowest medium-test shard job) over {len(paths)} of "
        f"{len(runs)} Trunk runs: {_fmt(_median(paths))} s.",
        "",
        "## Medium growth per merge commit",
        "",
        "Consecutive Trunk `t2-medium-nodeids` artifacts, added and removed tests priced by their Trunk shard p50 "
        f"(tests never measured are priced at the recorded default of {default_seconds:.4f} s).",
        "",
    ]
    rows = medium_growth(runs, default_seconds)
    if not rows:
        lines.append("Fewer than 2 Trunk runs carry node ids, so no growth was measured.")
    else:
        lines += [
            "| from | to | added | removed | added s | removed s | net s | unpriced |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        lines += [
            f"| {row['from_sha'][:10]} | {row['to_sha'][:10]} | {row['added']} | {row['removed']} | "
            f"{row['added_seconds']:.2f} | {row['removed_seconds']:.2f} | {row['net_seconds']:+.2f} | "
            f"{row['unpriced']} |"
            for row in rows
        ]
    if point is None:
        lines += [
            "",
            "No Trunk run had every shard with enough comparable tests, so no normalized medium point was recorded.",
        ]
    else:
        lines += [
            "",
            f"Normalized medium point recorded from {point['runs']} Trunk runs "
            f"({point['skipped_runs']} skipped, {point['skipped_shards']} shards with fewer than "
            f"{MEDIUM_MIN_COMPARABLE_TESTS} comparable tests): {point['normalized_sum']}.",
        ]
    lines += ["", "## Normalized tier sum trend", "", *trend_markdown(trends)]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class MergedPull:
    number: int
    sha: str
    files: frozenset[str]


def merged_pulls_since(repo: Path, since: str) -> list[MergedPull]:
    output = _git(
        repo,
        "log",
        "--first-parent",
        f"--since={since}",
        f"--format={RECORD_SEPARATOR}%H{FIELD_SEPARATOR}%s",
        "--name-only",
    )
    pulls = []
    for record in output.split(RECORD_SEPARATOR):
        if not record.strip():
            continue
        head, _, files = record.partition("\n")
        sha, _, subject = head.partition(FIELD_SEPARATOR)
        match = PR_NUMBER.search(subject)
        if match:
            pulls.append(MergedPull(int(match.group(1)), sha, frozenset(line for line in files.splitlines() if line)))
    return pulls


def file_growth(current: dict[str, float], previous: dict[str, float], ids: set[str]) -> dict[str, dict[str, float]]:
    growth: dict[str, dict[str, float]] = {}
    for nodeid in ids & current.keys():
        path = nodeid.split("::", 1)[0]
        entry = growth.setdefault(path, {"added": 0.0, "slowed": 0.0})
        if nodeid not in previous:
            entry["added"] += current[nodeid]
        elif current[nodeid] > previous[nodeid]:
            entry["slowed"] += current[nodeid] - previous[nodeid]
    return {path: entry for path, entry in growth.items() if entry["added"] + entry["slowed"] > 0}


def attribute_growth(growth: dict[str, dict[str, float]], pulls: list[MergedPull]) -> dict[str, Any]:
    touched: dict[str, list[MergedPull]] = {}
    for pull in pulls:
        for path in pull.files & growth.keys():
            touched.setdefault(path, []).append(pull)
    rows: dict[int, dict[str, Any]] = {}
    for path, owners in touched.items():
        for pull in owners:
            row = rows.setdefault(
                pull.number, {"pr": pull.number, "sha": pull.sha, "added": 0.0, "slowed": 0.0, "files": [], "shared": 0}
            )
            row["added"] += growth[path]["added"]
            row["slowed"] += growth[path]["slowed"]
            row["files"].append(path)
            row["shared"] += 1 if len(owners) > 1 else 0
    unattributed = {path: entry for path, entry in growth.items() if path not in touched}
    return {
        "pulls": sorted(rows.values(), key=lambda row: (-(row["added"] + row["slowed"]), row["pr"])),
        "unattributed": {
            "files": sorted(unattributed),
            "added": sum(entry["added"] for entry in unattributed.values()),
            "slowed": sum(entry["slowed"] for entry in unattributed.values()),
        },
    }


def slow_tests(tests: dict[str, float], ids: set[str]) -> list[tuple[str, float]]:
    over = [(nodeid, tests[nodeid]) for nodeid in ids if nodeid in tests and tests[nodeid] > VERIFY_TEST_WARN_SECONDS]
    return sorted(over, key=lambda item: (-item[1], item[0]))


def over_ceiling_issue_markdown(
    current_baseline: dict[str, Any],
    previous_baseline: dict[str, Any],
    collected: set[str],
    report: dict[str, Any],
    pulls: list[MergedPull],
    run_url: str | None,
) -> str:
    current = baseline_tests_map(current_baseline)
    scale = previous_units_scale(current_baseline, previous_baseline)
    previous = {nodeid: value * scale for nodeid, value in baseline_tests_map(previous_baseline).items()}
    lines = [ceiling_markdown(report).rstrip("\n"), ""]
    slow = slow_tests(current, collected)
    lines += [
        f"## Tests over {VERIFY_TEST_WARN_SECONDS:.1f} s p50",
        "",
        f"{len(slow)} collected fast tests sum to {sum(seconds for _, seconds in slow):.1f} s above "
        f"{VERIFY_TEST_WARN_SECONDS:.1f} s p50 each.",
        "",
        "| Test | p50 |",
        "| --- | ---: |",
    ]
    lines += [f"| {_cell(nodeid)} | {seconds:.2f} s |" for nodeid, seconds in slow[:SLOW_TEST_LIST_LIMIT]]
    if len(slow) > SLOW_TEST_LIST_LIMIT:
        lines.append(f"| ... and {len(slow) - SLOW_TEST_LIST_LIMIT} more | |")
    attribution = attribute_growth(file_growth(current, previous, collected), pulls)
    lines += [
        "",
        "## Growth by pull request merged since the previous baseline",
        "",
        "Growth counts tests added since the previous baseline and slowdowns of existing tests, in each file a "
        "pull request touched; a file touched by several pull requests is counted for each and marked shared.",
        "",
        "| Pull request | Added tests | Slowdowns | Files | Shared files |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    lines += [
        f"| #{row['pr']} | {row['added']:.1f} s | {row['slowed']:.1f} s | {len(row['files'])} | {row['shared']} |"
        for row in attribution["pulls"][:LIST_LIMIT]
    ]
    rest = attribution["unattributed"]
    lines += [
        "",
        f"Growth in files no merged pull request touched (runner mix, shared fixtures or load): "
        f"{rest['added']:.1f} s added, {rest['slowed']:.1f} s slowdowns across {len(rest['files'])} files.",
    ]
    if run_url:
        lines += ["", f"Workflow run: {run_url}"]
    return "\n".join(lines) + "\n"


def over_ceiling_issue_command(args: argparse.Namespace) -> int:
    previous = read_sharded_baseline(Path(args.previous))
    report = read_json(Path(args.ceiling_report))
    pulls = merged_pulls_since(Path(args.repo), str(previous["generated_at"]))
    text = over_ceiling_issue_markdown(
        read_sharded_baseline(Path(args.baseline)),
        previous,
        read_collected_ids(Path(args.collected_ids)),
        report,
        pulls,
        args.run_url,
    )
    Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


def _write_outputs(markdown: str, out: str | None, trends: list[Trend], alarm_out: str | None) -> None:
    if out:
        Path(out).write_text(markdown, encoding="utf-8")
    if alarm_out:
        Path(alarm_out).write_text(json.dumps(alarm_payload(trends), indent=2) + "\n", encoding="utf-8")
    print(markdown)


def fast_report_command(args: argparse.Namespace) -> int:
    samples = load_pr_samples(Path(args.manifest), Path(args.jobs_dir))
    trunk_dir = Path(args.trunk_dir)
    if trunk_dir.is_dir():
        samples += load_trunk_samples(trunk_dir)
    trends = evaluate_trends(history_points(Path(args.repo), Path(args.baseline), Path(args.medium_durations)))
    _write_outputs(fast_report_markdown(samples, trends), args.out, trends, args.alarm_out)
    return 0


def medium_report_command(args: argparse.Namespace) -> int:
    root = Path(args.medium_dir)
    ids = [int(line) for line in Path(args.run_ids).read_text(encoding="utf-8").split()]
    runs = load_medium_runs(root, ids)
    recorded = read_json(Path(args.medium_durations))
    default = float(recorded.get("default_seconds") or 0.0)
    recorded_p95 = read_medium_recorded(Path(args.recorded or args.medium_durations))
    point = medium_normalized_trend(
        runs, recorded_p95, args.generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    if point is not None:
        recorded["normalized_trend"] = point
        Path(args.medium_durations).write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
    trends = evaluate_trends(history_points(Path(args.repo), Path(args.baseline), Path(args.medium_durations)))
    _write_outputs(medium_report_markdown(runs, default, trends, point), args.out, trends, None)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report the duration facts a baseline refresh gathers.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    fast = subparsers.add_parser("fast-report", help="Fast refresh summary and trend alarm state.")
    fast.add_argument("--manifest", required=True)
    fast.add_argument("--jobs-dir", required=True)
    fast.add_argument("--trunk-dir", required=True)
    fast.add_argument("--baseline", default=FAST_BASELINE_PATH)
    fast.add_argument("--medium-durations", default=MEDIUM_DURATIONS_PATH)
    fast.add_argument("--repo", default=".")
    fast.add_argument("--out", default=None)
    fast.add_argument("--alarm-out", default=None)
    fast.set_defaults(handler=fast_report_command)
    medium = subparsers.add_parser("medium-report", help="Medium refresh summary.")
    medium.add_argument("--medium-dir", required=True)
    medium.add_argument("--run-ids", required=True)
    medium.add_argument("--baseline", default=FAST_BASELINE_PATH)
    medium.add_argument("--medium-durations", default=MEDIUM_DURATIONS_PATH)
    medium.add_argument("--repo", default=".")
    medium.add_argument("--out", default=None)
    medium.add_argument("--generated-at", default=None)
    medium.add_argument("--recorded", default=None)
    medium.set_defaults(handler=medium_report_command)
    issue = subparsers.add_parser("over-ceiling-issue", help="Issue body for an over-ceiling refresh.")
    issue.add_argument("--baseline", required=True)
    issue.add_argument("--previous", required=True)
    issue.add_argument("--collected-ids", required=True)
    issue.add_argument("--ceiling-report", required=True)
    issue.add_argument("--repo", default=".")
    issue.add_argument("--run-url", default=None)
    issue.add_argument("--out", required=True)
    issue.set_defaults(handler=over_ceiling_issue_command)
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except BaselineError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
