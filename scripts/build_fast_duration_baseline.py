from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import stat
import statistics
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from scripts.release_canary_sharding import load_durations, partition_node_ids
from tests.duration_policy import _junit_nodeid, _percentile

SCHEMA = 1
MARKER_EXPRESSION = "fast and not (slow or stress or resource_heavy or live_integration)"
COVERAGE_ENABLED = True
XDIST_MODE = "auto"
GATE_SUM_TOLERANCE = 0.10
GATE_COVERAGE_MINIMUM = 0.95
MEDIUM_SKEW_THRESHOLD = 0.20
MEDIUM_STALE_LIST_LIMIT = 50
MEDIUM_MIN_DELTA_SECONDS = 0.1
MEDIUM_MIN_RELATIVE_DELTA = 0.20
MEDIUM_SHARD_COUNT = 4
TEST_SHARD_COUNT = 8
SUMMARY_NAME = "SUMMARY.md"
SUMMARY_LIST_LIMIT = 15
REFRESH_RUN_DIR = "fast-refresh/runs/run-{run_id}"
REJECTION_CODES = (
    "calibration-unreadable",
    "calibration-invalid",
    "junit-unreadable",
    "junit-time-invalid",
    "junit-no-samples",
)
MAX_SOURCE_RUNS = 20
MIN_SOURCE_RUNS = 10
DEFAULT_CALIBRATION_EXPONENT = 1.0
MIN_CALIBRATION_EXPONENT = 1.0
MAX_CALIBRATION_EXPONENT = 2.5
CALIBRATION_EXPONENT_DECIMALS = 4
CALIBRATION_EXPONENT_TOLERANCE = 1e-3
FIT_MIN_TEST_SECONDS = 0.005
FIT_MIN_LOG_SPREAD = 0.02
MIN_MODEL_RUNS = 2
ANCHOR_MODEL = "amd epyc 7763 64-core processor"
SPEED_MODEL_DECIMALS = 6
SPEED_MODEL_TOLERANCE = 1e-3
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
BASELINE_BRANCH = "develop"
COMMITTED_FILE_MODE = "100644"
GITHUB_API_TIMEOUT_SECONDS = 60
GITHUB_ARTIFACT_TIMEOUT_SECONDS = 300
CEILING_STATE_KEYS = frozenset({"over", "total_seconds", "ceiling_seconds", "issue"})
CEILING_STATE_UNITS_KEY = "units"
CEILING_SCHEMA = 2
CEILING_HEADROOM = 0.10
CEILING_KEYS = frozenset(
    {
        "schema",
        "rule",
        "units",
        "anchor",
        "reallocation_merge_sha",
        "baseline_commit",
        "source_run_ids",
        "baseline_sum_seconds",
        "headroom",
        "ceiling_seconds",
        "reason",
    }
)
ARTIFACT_MEMBERS = frozenset({"junit.xml", "calibration.json", "collection.jsonl", "head-ids.json", "phases.jsonl"})
ARTIFACT_MAX_BYTES = 256 * 1024 * 1024
GENERATED_AT_WINDOW = timedelta(days=30)
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
BACKTICK_RUNS = re.compile(r"`+")
Api = Callable[[str], Any]
Fetch = Callable[[str], bytes]


class Ceiling(NamedTuple):
    seconds: float
    anchor: str


class BaselineError(RuntimeError):
    pass


class SourceRunError(BaselineError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def read_calibration_best(run_dir: Path) -> tuple[float, dict[str, Any]]:
    try:
        payload = json.loads((run_dir / "calibration.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SourceRunError("calibration-unreadable", f"missing or unreadable calibration.json: {exc}") from exc
    workload = payload.get("workload") if isinstance(payload, dict) else None
    best = workload.get("best_seconds") if isinstance(workload, dict) else None
    if isinstance(best, bool) or not isinstance(best, (int, float)):
        raise SourceRunError("calibration-invalid", "calibration workload.best_seconds is not numeric")
    if not math.isfinite(best) or best <= 0:
        raise SourceRunError("calibration-invalid", "calibration workload.best_seconds is not finite and positive")
    metadata: dict[str, Any] = {}
    if isinstance(payload, dict):
        cpu_model = payload.get("cpu_model")
        if cpu_model is not None and not isinstance(cpu_model, str):
            raise SourceRunError("calibration-invalid", "calibration cpu_model must be a string or null")
        for key in ("python", "cpu_count", "cpu_model"):
            if payload.get(key) is not None:
                metadata[key] = payload[key]
    return float(best), metadata


def calibration_factor(reference: float, best: float, exponent: float) -> float:
    return (reference / best) ** exponent


def baseline_exponent(baseline: dict[str, Any]) -> float:
    value = baseline.get("calibration_exponent", DEFAULT_CALIBRATION_EXPONENT)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise BaselineError("baseline manifest calibration_exponent must be a finite positive number")
    return float(value)


def _run_speed_log(samples: dict[str, list[float]], typical: dict[str, float]) -> float | None:
    ratios = [
        statistics.fmean(values) / typical[nodeid]
        for nodeid, values in samples.items()
        if nodeid in typical and typical[nodeid] > 0
    ]
    positive = [ratio for ratio in ratios if ratio > 0]
    return math.log(statistics.median(positive)) if positive else None


def run_log_speeds(runs: list[dict[str, list[float]]]) -> list[float | None]:
    per_test: dict[str, list[float]] = {}
    for samples in runs:
        for nodeid, values in samples.items():
            per_test.setdefault(nodeid, []).append(statistics.fmean(values))
    typical = {
        nodeid: float(statistics.median(values))
        for nodeid, values in per_test.items()
        if len(values) * 2 >= len(runs) and statistics.median(values) >= FIT_MIN_TEST_SECONDS
    }
    return [_run_speed_log(samples, typical) for samples in runs]


def fit_calibration(bests: list[float], speeds: list[float | None]) -> tuple[float, float]:
    reference = float(statistics.median(bests)) if bests else 1.0
    points = [(math.log(best / reference), speed) for best, speed in zip(bests, speeds) if speed is not None]
    if not points:
        return DEFAULT_CALIBRATION_EXPONENT, 0.0
    mean_x = statistics.fmean(x for x, _y in points)
    mean_y = statistics.fmean(y for _x, y in points)
    sxx = sum((x - mean_x) ** 2 for x, _y in points)
    exponent = DEFAULT_CALIBRATION_EXPONENT
    if len(points) >= MIN_SOURCE_RUNS and math.sqrt(sxx / len(points)) >= FIT_MIN_LOG_SPREAD:
        slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / sxx
        exponent = round(
            min(MAX_CALIBRATION_EXPONENT, max(MIN_CALIBRATION_EXPONENT, slope)), CALIBRATION_EXPONENT_DECIMALS
        )
    return exponent, mean_y - exponent * mean_x


def build_speed_model(cpu_models: list[str | None], speeds: list[float | None], intercept: float) -> dict[str, Any]:
    by_model: dict[str, list[float]] = {}
    for model, speed in zip(cpu_models, speeds):
        if model is not None and speed is not None:
            by_model.setdefault(model, []).append(math.exp(speed))
    table = {
        model: (float(statistics.median(values)), len(values))
        for model, values in by_model.items()
        if len(values) >= MIN_MODEL_RUNS
    }
    if ANCHOR_MODEL in table:
        anchor, kind, level = ANCHOR_MODEL, "model", table[ANCHOR_MODEL][0]
    else:
        everyone = [math.exp(speed) for speed in speeds if speed is not None]
        anchor, kind, level = "median", "median", float(statistics.median(everyone)) if everyone else 1.0
    return {
        "anchor": anchor,
        "anchor_kind": kind,
        "calibration_intercept": round(intercept - math.log(level), SPEED_MODEL_DECIMALS),
        "factors": {
            model: {"factor": round(factor / level, SPEED_MODEL_DECIMALS), "runs": runs}
            for model, (factor, runs) in sorted(table.items())
        },
    }


def baseline_speed_model(baseline: dict[str, Any]) -> dict[str, Any] | None:
    model = baseline.get("speed_model")
    if model is None:
        return None
    problem = BaselineError("baseline manifest speed_model is malformed")
    if not isinstance(model, dict) or not isinstance(model.get("factors"), dict):
        raise problem
    if model.get("anchor_kind") not in ("model", "median") or not isinstance(model.get("anchor"), str):
        raise problem
    intercept = model.get("calibration_intercept")
    if isinstance(intercept, bool) or not isinstance(intercept, (int, float)) or not math.isfinite(intercept):
        raise problem
    for entry in model["factors"].values():
        factor = entry.get("factor") if isinstance(entry, dict) else None
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not math.isfinite(factor) or factor <= 0:
            raise problem
    return model


def run_speed_factor(baseline: dict[str, Any], best: float, cpu_model: str | None) -> tuple[float, str]:
    reference = baseline_reference(baseline)
    model = baseline_speed_model(baseline)
    if model is None:
        return calibration_factor(reference, best, baseline_exponent(baseline)), "calibration"
    entry = model["factors"].get(cpu_model) if cpu_model else None
    if entry is not None:
        return 1.0 / float(entry["factor"]), "model"
    mapped = calibration_factor(reference, best, baseline_exponent(baseline))
    return mapped / math.exp(float(model["calibration_intercept"])), "calibration"


def previous_units_scale(current: dict[str, Any], previous: dict[str, Any]) -> float:
    current_model, previous_model = baseline_speed_model(current), baseline_speed_model(previous)
    if (
        current_model is not None
        and previous_model is not None
        and current_model["anchor_kind"] == previous_model["anchor_kind"] == "model"
        and current_model["anchor"] == previous_model["anchor"]
    ):
        return 1.0
    return calibration_factor(
        anchor_calibration_seconds(current), anchor_calibration_seconds(previous), baseline_exponent(current)
    )


def speed_units(baseline: dict[str, Any]) -> str | None:
    model = baseline_speed_model(baseline)
    if model is None:
        return None
    return f"anchor model {model['anchor']}" if model["anchor_kind"] == "model" else "anchor cross-run median"


def anchor_calibration_seconds(baseline: dict[str, Any]) -> float:
    reference = baseline_reference(baseline)
    model = baseline_speed_model(baseline)
    if model is None:
        return reference
    return reference * math.exp(-float(model["calibration_intercept"]) / baseline_exponent(baseline))


def read_run_samples(run_dir: Path) -> dict[str, list[float]]:
    junit_path = run_dir / "junit.xml"
    try:
        root = ET.parse(junit_path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise SourceRunError("junit-unreadable", f"missing or unreadable junit.xml: {exc}") from exc
    samples: dict[str, list[float]] = {}
    for testcase in root.iter("testcase"):
        raw_time = testcase.get("time")
        if raw_time is None:
            continue
        try:
            duration = float(raw_time)
        except ValueError as exc:
            raise SourceRunError("junit-time-invalid", f"invalid junit time {raw_time!r} in {junit_path}") from exc
        if not math.isfinite(duration) or duration < 0:
            raise SourceRunError("junit-time-invalid", f"invalid junit time {raw_time!r} in {junit_path}")
        nodeid = _junit_nodeid(testcase)
        if nodeid is None:
            continue
        samples.setdefault(nodeid, []).append(duration)
    if not samples:
        raise SourceRunError("junit-no-samples", f"no usable testcase samples in {junit_path}")
    return samples


def load_manifest(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list) or not payload:
        raise BaselineError("manifest must be a non-empty list of run entries")
    entries: list[dict[str, Any]] = []
    for entry in payload:
        if not isinstance(entry, dict):
            raise BaselineError("manifest entries must be objects")
        for key in ("run_id", "pr", "sha", "artifact_id", "dir"):
            if entry.get(key) is None:
                raise BaselineError(f"manifest entry is missing {key!r}")
        entries.append(entry)
    return entries


def build_baseline(entries: list[dict[str, Any]], generated_at: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ordered = sorted(entries, key=lambda entry: (int(entry["run_id"]), int(entry["artifact_id"])))
    usable: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for entry in ordered:
        run_dir = Path(str(entry["dir"]))
        try:
            best, metadata = read_calibration_best(run_dir)
            samples = read_run_samples(run_dir)
        except SourceRunError as exc:
            rejected.append(
                {
                    "run_id": entry["run_id"],
                    "pr": entry["pr"],
                    "sha": entry["sha"],
                    "artifact_id": entry["artifact_id"],
                    "reason": exc.code,
                }
            )
            continue
        usable.append(
            {
                "run_id": entry["run_id"],
                "pr": entry["pr"],
                "sha": entry["sha"],
                "artifact_id": entry["artifact_id"],
                "best_seconds": best,
                "metadata": metadata,
                "samples": samples,
            }
        )
    if not usable:
        raise BaselineError("no usable source runs: every run is missing a calibration value or junit samples")
    reference = float(statistics.median([run["best_seconds"] for run in usable]))
    speeds = run_log_speeds([run["samples"] for run in usable])
    exponent, intercept = fit_calibration([float(run["best_seconds"]) for run in usable], speeds)
    scale_source: dict[str, Any] = {
        "reference_calibration_best_seconds": reference,
        "calibration_exponent": exponent,
        "speed_model": build_speed_model([run["metadata"].get("cpu_model") for run in usable], speeds, intercept),
    }
    normalized: dict[str, list[float]] = {}
    run_records: list[dict[str, Any]] = []
    for run in usable:
        best = float(run["best_seconds"])
        factor, source = run_speed_factor(scale_source, best, run["metadata"].get("cpu_model"))
        record: dict[str, Any] = {
            "run_id": run["run_id"],
            "pr": run["pr"],
            "sha": run["sha"],
            "artifact_id": run["artifact_id"],
            "calibration_best_seconds": best,
            "speed_factor": factor,
            "speed_source": source,
            "test_count": sum(len(values) for values in run["samples"].values()),
        }
        record.update(run["metadata"])
        run_records.append(record)
        for nodeid in sorted(run["samples"]):
            for raw in run["samples"][nodeid]:
                normalized.setdefault(nodeid, []).append(raw * factor)
    tests = [
        {"id": nodeid, "p50_seconds": round(_percentile(values, 50), 6)}
        for nodeid, values in sorted(normalized.items())
    ]
    baseline = {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "generator": "scripts/build_fast_duration_baseline.py",
        "config": {
            "coverage": COVERAGE_ENABLED,
            "xdist": XDIST_MODE,
            "marker_expression": MARKER_EXPRESSION,
        },
        "reference_calibration_best_seconds": reference,
        **{key: value for key, value in scale_source.items() if key != "reference_calibration_best_seconds"},
        "run_count": len(run_records),
        "rejected_count": len(rejected),
        "runs": run_records,
        "rejected_runs": rejected,
        "tests": tests,
    }
    return baseline, rejected


def test_shard_index(nodeid: str) -> int:
    digest = hashlib.sha1(nodeid.encode("utf-8")).hexdigest()
    return int(digest, 16) % TEST_SHARD_COUNT


def write_sharded_baseline(output_dir: Path, baseline: dict[str, Any]) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = {key: baseline[key] for key in baseline if key not in {"tests", "test_shard_count", "ceiling_state"}}
    if "ceiling_state" in baseline:
        manifest["ceiling_state"] = baseline["ceiling_state"]
    manifest["test_shard_count"] = TEST_SHARD_COUNT
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    buckets: dict[int, list[dict[str, Any]]] = {index: [] for index in range(TEST_SHARD_COUNT)}
    for record in baseline["tests"]:
        buckets[test_shard_index(record["id"])].append(record)
    written = [manifest_path]
    for index in range(TEST_SHARD_COUNT):
        shard_path = output_dir / f"tests-{index:02d}.json"
        shard_path.write_text(json.dumps(buckets[index], indent=2) + "\n", encoding="utf-8", newline="\n")
        written.append(shard_path)
    return written


def read_sharded_baseline(input_dir: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((input_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(f"missing or unreadable baseline manifest: {exc}") from exc
    if manifest.get("schema") != SCHEMA:
        raise BaselineError(f"unsupported baseline schema: {manifest.get('schema')!r}")
    shard_count = manifest.get("test_shard_count")
    if shard_count != TEST_SHARD_COUNT:
        raise BaselineError(f"unsupported test shard count: {shard_count!r}")
    tests: list[dict[str, Any]] = []
    for index in range(TEST_SHARD_COUNT):
        try:
            records = json.loads((input_dir / f"tests-{index:02d}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BaselineError(f"missing or unreadable baseline shard {index:02d}: {exc}") from exc
        if not isinstance(records, list):
            raise BaselineError(f"baseline shard {index:02d} must be a list of records")
        tests.extend(records)
    return {**manifest, "tests": tests}


def run_sums(baseline: dict[str, Any], entries: list[dict[str, Any]]) -> list[float]:
    factors = {int(run["run_id"]): float(run["speed_factor"]) for run in baseline["runs"]}
    totals: list[float] = []
    for entry in entries:
        run_id = int(entry["run_id"])
        if run_id not in factors:
            continue
        samples = read_run_samples(Path(str(entry["dir"])))
        totals.append(sum(raw * factors[run_id] for values in samples.values() for raw in values))
    return totals


def baseline_tests_map(baseline: dict[str, Any]) -> dict[str, float]:
    records = baseline.get("tests")
    if not isinstance(records, list):
        raise BaselineError("baseline tests must be a list of id/p50_seconds records")
    tests: dict[str, float] = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise BaselineError("baseline test records must carry a string id")
        value = record.get("p50_seconds")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise BaselineError(f"baseline record for {record.get('id')!r} must contain numeric p50_seconds")
        amount = float(value)
        if not math.isfinite(amount) or amount < 0:
            raise BaselineError(f"baseline record for {record.get('id')!r} must be finite and non-negative")
        tests[record["id"]] = amount
    return tests


def _cell(text: object) -> str:
    flat = CONTROL_CHARACTERS.sub(" ", str(text))
    longest = max((len(run) for run in BACKTICK_RUNS.findall(flat)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if flat.startswith("`") or flat.endswith("`") else ""
    return f"{fence}{pad}{flat.replace('|', chr(92) + '|')}{pad}{fence}"


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BaselineError("baseline manifest run records must carry integer ids")
    return value


def _area(nodeid: str) -> str:
    parts = nodeid.split("::", 1)[0].split("/")
    return "/".join(parts[:3]) if len(parts) > 3 else "/".join(parts[:-1]) or parts[0]


def _seconds(value: float) -> str:
    return f"{value:.3f}"


def _change(old: float, new: float) -> str:
    if old <= 0:
        return "new" if new > 0 else "0.0%"
    return f"{(new - old) / old * 100:+.1f}%"


def _reference_seconds(baseline: dict[str, Any]) -> str:
    value = baseline.get("reference_calibration_best_seconds")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BaselineError("baseline manifest must carry a finite reference_calibration_best_seconds")
    return f"{value:.6f}"


def _exponent_rows(previous: dict[str, Any], current: dict[str, Any]) -> list[str]:
    if "calibration_exponent" not in current:
        return []
    rows = [f"| calibration exponent | {baseline_exponent(previous):.4f} | {baseline_exponent(current):.4f} | |"]
    if baseline_speed_model(current) is not None:
        rows.append(f"| speed units | {speed_units(previous) or 'calibration reference'} | {speed_units(current)} | |")
    return rows


def _speed_model_section(current: dict[str, Any]) -> list[str]:
    model = baseline_speed_model(current)
    if model is None:
        return []
    lines = [
        "## Runner speed model",
        "",
        f"Factors are relative to the {speed_units(current)}; a run on a model not listed falls back to the "
        f"calibration power law (exponent {baseline_exponent(current):.4f}, intercept "
        f"{float(model['calibration_intercept']):.4f}).",
        "",
        "| cpu model | runs | factor |",
        "| --- | ---: | ---: |",
    ]
    for name, entry in model["factors"].items():
        lines.append(f"| {_cell(name)} | {entry['runs']} | {float(entry['factor']):.4f} |")
    return [*lines, ""]


def _rejection_code(reason: object) -> str:
    return reason if isinstance(reason, str) and reason in REJECTION_CODES else "unrecognized"


def summary_markdown(previous: dict[str, Any], current: dict[str, Any]) -> str:
    old = baseline_tests_map(previous)
    new = baseline_tests_map(current)
    kept = sorted(old.keys() & new.keys())
    added = sorted(new.keys() - old.keys(), key=lambda nodeid: (-new[nodeid], nodeid))
    removed = sorted(old.keys() - new.keys(), key=lambda nodeid: (-old[nodeid], nodeid))
    old_sum, new_sum = sum(old.values()), sum(new.values())
    kept_old, kept_new = sum(old[nodeid] for nodeid in kept), sum(new[nodeid] for nodeid in kept)
    lines = [
        "# Fast-tier duration baseline refresh",
        "",
        "Generated by `scripts/build_fast_duration_baseline.py summary` from the previous and the refreshed baseline.",
        "CI rebuilds the baseline and this summary from the source runs in `manifest.json` and fails unless both",
        "match the committed files byte for byte.",
        "",
        "## Totals",
        "",
        "| measure | previous | refreshed | change |",
        "| --- | ---: | ---: | ---: |",
        f"| sum of p50 seconds | {_seconds(old_sum)} | {_seconds(new_sum)} | {_change(old_sum, new_sum)} |",
        f"| sum over tests in both | {_seconds(kept_old)} | {_seconds(kept_new)} | {_change(kept_old, kept_new)} |",
        f"| tests | {len(old)} | {len(new)} | +{len(added)} / -{len(removed)} |",
        f"| reference calibration seconds | {_reference_seconds(previous)} | {_reference_seconds(current)} | |",
        *_exponent_rows(previous, current),
        "",
        *_speed_model_section(current),
        "## Change by area (tests in both)",
        "",
        "| area | tests | previous | refreshed | change |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    areas: dict[str, list[float]] = {}
    for nodeid in kept:
        totals = areas.setdefault(_area(nodeid), [0, 0.0, 0.0])
        totals[0] += 1
        totals[1] += old[nodeid]
        totals[2] += new[nodeid]
    for area, (count, before, after) in sorted(
        areas.items(), key=lambda item: (-abs(item[1][2] - item[1][1]), item[0])
    )[:SUMMARY_LIST_LIMIT]:
        lines.append(
            f"| {_cell(area)} | {int(count)} | {_seconds(before)} | {_seconds(after)} | {_change(before, after)} |"
        )
    moved = sorted(kept, key=lambda nodeid: (-(new[nodeid] - old[nodeid]), nodeid))
    for title, chosen in (
        ("Largest increases", [nodeid for nodeid in moved if new[nodeid] > old[nodeid]][:SUMMARY_LIST_LIMIT]),
        (
            "Largest decreases",
            [nodeid for nodeid in reversed(moved) if new[nodeid] < old[nodeid]][:SUMMARY_LIST_LIMIT],
        ),
    ):
        lines += ["", f"## {title}", "", "| test | previous | refreshed | change |", "| --- | ---: | ---: | ---: |"]
        lines += [
            f"| {_cell(nodeid)} | {_seconds(old[nodeid])} | {_seconds(new[nodeid])} | "
            f"{_change(old[nodeid], new[nodeid])} |"
            for nodeid in chosen
        ]
    for title, chosen, values in (
        ("Slowest added tests", added[:SUMMARY_LIST_LIMIT], new),
        ("Slowest removed tests", removed[:SUMMARY_LIST_LIMIT], old),
    ):
        lines += ["", f"## {title}", "", "| test | p50 seconds |", "| --- | ---: |"]
        lines += [f"| {_cell(nodeid)} | {_seconds(values[nodeid])} |" for nodeid in chosen]
    lines += [
        "",
        "## Source runs",
        "",
        "| run | pr | sha | speed factor | tests |",
        "| ---: | ---: | --- | ---: | ---: |",
    ]
    for run in current.get("runs", []):
        lines.append(
            f"| {_count(run['run_id'])} | {_count(run['pr'])} | {_cell(run['sha'])} | "
            f"{float(run['speed_factor']):.3f} | {_count(run['test_count'])} |"
        )
    models = Counter(run["cpu_model"] for run in current.get("runs", []) if run.get("cpu_model"))
    if models:
        lines += ["", "## Runner CPU models", "", "| cpu model | runs |", "| --- | ---: |"]
        lines += [f"| {_cell(model)} | {count} |" for model, count in sorted(models.items())]
    rejected = current.get("rejected_runs", [])
    lines += ["", f"Rejected source runs: {len(rejected)}."]
    if rejected:
        lines.append("")
    lines += [
        f"- run {_count(item['run_id'])} (pr {_count(item['pr'])}): {_rejection_code(item.get('reason'))}"
        for item in rejected
    ]
    return "\n".join(lines) + "\n"


def write_summary(previous_dir: Path, baseline_dir: Path) -> Path:
    path = baseline_dir / SUMMARY_NAME
    path.write_text(
        summary_markdown(read_sharded_baseline(previous_dir), read_sharded_baseline(baseline_dir)),
        encoding="utf-8",
        newline="\n",
    )
    return path


def reproduce_entries(manifest: dict[str, Any], runs_root: Path) -> list[dict[str, Any]]:
    entries = []
    for group in ("runs", "rejected_runs"):
        records = manifest.get(group)
        if not isinstance(records, list):
            raise BaselineError(f"baseline manifest {group} must be a list")
        for run in records:
            if not isinstance(run, dict):
                raise BaselineError(f"baseline manifest {group} must hold objects")
            entry = {key: run.get(key) for key in ("run_id", "pr", "sha", "artifact_id")}
            for key in ("run_id", "pr", "artifact_id"):
                if _count(entry[key]) <= 0:
                    raise BaselineError("baseline manifest run records must carry positive ids")
            if not isinstance(entry["sha"], str) or not SHA_PATTERN.fullmatch(entry["sha"]):
                raise BaselineError("baseline manifest run records must carry a full lowercase commit sha")
            entries.append({**entry, "dir": str(runs_root / REFRESH_RUN_DIR.format(run_id=entry["run_id"]))})
    if not entries:
        raise BaselineError("the baseline manifest names no source runs")
    return entries


def github_api(path: str) -> Any:
    try:
        completed = subprocess.run(
            ["gh", "api", path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=GITHUB_API_TIMEOUT_SECONDS,
        )
        return json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise BaselineError("a GitHub API request failed") from exc


def github_artifact_zip(path: str) -> bytes:
    try:
        return subprocess.run(
            ["gh", "api", path], capture_output=True, check=True, timeout=GITHUB_ARTIFACT_TIMEOUT_SECONDS
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise BaselineError("a GitHub artifact download failed") from exc


def _fetch(api: Api, path: str) -> dict[str, Any] | None:
    try:
        payload = api(path)
    except BaselineError:
        return None
    return payload if isinstance(payload, dict) else None


def _utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    try:
        return datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError:
        return None


def _same_repo(record: object, repo: str) -> bool:
    name = record.get("full_name") if isinstance(record, dict) else None
    return isinstance(name, str) and name.lower() == repo.lower()


def _run_codes(run: dict[str, Any], entry: dict[str, Any], repo: str, generated_at: datetime) -> list[str]:
    codes: list[str] = []
    if run.get("id") != entry["run_id"]:
        codes.append("run-id")
    if str(run.get("path", "")).split("@", 1)[0] != CI_WORKFLOW_PATH:
        codes.append("run-workflow")
    if run.get("event") != "pull_request":
        codes.append("run-event")
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        codes.append("run-conclusion")
    if run.get("head_sha") != entry["sha"]:
        codes.append("run-sha")
    if not _same_repo(run.get("head_repository"), repo):
        codes.append("run-fork")
    created = _utc(run.get("created_at"))
    if created is None:
        codes.append("run-created")
    elif generated_at < created:
        codes.append("generated-before-run")
    elif generated_at - created > GENERATED_AT_WINDOW:
        codes.append("generated-too-late")
    return codes


def _artifact_codes(artifact: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    codes: list[str] = []
    if artifact.get("name") != f"fast-junit-{entry['pr']}-{entry['sha']}":
        codes.append("artifact-name")
    origin = artifact.get("workflow_run")
    if not isinstance(origin, dict) or origin.get("id") != entry["run_id"]:
        codes.append("artifact-run")
    elif origin.get("head_sha") != entry["sha"]:
        codes.append("artifact-sha")
    return codes


def _pull_codes(pull: dict[str, Any], entry: dict[str, Any], repo: str, run_created: datetime | None) -> list[str]:
    codes: list[str] = []
    if pull.get("merged") is not True:
        codes.append("pr-not-merged")
    head = pull.get("head")
    if not isinstance(head, dict) or head.get("sha") != entry["sha"]:
        codes.append("pr-head")
    elif not _same_repo(head.get("repo"), repo):
        codes.append("pr-fork")
    base = pull.get("base")
    if not isinstance(base, dict) or base.get("ref") != BASELINE_BRANCH or not _same_repo(base.get("repo"), repo):
        codes.append("pr-base")
    merged_at = _utc(pull.get("merged_at"))
    if merged_at is None:
        codes.append("pr-merged-at")
    elif run_created is not None and run_created > merged_at:
        codes.append("run-after-merge")
    return codes


def provenance_codes(entry: dict[str, Any], repo: str, api: Api, generated_at: datetime) -> list[str]:
    codes: list[str] = []
    run = _fetch(api, f"repos/{repo}/actions/runs/{entry['run_id']}")
    codes += ["run-unavailable"] if run is None else _run_codes(run, entry, repo, generated_at)
    artifact = _fetch(api, f"repos/{repo}/actions/artifacts/{entry['artifact_id']}")
    codes += ["artifact-unavailable"] if artifact is None else _artifact_codes(artifact, entry)
    pull = _fetch(api, f"repos/{repo}/pulls/{entry['pr']}")
    created = _utc(run.get("created_at")) if run is not None else None
    codes += ["pr-unavailable"] if pull is None else _pull_codes(pull, entry, repo, created)
    return codes


def source_run_problems(entries: list[dict[str, Any]], repo: str, api: Api, generated_at: datetime) -> list[str]:
    problems: list[str] = []
    if len(entries) > MAX_SOURCE_RUNS:
        problems.append(f"source runs: more than {MAX_SOURCE_RUNS}")
    if len(entries) < MIN_SOURCE_RUNS:
        problems.append(f"source runs: fewer than {MIN_SOURCE_RUNS}")
    for key, label in (("run_id", "run"), ("pr", "pr"), ("artifact_id", "artifact")):
        counts = Counter(entry[key] for entry in entries)
        problems += [
            f"source runs: {label} {value} appears more than once" for value, n in sorted(counts.items()) if n > 1
        ]
    if problems:
        return problems
    for entry in entries:
        problems += [f"run {entry['run_id']}: {code}" for code in provenance_codes(entry, repo, api, generated_at)]
    return problems


def extract_artifact(archive: bytes, destination: Path) -> None:
    try:
        bundle = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise SourceRunError("artifact-unreadable", "the artifact is not a zip archive") from exc
    with bundle:
        infos = bundle.infolist()
        names = [info.filename for info in infos]
        if len(set(names)) != len(names) or any(name not in ARTIFACT_MEMBERS for name in names):
            raise SourceRunError("artifact-members", "the artifact holds a member outside the allowed set")
        for info in infos:
            if info.is_dir() or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG):
                raise SourceRunError("artifact-members", "the artifact holds a member that is not a regular file")
        if sum(info.file_size for info in infos) > ARTIFACT_MAX_BYTES:
            raise SourceRunError("artifact-members", "the artifact is larger than the limit")
        destination.mkdir(parents=True)
        for info in infos:
            try:
                with bundle.open(info) as member:
                    data = member.read(info.file_size + 1)
            except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                raise SourceRunError("artifact-unreadable", "the artifact could not be read") from exc
            if len(data) != info.file_size:
                raise SourceRunError("artifact-members", "an artifact member does not match its declared size")
            (destination / info.filename).write_bytes(data)


def _git(directory: Path, *args: str) -> bytes:
    try:
        return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise BaselineError("a git command failed while reading the committed baseline") from exc


def committed_tree(baseline_dir: Path, rev: str) -> dict[str, tuple[str, str]]:
    listing = _git(baseline_dir, "ls-tree", "-r", "-z", rev, "--", ".").decode("utf-8", errors="surrogateescape")
    tree: dict[str, tuple[str, str]] = {}
    for record in listing.split("\0"):
        if not record:
            continue
        meta, _, name = record.partition("\t")
        mode, _kind, blob = meta.split(" ")
        tree[name] = (mode, blob)
    return tree


def tree_differences(baseline_dir: Path, tree: dict[str, tuple[str, str]], generated: dict[str, bytes]) -> list[str]:
    quoted = {name: json.dumps(name) for name in {*tree, *generated}}
    problems = [f"extra file {quoted[name]}" for name in sorted(tree.keys() - generated.keys())]
    problems += [f"missing file {quoted[name]}" for name in sorted(generated.keys() - tree.keys())]
    for name in sorted(tree.keys() & generated.keys()):
        mode, blob = tree[name]
        if mode != COMMITTED_FILE_MODE:
            problems.append(f"file mode {mode} on {quoted[name]}")
        elif _git(baseline_dir, "cat-file", "blob", blob) != generated[name]:
            problems.append(f"changed bytes in {quoted[name]}")
    return problems


def manifest_header_problems(manifest: dict[str, Any], not_after: datetime) -> list[str]:
    generated_at = _utc(manifest.get("generated_at"))
    if generated_at is None:
        return ["manifest: generated_at is not a UTC timestamp"]
    if generated_at > not_after:
        return ["manifest: generated_at is after the pull request event"]
    missing = [key for key in ("calibration_exponent", "speed_model") if key not in manifest]
    return [f"manifest: {' and '.join(missing)} required"] if missing else []


def reproduce_problems(
    baseline_dir: Path,
    previous_dir: Path,
    workdir: Path,
    *,
    rev: str,
    repo: str,
    api: Api,
    fetch: Fetch,
    collected_ids: set[str],
    ceiling_path: Path,
    not_after: datetime,
) -> list[str]:
    tree = committed_tree(baseline_dir, rev)
    if "manifest.json" not in tree:
        return ["the committed baseline has no manifest.json"]
    try:
        manifest = json.loads(_git(baseline_dir, "cat-file", "blob", tree["manifest.json"][1]))
    except ValueError as exc:
        raise BaselineError("the committed baseline manifest is not valid JSON") from exc
    if not isinstance(manifest, dict):
        raise BaselineError("the committed baseline manifest must be an object")
    header = manifest_header_problems(manifest, not_after)
    if header:
        return header
    generated_at = _utc(manifest["generated_at"])
    resolved = workdir.resolve()
    if resolved == Path.cwd().resolve() or Path.cwd().resolve() in resolved.parents:
        raise BaselineError("the working directory must lie outside the current directory")
    if workdir.exists() and any(workdir.iterdir()):
        raise BaselineError("the working directory must be empty")
    entries = reproduce_entries(manifest, workdir)
    problems = source_run_problems(entries, repo, api, generated_at)
    if problems:
        return problems
    for entry in entries:
        try:
            extract_artifact(fetch(f"repos/{repo}/actions/artifacts/{entry['artifact_id']}/zip"), Path(entry["dir"]))
        except SourceRunError as exc:
            problems.append(f"run {entry['run_id']}: {exc.code}")
        except BaselineError:
            problems.append(f"run {entry['run_id']}: artifact-download")
    if problems:
        return problems
    scratch_dir = workdir / "reproduced"
    rebuilt, _rejected = build_baseline(entries, manifest["generated_at"])
    exponent_problems = calibration_exponent_problems(manifest, rebuilt)
    if exponent_problems:
        return exponent_problems
    state_problems = ceiling_state_problems(manifest.get("ceiling_state"), baseline_tests_map(rebuilt))
    if state_problems:
        return state_problems
    recomputed = ceiling_state(ceiling_report(rebuilt, collected_ids, ceiling_path), manifest["ceiling_state"]["issue"])
    rebuilt["ceiling_state"] = manifest["ceiling_state"]
    write_sharded_baseline(scratch_dir, rebuilt)
    write_summary(previous_dir, scratch_dir)
    generated = {
        path.relative_to(scratch_dir).as_posix(): path.read_bytes()
        for path in sorted(scratch_dir.rglob("*"))
        if path.is_file()
    }
    problems = tree_differences(baseline_dir, tree, generated)
    if len(rebuilt["runs"]) < MIN_SOURCE_RUNS:
        problems.append(f"source runs: fewer than {MIN_SOURCE_RUNS} usable")
    report = check_baseline(rebuilt, entries, collected_ids)
    if not report["sum_within_tolerance"]:
        problems.append("gate check: the baseline sum is outside tolerance of the source runs")
    if not report["coverage_within_minimum"]:
        problems.append("gate check: coverage of the collected fast tier is below the minimum")
    problems += ceiling_state_differences(
        manifest["ceiling_state"], recomputed, check_total=bool(report["coverage_within_minimum"])
    )
    return problems


def _speed_model_difference(recorded: dict[str, Any], refit: dict[str, Any]) -> str | None:
    if recorded["anchor"] != refit["anchor"] or recorded["anchor_kind"] != refit["anchor_kind"]:
        return f"anchor {recorded['anchor']!r} differs from {refit['anchor']!r}"
    intercept, expected = recorded["calibration_intercept"], refit["calibration_intercept"]
    if abs(intercept - expected) > SPEED_MODEL_TOLERANCE:
        return f"calibration_intercept {intercept} differs from {expected}"
    if set(recorded["factors"]) != set(refit["factors"]):
        return "model set differs"
    for name, entry in refit["factors"].items():
        found = recorded["factors"][name]
        if abs(float(found["factor"]) - entry["factor"]) > SPEED_MODEL_TOLERANCE or found.get("runs") != entry["runs"]:
            return f"factor for {name!r} differs from {entry['factor']} over {entry['runs']} runs"
    return None


def calibration_exponent_problems(manifest: dict[str, Any], rebuilt: dict[str, Any]) -> list[str]:
    try:
        recorded = baseline_exponent(manifest)
        recorded_model = baseline_speed_model(manifest)
    except BaselineError as exc:
        return [f"manifest: {exc}"]
    refit = baseline_exponent(rebuilt)
    if abs(recorded - refit) > CALIBRATION_EXPONENT_TOLERANCE:
        return [f"manifest: calibration_exponent {recorded} differs from {refit} refit from the source runs"]
    refit_model = baseline_speed_model(rebuilt)
    if (recorded_model is None) != (refit_model is None):
        return ["manifest: speed_model presence differs from the source runs"]
    if recorded_model is not None and refit_model is not None:
        difference = _speed_model_difference(recorded_model, refit_model)
        if difference is not None:
            return [f"manifest: speed_model {difference} refit from the source runs"]
    return []


def check_baseline(baseline: dict[str, Any], entries: list[dict[str, Any]], collected_ids: set[str]) -> dict[str, Any]:
    baseline_tests = baseline_tests_map(baseline)
    baseline_sum = float(sum(baseline_tests.values()))
    totals = run_sums(baseline, entries)
    if not totals:
        raise BaselineError("gate check found no usable source runs")
    median_sum = float(statistics.median(totals))
    sum_ratio = baseline_sum / median_sum if median_sum > 0 else None
    covered = len(set(baseline_tests) & collected_ids)
    coverage = covered / len(collected_ids) if collected_ids else None
    return {
        "baseline_sum_seconds": baseline_sum,
        "median_run_sum_seconds": median_sum,
        "sum_ratio": sum_ratio,
        "sum_within_tolerance": sum_ratio is not None and abs(sum_ratio - 1) <= GATE_SUM_TOLERANCE,
        "baseline_test_count": len(baseline_tests),
        "collected_test_count": len(collected_ids),
        "covered_test_count": covered,
        "coverage": coverage,
        "coverage_within_minimum": coverage is not None and coverage >= GATE_COVERAGE_MINIMUM,
        "source_run_count": len(totals),
    }


def read_medium_recorded(path: Path) -> dict[str, float]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("tests")
    if not isinstance(records, dict):
        raise BaselineError("medium durations file tests must be an object")
    recorded: dict[str, float] = {}
    for nodeid, record in records.items():
        value = record.get("p95_seconds") if isinstance(record, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        amount = float(value)
        if math.isfinite(amount) and amount >= 0:
            recorded[nodeid] = amount
    if not recorded:
        raise BaselineError("medium durations file has no usable records")
    return recorded


def read_shard_measured(paths: list[Path]) -> dict[str, dict[str, float]]:
    measured: dict[str, dict[str, float]] = {}
    for index, path in enumerate(paths):
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as exc:
            raise BaselineError(f"missing or unreadable shard junit {path}: {exc}") from exc
        shard = f"shard {index}"
        shard_tests: dict[str, float] = {}
        for testcase in root.iter("testcase"):
            raw_time = testcase.get("time")
            if raw_time is None:
                continue
            try:
                duration = float(raw_time)
            except ValueError as exc:
                raise BaselineError(f"invalid junit time {raw_time!r} in {path}") from exc
            if not math.isfinite(duration) or duration < 0:
                raise BaselineError(f"invalid junit time {raw_time!r} in {path}")
            nodeid = _junit_nodeid(testcase)
            if nodeid is None:
                continue
            shard_tests[nodeid] = shard_tests.get(nodeid, 0.0) + duration
        measured[shard] = shard_tests
    return measured


def _max_to_mean(totals: list[float]) -> float | None:
    mean = sum(totals) / len(totals) if totals else 0.0
    return max(totals) / mean if mean > 0 else None


def projected_max_to_mean(
    durations_path: Path, collected: set[str], measured: dict[str, dict[str, float]]
) -> float | None:
    durations = load_durations(durations_path)
    seconds: dict[str, float] = {}
    for shard_tests in measured.values():
        for nodeid, amount in shard_tests.items():
            seconds[nodeid] = seconds.get(nodeid, 0.0) + amount
    ordered = sorted(collected)
    totals = [
        sum(seconds.get(nodeid, 0.0) for nodeid in partition_node_ids(ordered, index, MEDIUM_SHARD_COUNT, durations))
        for index in range(MEDIUM_SHARD_COUNT)
    ]
    return _max_to_mean(totals)


def medium_drift_report(recorded: dict[str, float], measured: dict[str, dict[str, float]]) -> dict[str, Any]:
    shards: list[dict[str, Any]] = []
    all_ratios: list[float] = []
    for shard in sorted(measured):
        shard_tests = measured[shard]
        matched = {nodeid: shard_tests[nodeid] for nodeid in shard_tests if nodeid in recorded}
        ratios = [amount / recorded[nodeid] for nodeid, amount in matched.items() if recorded[nodeid] > 0]
        measured_sum = float(sum(matched.values()))
        recorded_sum = float(sum(recorded[nodeid] for nodeid in matched))
        shard_skew = measured_sum / recorded_sum - 1 if recorded_sum > 0 else None
        all_ratios.extend(ratios)
        shards.append(
            {
                "shard": shard,
                "measured_test_count": len(shard_tests),
                "matched_test_count": len(matched),
                "measured_sum_seconds": measured_sum,
                "recorded_sum_seconds": recorded_sum,
                "sum_skew": shard_skew,
                "measured_total_seconds": float(sum(shard_tests.values())),
            }
        )
    overall_skew = float(statistics.median(all_ratios)) - 1 if all_ratios else None
    recommends = overall_skew is not None and abs(overall_skew) > MEDIUM_SKEW_THRESHOLD
    recommends = recommends or any(
        shard["sum_skew"] is not None and abs(float(shard["sum_skew"])) > MEDIUM_SKEW_THRESHOLD for shard in shards
    )
    measured_ids = {nodeid for shard_tests in measured.values() for nodeid in shard_tests}
    unrecorded_seconds = sum(
        amount for shard_tests in measured.values() for nodeid, amount in shard_tests.items() if nodeid not in recorded
    )
    measured_total = sum(len(shard_tests) for shard_tests in measured.values())
    return {
        "matched_test_count": len(all_ratios),
        "overall_measured_test_count": measured_total,
        "overall_median_ratio_skew": overall_skew,
        "recommends_refresh": recommends,
        "skew_threshold": MEDIUM_SKEW_THRESHOLD,
        "stale_ids": sorted(set(recorded) - measured_ids),
        "unrecorded_test_count": len(measured_ids - set(recorded)),
        "unrecorded_measured_seconds": float(unrecorded_seconds),
        "max_to_mean_shard_seconds": _max_to_mean([float(shard["measured_total_seconds"]) for shard in shards]),
        "shards": shards,
    }


def build_medium_durations(runs: list[dict[str, dict[str, float]]], generated_at: str, source: str) -> dict[str, Any]:
    samples: dict[str, list[float]] = {}
    for index, run in enumerate(runs):
        if not any(run.values()):
            raise BaselineError(f"run {index} has no usable testcase samples in medium shard junit")
        for shard_tests in run.values():
            for nodeid, amount in shard_tests.items():
                samples.setdefault(nodeid, []).append(amount)
    if not samples:
        raise BaselineError("no usable testcase samples in medium shard junit")
    p95 = {nodeid: round(_percentile(values, 95), 5) for nodeid, values in samples.items()}
    return {
        "schema_version": 1,
        "generated_at": generated_at,
        "source": source,
        "default_seconds": round(float(statistics.median(p95.values())), 5),
        "tests": {nodeid: {"p95_seconds": p95[nodeid]} for nodeid in sorted(p95)},
    }


def _moved_enough(old: float, new: float) -> bool:
    delta = round(abs(new - old), 9)
    return delta >= MEDIUM_MIN_DELTA_SECONDS and delta >= round(old * MEDIUM_MIN_RELATIVE_DELTA, 9)


def apply_medium_hysteresis(previous: dict[str, Any] | None, fresh: dict[str, Any]) -> dict[str, Any]:
    records = previous.get("tests") if isinstance(previous, dict) else None
    if not isinstance(records, dict):
        return fresh
    tests: dict[str, Any] = {}
    for nodeid, record in fresh["tests"].items():
        old_record = records.get(nodeid)
        old = old_record.get("p95_seconds") if isinstance(old_record, dict) else None
        usable = not isinstance(old, bool) and isinstance(old, (int, float)) and math.isfinite(old) and old >= 0
        if usable and not _moved_enough(float(old), record["p95_seconds"]):
            tests[nodeid] = {"p95_seconds": old}
        else:
            tests[nodeid] = record
    default = fresh["default_seconds"]
    old_default = previous.get("default_seconds")
    if (
        not isinstance(old_default, bool)
        and isinstance(old_default, (int, float))
        and math.isfinite(old_default)
        and old_default > 0
        and round(abs(default - old_default), 9) < round(old_default * MEDIUM_MIN_RELATIVE_DELTA, 9)
    ):
        default = old_default
    return {**fresh, "default_seconds": default, "tests": tests}


def render_medium_durations(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2) + "\n"


def read_previous_medium(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def read_collected_ids(path: Path) -> set[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise BaselineError(f"missing or unreadable collected node ids {path}: {exc}") from exc
    return {line.strip() for line in lines if line.strip()}


def medium_refresh_command(args: argparse.Namespace) -> int:
    runs = [read_shard_measured(sorted(Path(run_dir).glob("*/shard-*-junit.xml"))) for run_dir in args.run_dir]
    if args.collected:
        collected = read_collected_ids(Path(args.collected))
        runs = [
            {
                shard: {nodeid: amount for nodeid, amount in tests.items() if nodeid in collected}
                for shard, tests in run.items()
            }
            for run in runs
        ]
        if not any(any(run.values()) for run in runs):
            raise BaselineError("no measured test is listed in the collected node ids")
    generated_at = args.generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    output = Path(args.output)
    previous = read_previous_medium(output)
    payload = apply_medium_hysteresis(previous, build_medium_durations(runs, generated_at, args.source))
    if (
        previous is not None
        and previous.get("tests") == payload["tests"]
        and previous.get("default_seconds") == payload["default_seconds"]
    ):
        return 0
    output.write_text(render_medium_durations(payload), encoding="utf-8")
    return 0


def drift_markdown(report: dict[str, Any]) -> str:
    lines = [
        "### Medium-shard drift",
        "",
        f"Matched tests: {report['matched_test_count']} of {report['overall_measured_test_count']} measured",
        f"Overall median-ratio skew: {report['overall_median_ratio_skew']}",
        f"Refresh recommended: {report['recommends_refresh']}",
        f"Unrecorded measured tests: {report['unrecorded_test_count']} "
        f"({report['unrecorded_measured_seconds']:.2f} s measured)",
        f"Busiest shard measured time / average: {_format_ratio(report['max_to_mean_shard_seconds'])}",
    ]
    if "projected_max_to_mean_shard_seconds" in report:
        lines.append(
            "Busiest shard / average if repartitioned with the refreshed durations: "
            f"{_format_ratio(report['projected_max_to_mean_shard_seconds'])}"
        )
    stale = report["stale_ids"]
    lines += ["", f"Stale recorded ids (recorded, not measured): {len(stale)}"]
    if stale:
        lines += ["", *(f"- `{nodeid}`" for nodeid in stale[:MEDIUM_STALE_LIST_LIMIT])]
        if len(stale) > MEDIUM_STALE_LIST_LIMIT:
            lines.append(f"- ... and {len(stale) - MEDIUM_STALE_LIST_LIMIT} more")
    lines += [
        "",
        "| shard | measured tests | matched | measured sum (s) | recorded sum (s) | skew |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for shard in report["shards"]:
        lines.append(
            f"| {shard['shard']} | {shard['measured_test_count']} | {shard['matched_test_count']} | "
            f"{shard['measured_sum_seconds']:.2f} | {shard['recorded_sum_seconds']:.2f} | {shard['sum_skew']} |"
        )
    return "\n".join(lines) + "\n"


def _read_json_object(path: Path, what: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(f"missing or unreadable {what} {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BaselineError(f"{what} {path} is not a JSON object")
    return payload


def read_base_fast_ids(path: Path) -> set[str]:
    items = _read_json_object(path, "base marker manifest").get("items")
    if not isinstance(items, list):
        raise BaselineError(f"base marker manifest {path} has no item list")
    fast: set[str] = set()
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("markers"), list)
        ):
            raise BaselineError(f"base marker manifest {path} has a malformed item")
        markers = set(item["markers"])
        if FAST_REQUIRED_MARKER in markers and not markers & FAST_EXCLUDED_MARKERS:
            fast.add(item["id"])
    return fast


def read_head_fast_ids(path: Path) -> set[str]:
    collected = _read_json_object(path, "head ids").get("collected")
    if not isinstance(collected, list) or not all(isinstance(nodeid, str) for nodeid in collected):
        raise BaselineError(f"head ids {path} have no collected id list")
    return set(collected)


def _format_ratio(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _format_net_seconds(value: float) -> str:
    if 0 < value < 0.001:
        return "+<0.001"
    return f"{value:+.3f}"


VERIFY_RATIO_THRESHOLD = 0.30
VERIFY_DELTA_SECONDS = 360.0
VERIFY_TEST_BLOCK_SECONDS = 3.0
VERIFY_TEST_WARN_SECONDS = 1.0
FAST_REQUIRED_MARKER = "fast"
FAST_EXCLUDED_MARKERS = frozenset({"slow", "stress", "resource_heavy", "live_integration"})
VERIFY_NET_BUDGET_SECONDS = 5.0
VERIFY_NEW_TEST_ALLOWANCE_SECONDS = 0.5
VERIFY_SLOWEST_ADDED_LIMIT = 10
VERIFY_LISTED_ID_LIMIT = 20
VERIFY_MODE = "block"


def normalized_pr_samples(run_dir: Path, baseline: dict[str, object]) -> tuple[dict[str, float], float, float, str]:
    best, metadata = read_calibration_best(run_dir)
    factor, source = run_speed_factor(baseline, best, metadata.get("cpu_model"))
    samples = read_run_samples(run_dir)
    tests = {nodeid: _percentile([raw * factor for raw in values], 50) for nodeid, values in samples.items()}
    return tests, factor, best, source


def read_collection_max(run_dir: Path) -> float | None:
    try:
        payload = json.loads((run_dir / "calibration.json").read_text(encoding="utf-8"))
        value = payload["collection"]["max_seconds"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def read_parallel_probe(run_dir: Path) -> dict[str, float | None]:
    empty: dict[str, float | None] = {"best_seconds": None, "median_seconds": None}
    try:
        probe = json.loads((run_dir / "calibration.json").read_text(encoding="utf-8"))["parallel_probe"]
        values = {key: probe[key] for key in empty}
    except (OSError, ValueError, KeyError, TypeError):
        return empty
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values.values()):
        return empty
    return {key: float(value) for key, value in values.items()}


def _pair_key(nodeid: str) -> tuple[str, str] | None:
    path, separator, tail = nodeid.partition("::")
    if not separator or not tail:
        return None
    return path.rsplit("/", 1)[-1], tail


def split_added_removed(
    base_ids: set[str], head_ids: set[str], baseline_ids: set[str], measured_ids: set[str]
) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    added = sorted(head_ids - base_ids)
    removed = sorted(base_ids - head_ids - measured_ids)
    removed_by_key: dict[tuple[str, str], list[str]] = {}
    for nodeid in removed:
        key = _pair_key(nodeid)
        if key is not None and nodeid in baseline_ids:
            removed_by_key.setdefault(key, []).append(nodeid)
    pairs: list[tuple[str, str]] = []
    paired_added: set[str] = set()
    paired_removed: set[str] = set()
    for nodeid in added:
        key = _pair_key(nodeid)
        candidates = removed_by_key.get(key, []) if key is not None else []
        if candidates:
            old = candidates.pop(0)
            pairs.append((nodeid, old))
            paired_added.add(nodeid)
            paired_removed.add(old)
    return (
        [nodeid for nodeid in added if nodeid not in paired_added],
        [nodeid for nodeid in removed if nodeid not in paired_removed],
        pairs,
    )


def unmeasured_collection_skip_ids(
    pr_tests: dict[str, float], candidates: set[str], touched_paths: list[str] | None
) -> set[str]:
    if touched_paths is None or any(GLOBAL_TEST_CHANGE_PATTERN.match(path) for path in touched_paths):
        return set()
    touched = set(touched_paths)
    return {nodeid for nodeid in candidates if "::" not in nodeid and nodeid not in touched and pr_tests[nodeid] <= 0.0}


def uncollected_measured_ids(
    baseline_tests: dict[str, float],
    pr_tests: dict[str, float],
    base_ids: set[str],
    head_ids: set[str],
    touched_paths: list[str] | None = None,
) -> list[str]:
    candidates = set(pr_tests) - set(baseline_tests) - base_ids - head_ids
    return sorted(candidates - unmeasured_collection_skip_ids(pr_tests, candidates, touched_paths))


def dropped_collection_skip_ids(
    baseline_tests: dict[str, float],
    pr_tests: dict[str, float],
    base_ids: set[str],
    head_ids: set[str],
    touched_paths: list[str] | None = None,
) -> list[str]:
    candidates = set(pr_tests) - set(baseline_tests) - base_ids - head_ids
    return sorted(unmeasured_collection_skip_ids(pr_tests, candidates, touched_paths))


def read_phases(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "phases.jsonl"
    if not path.is_file():
        return None
    fixtures: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise BaselineError(f"unreadable phases.jsonl: {exc}") from exc
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise BaselineError(f"phases.jsonl line {number} is not JSON") from exc
        if not isinstance(record, dict) or record.get("kind") != "fixture":
            continue
        seconds = record.get("seconds")
        name, location, test = record.get("name"), record.get("location"), record.get("test")
        valid = (
            isinstance(name, str)
            and isinstance(location, str)
            and isinstance(test, str)
            and isinstance(seconds, (int, float))
            and not isinstance(seconds, bool)
            and math.isfinite(seconds)
            and seconds >= 0
        )
        if not valid:
            raise BaselineError(f"phases.jsonl line {number} is not a valid fixture record")
        fixtures.append({"name": name, "location": location, "test": test, "seconds": float(seconds)})
    return {"fixtures": fixtures}


def scale_phases(phases: dict[str, Any], factor: float) -> dict[str, Any]:
    return {"fixtures": [{**item, "seconds": item["seconds"] * factor} for item in phases["fixtures"]]}


def fixture_path(item: dict[str, Any]) -> str:
    return str(item["location"]).rpartition(":")[0]


def new_fixture_report(
    phases: dict[str, Any] | None,
    touched_paths: list[str] | None,
    *,
    block_seconds: float,
    warn_seconds: float,
) -> dict[str, object]:
    new: dict[tuple[str, str], dict[str, Any]] = {}
    by_test: dict[str, float] = {}
    if phases is not None and touched_paths is not None:
        touched = set(touched_paths)
        for item in phases["fixtures"]:
            path = fixture_path(item)
            if path not in touched:
                continue
            entry = new.setdefault(
                (path, item["name"]),
                {"name": item["name"], "location": item["location"], "seconds": 0.0, "max_seconds": 0.0, "runs": 0},
            )
            entry["seconds"] += item["seconds"]
            entry["max_seconds"] = max(entry["max_seconds"], item["seconds"])
            entry["runs"] += 1
            if item["test"]:
                by_test[item["test"]] = by_test.get(item["test"], 0.0) + item["seconds"]
    entries = sorted(new.values(), key=lambda entry: (-entry["max_seconds"], entry["location"], entry["name"]))
    total = float(sum(entry["seconds"] for entry in entries))
    blocking = [entry for entry in entries if entry["max_seconds"] > block_seconds]
    warning = [entry for entry in entries if warn_seconds < entry["max_seconds"] <= block_seconds]
    return {
        "fixture_phases_available": phases is not None,
        "fixture_identity_available": phases is not None and touched_paths is not None,
        "new_fixture_count": len(entries),
        "new_fixture_seconds": total,
        "new_fixture_would_block_count": len(blocking),
        "new_fixture_warn_count": len(warning),
        "new_fixtures": entries[:VERIFY_SLOWEST_ADDED_LIMIT],
        "new_fixture_seconds_by_test": by_test,
        "new_fixture_would_block": bool(blocking),
    }


def attach_fixture_report(report: dict[str, object], fixture_report: dict[str, object]) -> None:
    by_test = fixture_report.pop("new_fixture_seconds_by_test")
    report.update(fixture_report)
    for item in report["slowest_added"]:
        item["new_fixture_seconds"] = by_test.get(item["id"], 0.0)


def added_test_report(
    baseline_tests: dict[str, float],
    pr_tests: dict[str, float],
    base_ids: set[str],
    head_ids: set[str],
    *,
    block_seconds: float,
    warn_seconds: float,
    net_budget_seconds: float,
    touched_paths: list[str] | None = None,
) -> dict[str, object]:
    uncollected = uncollected_measured_ids(baseline_tests, pr_tests, base_ids, head_ids, touched_paths)
    dropped = dropped_collection_skip_ids(baseline_tests, pr_tests, base_ids, head_ids, touched_paths)
    head_ids = head_ids | set(uncollected)
    added, removed, pairs = split_added_removed(base_ids, head_ids, set(baseline_tests), set(pr_tests))
    without_junit = [nodeid for nodeid in [*added, *(new for new, _old in pairs)] if nodeid not in pr_tests]
    added_seconds = {nodeid: pr_tests.get(nodeid, 0.0) for nodeid in added}
    added_total = float(sum(added_seconds.values()))
    removed_total = float(sum(baseline_tests.get(nodeid, 0.0) for nodeid in removed))
    moved_growth = float(
        sum(
            max(0.0, pr_tests[new] - baseline_tests[old])
            for new, old in pairs
            if new in pr_tests and old in baseline_tests
        )
    )
    net = added_total - removed_total + moved_growth
    over_bucket = sorted(
        (nodeid for nodeid in added if added_seconds[nodeid] > block_seconds), key=lambda n: -added_seconds[n]
    )
    in_warn_band = sorted(
        (nodeid for nodeid in added if warn_seconds < added_seconds[nodeid] <= block_seconds),
        key=lambda n: -added_seconds[n],
    )
    slowest = sorted(added, key=lambda nodeid: (-added_seconds[nodeid], nodeid))[:VERIFY_SLOWEST_ADDED_LIMIT]
    bucket_would_block = bool(over_bucket)
    budget_would_block = net > net_budget_seconds
    return {
        "added_test_count": len(added),
        "uncollected_measured_count": len(uncollected),
        "uncollected_measured": uncollected[:VERIFY_LISTED_ID_LIMIT],
        "uncollected_measured_seconds": float(sum(pr_tests[nodeid] for nodeid in uncollected)),
        "collection_skipped_dropped_count": len(dropped),
        "collection_skipped_dropped": dropped[:VERIFY_LISTED_ID_LIMIT],
        "collection_skipped_dropped_seconds": float(sum(pr_tests[nodeid] for nodeid in dropped)),
        "removed_test_count": len(removed),
        "moved_test_count": len(pairs),
        "added_seconds": added_total,
        "removed_baseline_seconds": removed_total,
        "moved_growth_seconds": moved_growth,
        "net_added_seconds": net,
        "slowest_added": [{"id": nodeid, "seconds": added_seconds[nodeid]} for nodeid in slowest],
        "added_without_junit_count": len(without_junit),
        "added_without_junit": without_junit[:VERIFY_LISTED_ID_LIMIT],
        "bucket_block_seconds": block_seconds,
        "bucket_warn_seconds": warn_seconds,
        "bucket_would_block_count": len(over_bucket),
        "bucket_warn_count": len(in_warn_band),
        "bucket_would_block": bucket_would_block,
        "net_budget_seconds": net_budget_seconds,
        "net_budget_would_block": budget_would_block,
        "net_budget_rule_fired": budget_would_block,
        "report_only_would_block": bucket_would_block,
    }


VERIFY_TIGHT_RATIO_THRESHOLD = 0.10
VERIFY_TIGHT_DELTA_SECONDS = 150.0
SHARED_GROWTH_FLOOR_SECONDS = 0.3
SHARED_CONTROL_MIN_TESTS = 20
SHARED_GROWTH_LISTED_MODULES = 10
GLOBAL_TEST_CHANGE_PATTERN = re.compile(r"^(tests/(.+/)?conftest\.py|pyproject\.toml|pytest\.ini|uv\.lock)$")


def read_changed_paths(path: Path) -> list[str] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    changed = payload.get("changed_paths") if isinstance(payload, dict) else None
    if not isinstance(changed, list) or not all(isinstance(item, str) for item in changed):
        return None
    return changed


def read_head_deselected_ids(path: Path) -> set[str]:
    deselected = _read_json_object(path, "head ids").get("deselected")
    if not isinstance(deselected, list) or not all(isinstance(nodeid, str) for nodeid in deselected):
        return set()
    return set(deselected)


def shared_growth_report(
    baseline_tests: dict[str, float],
    pr_tests: dict[str, float],
    shared: list[str],
    touched_paths: list[str] | None,
) -> dict[str, object]:
    if touched_paths is None:
        return {
            "shared_growth_available": False,
            "shared_growth_global_trigger": False,
            "shared_growth_global_paths": [],
            "shared_growth_seconds": 0.0,
            "shared_growth_module_count": 0,
            "shared_growth_divisor": 1.0,
            "shared_growth_control_count": 0,
            "shared_growth_modules": [],
        }
    global_paths = sorted(path for path in touched_paths if GLOBAL_TEST_CHANGE_PATTERN.match(path))
    touched_modules = {path for path in touched_paths if path.endswith(".py")}
    charged = [nodeid for nodeid in shared if global_paths or nodeid.partition("::")[0] in touched_modules]
    charged_set = set(charged)
    control = [
        pr_tests[nodeid] / baseline_tests[nodeid]
        for nodeid in shared
        if nodeid not in charged_set and baseline_tests[nodeid] > 0
    ]
    divisor = float(statistics.median(control)) if len(control) >= SHARED_CONTROL_MIN_TESTS else 1.0
    if divisor <= 0:
        divisor = 1.0
    per_module: dict[str, float] = {}
    for nodeid in charged:
        module = nodeid.partition("::")[0]
        per_module[module] = per_module.get(module, 0.0) + pr_tests[nodeid] / divisor - baseline_tests[nodeid]
    over_floor = {module: growth for module, growth in per_module.items() if growth > SHARED_GROWTH_FLOOR_SECONDS}
    ranked = sorted(over_floor.items(), key=lambda item: (-item[1], item[0]))
    return {
        "shared_growth_available": True,
        "shared_growth_global_trigger": bool(global_paths),
        "shared_growth_global_paths": global_paths[:VERIFY_LISTED_ID_LIMIT],
        "shared_growth_seconds": float(sum(over_floor.values())),
        "shared_growth_module_count": len(over_floor),
        "shared_growth_divisor": divisor,
        "shared_growth_control_count": len(control),
        "shared_growth_modules": [
            {"module": module, "seconds": growth} for module, growth in ranked[:SHARED_GROWTH_LISTED_MODULES]
        ],
    }


def marker_escape_report(
    baseline_tests: dict[str, float],
    removed: list[str],
    head_deselected: set[str] | None,
    net_added: float,
    net_budget_seconds: float,
) -> dict[str, object]:
    refused = sorted(nodeid for nodeid in removed if nodeid in (head_deselected or set()))
    unpriced = [nodeid for nodeid in refused if nodeid not in baseline_tests]
    refused_seconds = float(sum(baseline_tests.get(nodeid, 0.0) for nodeid in refused))
    strict_net = net_added + refused_seconds
    return {
        "marker_credit_refused_count": len(refused),
        "marker_credit_refused_seconds": refused_seconds,
        "marker_credit_refused_unpriced_count": len(unpriced),
        "marker_credit_refused_unpriced": unpriced[:VERIFY_LISTED_ID_LIMIT],
        "marker_credit_refused": refused[:VERIFY_LISTED_ID_LIMIT],
        "net_added_without_marker_credit_seconds": strict_net,
        "marker_escape_would_block": bool(refused)
        and strict_net > net_budget_seconds
        and net_added <= net_budget_seconds,
    }


def verify_durations(
    baseline_tests: dict[str, float],
    pr_tests: dict[str, float],
    *,
    base_ids: set[str],
    head_ids: set[str],
    ratio_threshold: float = VERIFY_RATIO_THRESHOLD,
    delta_seconds: float = VERIFY_DELTA_SECONDS,
    bucket_block_seconds: float = VERIFY_TEST_BLOCK_SECONDS,
    bucket_warn_seconds: float = VERIFY_TEST_WARN_SECONDS,
    net_budget_seconds: float = VERIFY_NET_BUDGET_SECONDS,
    new_test_allowance: float = VERIFY_NEW_TEST_ALLOWANCE_SECONDS,
    ceiling_seconds: float | None = None,
    touched_paths: list[str] | None = None,
    head_deselected: set[str] | None = None,
) -> dict[str, object]:
    charged_head_ids = head_ids | set(
        uncollected_measured_ids(baseline_tests, pr_tests, base_ids, head_ids, touched_paths)
    )
    added, removed, pairs = split_added_removed(base_ids, charged_head_ids, set(baseline_tests), set(pr_tests))
    attributed = set(added) | {new for new, _old in pairs}
    shared = sorted((set(baseline_tests) & set(pr_tests)) - attributed)
    moved_pairs = [(new, old) for new, old in pairs if new in pr_tests and old in baseline_tests]
    missing_ids = sorted(set(baseline_tests) - set(pr_tests))
    baseline_sum = float(sum(baseline_tests[nodeid] for nodeid in shared)) + float(
        sum(baseline_tests[old] for _new, old in moved_pairs)
    )
    pr_sum = float(sum(pr_tests[nodeid] for nodeid in shared)) + float(sum(pr_tests[new] for new, _old in moved_pairs))
    new_excess = float(sum(max(0.0, pr_tests.get(nodeid, 0.0) - new_test_allowance) for nodeid in added))
    merged_since_refresh = sorted((set(pr_tests) & base_ids) - set(baseline_tests))
    merged_excess = float(sum(max(0.0, pr_tests[nodeid] - new_test_allowance) for nodeid in merged_since_refresh))
    growth_report = shared_growth_report(baseline_tests, pr_tests, shared, touched_paths)
    ratio_divisor = float(growth_report["shared_growth_divisor"])
    effective_sum = pr_sum + new_excess + merged_excess
    control_effective_sum = effective_sum / ratio_divisor
    control_delta = control_effective_sum - baseline_sum
    control_ratio = control_effective_sum / baseline_sum if baseline_sum > 0 else None
    delta = effective_sum - baseline_sum
    ratio = effective_sum / baseline_sum if baseline_sum > 0 else None
    per_test = [pr_tests[nodeid] / baseline_tests[nodeid] for nodeid in shared if baseline_tests[nodeid] > 0] + [
        pr_tests[new] / baseline_tests[old] for new, old in moved_pairs if baseline_tests[old] > 0
    ]
    median_ratio = float(statistics.median(per_test)) if per_test else None
    coverage = len(set(baseline_tests) & set(pr_tests)) / len(baseline_tests) if baseline_tests else None
    slower = ratio is not None and ratio > 1 + ratio_threshold and delta > delta_seconds
    tight_would_block = (
        ratio is not None and ratio > 1 + VERIFY_TIGHT_RATIO_THRESHOLD and delta > VERIFY_TIGHT_DELTA_SECONDS
    )
    tight_control_would_block = (
        control_ratio is not None
        and control_ratio > 1 + VERIFY_TIGHT_RATIO_THRESHOLD
        and control_delta > VERIFY_TIGHT_DELTA_SECONDS
    )
    added_report = added_test_report(
        baseline_tests,
        pr_tests,
        base_ids,
        head_ids,
        block_seconds=bucket_block_seconds,
        warn_seconds=bucket_warn_seconds,
        net_budget_seconds=net_budget_seconds,
        touched_paths=touched_paths,
    )
    tier_baseline = float(sum(baseline_tests[nodeid] for nodeid in base_ids if nodeid in baseline_tests))
    unrecorded = sorted(base_ids - set(baseline_tests))
    tier_measured_raw = float(sum(pr_tests[nodeid] for nodeid in unrecorded if nodeid in pr_tests))
    tier_measured_divisor = median_ratio if median_ratio is not None and median_ratio > 0 else 1.0
    tier_measured = tier_measured_raw / tier_measured_divisor
    tier_unmeasured = [nodeid for nodeid in unrecorded if nodeid not in pr_tests]
    tier_total = tier_baseline + tier_measured
    over_ceiling = ceiling_seconds is not None and tier_total > ceiling_seconds
    net_added = float(added_report["net_added_seconds"])
    ceiling_blocks = ceiling_seconds is not None and net_added > 0 and tier_total + net_added > ceiling_seconds
    marker_report = marker_escape_report(baseline_tests, removed, head_deselected, net_added, net_budget_seconds)
    growth_net = net_added + float(growth_report["shared_growth_seconds"])
    junit_not_in_head = sorted(set(pr_tests) - head_ids)
    head_not_in_junit = sorted(head_ids - set(pr_tests))
    return {
        "verdict": "would-block"
        if slower or ceiling_blocks or added_report["net_budget_rule_fired"]
        else ("pass" if ratio is not None else "neutral"),
        **(
            {}
            if ratio is not None
            else {"reason": "no baseline tests with a positive summed time were present in the run"}
        ),
        "baseline_sum_seconds": baseline_sum,
        "pr_sum_seconds": pr_sum,
        "new_test_excess_seconds": new_excess,
        "merged_since_refresh_count": len(merged_since_refresh),
        "merged_since_refresh_excess_seconds": merged_excess,
        "effective_sum_seconds": effective_sum,
        "delta_seconds": delta,
        "sum_ratio": ratio,
        "median_test_ratio": median_ratio,
        "shared_test_count": len(shared),
        "baseline_test_count": len(baseline_tests),
        "missing_test_count": len(missing_ids),
        "coverage": coverage,
        "coverage_warning": coverage is not None and coverage < GATE_COVERAGE_MINIMUM,
        "ratio_threshold": ratio_threshold,
        "delta_threshold_seconds": delta_seconds,
        "ratio_rule_fired": slower,
        "tier_total_seconds": tier_total,
        "tier_baseline_seconds": tier_baseline,
        "tier_measured_seconds": tier_measured,
        "tier_measured_divisor": tier_measured_divisor,
        "tier_unmeasured_count": len(tier_unmeasured),
        "ceiling_seconds": ceiling_seconds,
        "over_ceiling": over_ceiling,
        "tier_after_seconds": tier_total + net_added,
        "ceiling_rule_fired": ceiling_blocks,
        "ratio_divisor": ratio_divisor,
        "control_sum_ratio": control_ratio,
        "control_delta_seconds": control_delta,
        "tight_ratio_control_would_block": tight_control_would_block,
        "tight_ratio_threshold": VERIFY_TIGHT_RATIO_THRESHOLD,
        "tight_delta_threshold_seconds": VERIFY_TIGHT_DELTA_SECONDS,
        "tight_ratio_would_block": tight_would_block,
        **growth_report,
        "net_added_with_shared_growth_seconds": growth_net,
        "shared_growth_would_block": growth_net > net_budget_seconds,
        **marker_report,
        "junit_not_in_head_count": len(junit_not_in_head),
        "junit_not_in_head": junit_not_in_head[:VERIFY_LISTED_ID_LIMIT],
        "head_not_in_junit_count": len(head_not_in_junit),
        "head_not_in_junit": head_not_in_junit[:VERIFY_LISTED_ID_LIMIT],
        **added_report,
    }


def read_measurement_source(run_dir: Path) -> dict[str, str | None]:
    try:
        payload = json.loads((run_dir / "calibration.json").read_text(encoding="utf-8"))
        source = payload["measured_in"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"run_id": None, "run_attempt": None}
    if not isinstance(source, dict):
        return {"run_id": None, "run_attempt": None}
    return {key: None if source.get(key) is None else str(source[key]) for key in ("run_id", "run_attempt")}


def describe_measurement(
    source: dict[str, str | None], current_run_id: str | None, current_attempt: str | None
) -> dict[str, object]:
    measured_attempt = source["run_attempt"]
    measured_run = source["run_id"]
    reused = (
        measured_attempt is not None
        and current_attempt is not None
        and (measured_attempt != current_attempt or (measured_run is not None and measured_run != current_run_id))
    )
    return {
        "measured_run_id": measured_run,
        "measured_run_attempt": measured_attempt,
        "verifying_run_attempt": current_attempt,
        "timings_reused": reused,
    }


def measurement_note(report: dict[str, object]) -> str | None:
    measured_attempt = report.get("measured_run_attempt")
    if measured_attempt is None:
        return None
    where = f"attempt {measured_attempt} of run {report.get('measured_run_id')}"
    if report.get("timings_reused"):
        return (
            f"These timings were measured by {where}; this is attempt {report.get('verifying_run_attempt')}, which "
            "re-read them without running any test. Re-running only this job or the failed jobs cannot change the "
            "numbers; a full workflow re-run (`gh run rerun <run-id>` without `--failed`) re-measures."
        )
    return f"Timings were measured in this attempt ({where})."


def _positive_number(payload: dict[str, object], key: str, path: Path) -> float:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BaselineError(f"ceiling file {path} must contain a numeric {key}")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise BaselineError(f"ceiling file {path} must contain a finite positive {key}")
    return number


def _text(payload: dict[str, object], key: str, path: Path) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BaselineError(f"ceiling file {path} must contain a non-empty {key}")
    return value


def read_ceiling(path: Path) -> Ceiling:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(f"missing or unreadable ceiling file {path}: {exc}") from exc
    schema = payload.get("schema") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or schema != CEILING_SCHEMA or isinstance(schema, bool):
        raise BaselineError(f"ceiling file {path} must be an object with schema {CEILING_SCHEMA}")
    if set(payload) != CEILING_KEYS:
        raise BaselineError(f"ceiling file {path} must hold exactly {', '.join(sorted(CEILING_KEYS))}")
    seconds = _positive_number(payload, "ceiling_seconds", path)
    baseline_sum = _positive_number(payload, "baseline_sum_seconds", path)
    headroom = _positive_number(payload, "headroom", path)
    if headroom != CEILING_HEADROOM:
        raise BaselineError(f"ceiling file {path} headroom must be {CEILING_HEADROOM}")
    for key in ("rule", "reason"):
        _text(payload, key, path)
    anchor = _text(payload, "anchor", path)
    if _text(payload, "units", path) != f"anchor model {anchor}":
        raise BaselineError(f"ceiling file {path} units must read 'anchor model {anchor}'")
    for key in ("reallocation_merge_sha", "baseline_commit"):
        if not SHA_PATTERN.fullmatch(_text(payload, key, path)):
            raise BaselineError(f"ceiling file {path} {key} must be a full commit sha")
    run_ids = payload["source_run_ids"]
    if (
        not isinstance(run_ids, list)
        or any(isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0 for run_id in run_ids)
        or run_ids != sorted(set(run_ids))
    ):
        raise BaselineError(f"ceiling file {path} source_run_ids must be a sorted list of unique run ids")
    if len(run_ids) < MIN_SOURCE_RUNS:
        raise BaselineError(f"ceiling file {path} needs at least {MIN_SOURCE_RUNS} source runs")
    if seconds != math.ceil(round(baseline_sum * (1 + CEILING_HEADROOM), 6)):
        raise BaselineError(
            f"ceiling file {path} ceiling_seconds is not baseline_sum_seconds plus headroom, rounded up"
        )
    return Ceiling(seconds, anchor)


def baseline_reference(baseline: dict[str, object]) -> float:
    reference = baseline.get("reference_calibration_best_seconds")
    if isinstance(reference, bool) or not isinstance(reference, (int, float)) or reference <= 0:
        raise BaselineError("baseline has no usable reference_calibration_best_seconds")
    return float(reference)


def baseline_ceiling_seconds(path: Path, baseline: dict[str, object]) -> float:
    ceiling = read_ceiling(path)
    model = baseline_speed_model(baseline)
    if model is None:
        raise BaselineError("the baseline has no speed_model, so it is not in the ceiling's anchor-model units")
    if model["anchor_kind"] != "model" or model["anchor"] != ceiling.anchor:
        raise BaselineError(
            f"the baseline is anchored on {model['anchor_kind']} {model['anchor']!r} but the ceiling is in "
            f"anchor model {ceiling.anchor!r} units"
        )
    return ceiling.seconds


def verify_run(
    baseline_dir: Path,
    run_dir: Path,
    base_manifest_path: Path,
    head_ids_path: Path,
    ceiling_path: Path,
    path_decision_path: Path | None = None,
) -> dict[str, object]:
    try:
        baseline = read_sharded_baseline(baseline_dir)
        baseline_tests = baseline_tests_map(baseline)
    except BaselineError as exc:
        return {"verdict": "rejected", "reason": f"no usable committed baseline: {exc}"}
    try:
        ceiling = baseline_ceiling_seconds(ceiling_path, baseline)
    except BaselineError as exc:
        return {"verdict": "rejected", "reason": f"no usable fast-duration ceiling: {exc}"}
    try:
        base_ids = read_base_fast_ids(base_manifest_path)
        head_ids = read_head_fast_ids(head_ids_path)
    except BaselineError as exc:
        return {"verdict": "rejected", "reason": f"no usable base and head fast-tier ids: {exc}"}
    if not base_ids or not head_ids:
        return {"verdict": "rejected", "reason": "the base or head fast-tier id list is empty"}
    try:
        pr_tests, factor, best, speed_source = normalized_pr_samples(run_dir, baseline)
    except BaselineError as exc:
        return {"verdict": "rejected", "reason": str(exc)}
    phases_problem = None
    try:
        phases = read_phases(run_dir)
    except BaselineError as exc:
        phases, phases_problem = None, str(exc)
    ceiling_state = baseline.get("ceiling_state")
    tier_over = isinstance(ceiling_state, dict) and ceiling_state.get("over") is True
    report = verify_durations(
        baseline_tests,
        pr_tests,
        base_ids=base_ids,
        head_ids=head_ids,
        net_budget_seconds=0.0 if tier_over else VERIFY_NET_BUDGET_SECONDS,
        ceiling_seconds=ceiling,
        touched_paths=None if path_decision_path is None else read_changed_paths(path_decision_path),
        head_deselected=read_head_deselected_ids(head_ids_path),
    )
    report["fixture_phases_problem"] = phases_problem
    fixture_report = new_fixture_report(
        None if phases is None else scale_phases(phases, factor),
        None if path_decision_path is None else read_changed_paths(path_decision_path),
        block_seconds=VERIFY_TEST_BLOCK_SECONDS,
        warn_seconds=VERIFY_TEST_WARN_SECONDS,
    )
    attach_fixture_report(report, fixture_report)
    report["net_budget_tier_over"] = tier_over
    report["speed_factor"] = factor
    report["speed_source"] = speed_source
    report["calibration_best_seconds"] = best
    report["collection_max_seconds"] = read_collection_max(run_dir)
    parallel = read_parallel_probe(run_dir)
    report["parallel_probe_best_seconds"] = parallel["best_seconds"]
    report["parallel_probe_median_seconds"] = parallel["median_seconds"]
    return report


def attach_measurement(report: dict[str, object], run_dir: Path, run_id: str | None, run_attempt: str | None) -> None:
    report.update(describe_measurement(read_measurement_source(run_dir), run_id, run_attempt))


def _speed_source_suffix(report: dict[str, object]) -> str:
    source = report.get("speed_source")
    return f" ({source})" if source else ""


def verify_markdown(report: dict[str, object], *, mode: str | None = None) -> str:
    effective_mode = str(mode or report.get("mode") or VERIFY_MODE)
    verdict = str(report["verdict"])
    heading = "### verify-fast-duration" if effective_mode == "block" else "### verify-fast-duration (report only)"
    lines = [heading, "", f"Verdict: **{verdict}**", ""]
    note = measurement_note(report)
    if "reason" in report:
        lines.append(f"Reason: {report['reason']}")
        if note:
            lines += ["", note]
        return "\n".join(lines) + "\n"

    def fmt(value: object, spec: str) -> str:
        return "n/a" if value is None else format(value, spec)

    lines += [
        "| Metric | Value |",
        "| --- | --- |",
        f"| Baseline summed time over shared tests (normalized) | {fmt(report['baseline_sum_seconds'], '.1f')} s |",
        f"| PR summed time over shared tests (normalized) | {fmt(report['pr_sum_seconds'], '.1f')} s |",
        f"| Added-test time over the 0.5 s allowance | {fmt(report.get('new_test_excess_seconds'), '.1f')} s |",
        f"| Tests merged since the baseline refresh (count, time over the allowance) | "
        f"{report.get('merged_since_refresh_count', 0)}, {fmt(report.get('merged_since_refresh_excess_seconds'), '.1f')} s |",
        f"| Delta | {fmt(report['delta_seconds'], '+.1f')} s |",
        f"| Summed-time ratio | {fmt(report['sum_ratio'], '.3f')} |",
        f"| Fast tier total at base | {fmt(report['tier_total_seconds'], '.1f')} s |",
        f"| - from the committed baseline (p50) | {fmt(report['tier_baseline_seconds'], '.1f')} s |",
        f"| - measured in this run, divided by the median per-test ratio (base ids not in the baseline) | {fmt(report['tier_measured_seconds'], '.1f')} s |",
        f"| - base ids not in the baseline and not measured (counted 0 s) | {report['tier_unmeasured_count']} |",
        f"| Absolute ceiling | {fmt(report['ceiling_seconds'], '.1f')} s ({'over' if report['over_ceiling'] else 'within'}) |",
        f"| Median per-test ratio | {fmt(report['median_test_ratio'], '.3f')} |",
        f"| Coverage of baseline ids | {fmt(report['coverage'], '.1%')} |",
        f"| Runner speed factor | {fmt(report['speed_factor'], '.3f')}{_speed_source_suffix(report)} |",
        f"| Pytest collection time (max) | {fmt(report['collection_max_seconds'], '.1f')} s |",
        f"| Parallel probe best / median (informational, not used by the verdict) | "
        f"{fmt(report.get('parallel_probe_best_seconds'), '.3f')} s / "
        f"{fmt(report.get('parallel_probe_median_seconds'), '.3f')} s |",
        "",
    ]
    verb = "Blocks" if effective_mode == "block" else "Would block"
    lines.append(
        f"{verb} when the ratio over shared tests exceeds {1 + float(report['ratio_threshold']):.2f} and the delta "
        f"exceeds {float(report['delta_threshold_seconds']):.0f} s (provisional thresholds; job wall time is not a "
        "metric)."
    )
    lines.append(
        f"A pull request {verb.lower()} when it adds net fast time (net added "
        f"{float(report['net_added_seconds']):+.2f} s) and the tier total plus that net "
        f"({fmt(report['tier_after_seconds'], '.1f')} s) exceeds the ceiling of {fmt(report['ceiling_seconds'], '.1f')} s; "
        "the ceiling never blocks a pull request whose net, including moved-test growth, is zero or negative."
    )
    lines.append(
        f"The net budget (blocking) {verb.lower()} when net added fast time exceeds "
        f"{float(report['net_budget_seconds']):.1f} s"
        + (
            " (the fast tier is over its ceiling, so the budget is zero)."
            if report.get("net_budget_tier_over")
            else "; the budget drops to 0 s once the duration refresh records ceiling_state.over in the baseline "
            "manifest and the tier is over its ceiling."
        )
    )
    if report["coverage_warning"]:
        lines.append(f"Warning: coverage is under {GATE_COVERAGE_MINIMUM:.0%} of baseline ids.")
    lines += added_markdown(report)
    lines += extensions_markdown(report)
    if note:
        lines += ["", note]
    return "\n".join(lines) + "\n"


def extensions_markdown(report: dict[str, object]) -> list[str]:
    def seconds(value: object) -> str:
        return f"{float(value):.2f} s"

    if not report["shared_growth_available"]:
        growth = "not computed (the changed-path decision was unavailable)"
    else:
        trigger = ", ".join(f"`{path}`" for path in report["shared_growth_global_paths"])
        scope = f"all shared tests ({trigger} changed)" if report["shared_growth_global_trigger"] else "touched modules"
        growth = (
            f"{seconds(report['shared_growth_seconds'])} over {report['shared_growth_module_count']} module(s) in "
            f"{scope}; module growth under {SHARED_GROWTH_FLOOR_SECONDS:.1f} s is not charged; control median "
            f"ratio {float(report['shared_growth_divisor']):.3f} over {report['shared_growth_control_count']} tests"
        )
    lines = [
        "",
        "#### Shared-test growth and marker escapes (report only)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Shared-test growth | {growth} |",
        f"| Net added plus shared growth | {seconds(report['net_added_with_shared_growth_seconds'])}: "
        f"{'would block' if report['shared_growth_would_block'] else 'within budget'} at "
        f"{seconds(report['net_budget_seconds'])} |",
        f"| Ratio rule at {1 + float(report['tight_ratio_threshold']):.2f} and "
        f"{float(report['tight_delta_threshold_seconds']):.0f} s, calibration normalization only (as the blocking "
        f"rule) | {'would block' if report['tight_ratio_would_block'] else 'pass'} |",
        f"| Same rule, control-normalized (divisor {float(report['ratio_divisor']):.3f}, ratio "
        f"{'n/a' if report['control_sum_ratio'] is None else format(report['control_sum_ratio'], '.3f')}, delta "
        f"{float(report['control_delta_seconds']):+.1f} s) | "
        f"{'would block' if report['tight_ratio_control_would_block'] else 'pass'} |",
        f"| Removed tests still in the head manifest under deselected markers (no credit) | "
        f"{report['marker_credit_refused_count']} ({seconds(report['marker_credit_refused_seconds'])}, "
        f"{report['marker_credit_refused_unpriced_count']} without a baseline time counted 0 s) |",
        f"| Net added without marker credit | {seconds(report['net_added_without_marker_credit_seconds'])}: "
        f"{'would block' if report['marker_escape_would_block'] else 'within budget'} |",
        f"| Junit ids missing from the head manifest | {report['junit_not_in_head_count']} |",
        f"| Head manifest ids missing from junit | {report['head_not_in_junit_count']} |",
    ]
    modules = report["shared_growth_modules"]
    if modules:
        lines += ["", "Largest shared-test growth by module:", ""]
        lines += [f"- `{item['module']}` {float(item['seconds']):+.2f} s" for item in modules]
    lines += fixtures_markdown(report)
    if report["marker_credit_refused"]:
        lines += ["", "Removed tests refused credit (still collected under deselected markers):", ""]
        lines += [f"- `{nodeid}`" for nodeid in report["marker_credit_refused"]]
    return lines


def fixtures_markdown(report: dict[str, object]) -> list[str]:
    def seconds(value: object) -> str:
        return f"{float(value):.2f} s"

    problem = report.get("fixture_phases_problem")
    if problem:
        return ["", f"Non-function fixture setup not computed: {problem}"]
    if not report.get("fixture_phases_available"):
        return ["", "Non-function fixture setup not computed: the run has no phases.jsonl"]
    if not report["fixture_identity_available"]:
        return ["", "Non-function fixture setup not computed: the changed-path decision was unavailable"]
    lines = [
        "",
        "#### New non-function fixtures (report only)",
        "",
        "Fixtures defined in files this pull request changed are treated as new. Their setup is already inside the "
        "net and the per-test bucket time of the test that triggered it; the figures here are informational.",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| New non-function fixtures | {report['new_fixture_count']} ({seconds(report['new_fixture_seconds'])} setup) |",
        f"| Fixture setup bucket | {report['new_fixture_would_block_count']} over {seconds(report['bucket_block_seconds'])}"
        f" (would block), {report['new_fixture_warn_count']} over {seconds(report['bucket_warn_seconds'])} (warn) |",
    ]
    if report["new_fixtures"]:
        lines += ["", "Slowest new fixtures:", ""]
        lines += [
            f"- `{item['name']}` (`{item['location']}`) {seconds(item['max_seconds'])} longest, "
            f"{seconds(item['seconds'])} over {item['runs']} run(s)"
            for item in report["new_fixtures"]
        ]
    return lines


def added_markdown(report: dict[str, object]) -> list[str]:
    def seconds(value: object) -> str:
        return f"{float(value):.2f} s"

    lines = [
        "",
        "#### Tests added to and removed from the fast tier",
        "",
        "Added is the fast ids collected at the merge commit minus those at its first parent; moved ids are paired "
        "by file and test name when the old id is in the baseline, and counted as neither. Tests merged by other pull "
        "requests are not charged to this one.",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Added tests | {report['added_test_count']} ({seconds(report['added_seconds'])}) |",
        f"| Removed tests | {report['removed_test_count']} ({seconds(report['removed_baseline_seconds'])} baseline) |",
        f"| Moved tests (paired) | {report['moved_test_count']} |",
        f"| Moved-test growth | {seconds(report['moved_growth_seconds'])} |",
        f"| Net added fast time | {float(report['net_added_seconds']):+.2f} s |",
        f"| Per-test bucket (report only) | {report['bucket_would_block_count']} over "
        f"{seconds(report['bucket_block_seconds'])}, {report['bucket_warn_count']} over "
        f"{seconds(report['bucket_warn_seconds'])} (warn) |",
        f"| Net budget (blocking) | {seconds(report['net_budget_seconds'])}: "
        f"{'over budget' if report['net_budget_would_block'] else 'within budget'} |",
    ]
    slowest = report["slowest_added"]
    if slowest:
        lines += ["", "Slowest added tests:", ""]
        lines += [
            f"- `{item['id']}` {seconds(item['seconds'])}"
            + (
                f" (of which new-fixture setup {seconds(item['new_fixture_seconds'])})"
                if item.get("new_fixture_seconds")
                else ""
            )
            for item in slowest
        ]
    if report.get("uncollected_measured_count"):
        lines += [
            "",
            f"{report['uncollected_measured_count']} test(s) measured but not in the collected head ids are charged "
            f"like added tests ({seconds(report['uncollected_measured_seconds'])}):",
            "",
        ]
        lines += [f"- `{nodeid}`" for nodeid in report["uncollected_measured"]]
    if report.get("collection_skipped_dropped_count"):
        lines += [
            "",
            f"{report['collection_skipped_dropped_count']} untouched module(s) skipped at collection are not charged "
            f"({seconds(report['collection_skipped_dropped_seconds'])} measured):",
            "",
        ]
        lines += [f"- `{nodeid}`" for nodeid in report["collection_skipped_dropped"]]
    if report["added_without_junit_count"]:
        lines += [
            "",
            f"{report['added_without_junit_count']} added test(s) have no junit record and are charged 0 s:",
            "",
        ]
        lines += [f"- `{nodeid}`" for nodeid in report["added_without_junit"]]
    return lines


def verify_command(args: argparse.Namespace) -> int:
    mode = getattr(args, "mode", VERIFY_MODE)
    baseline_path = Path(args.baseline)
    run_path = Path(args.run_dir)
    path_decision = getattr(args, "path_decision", None)
    report = verify_run(
        baseline_path,
        run_path,
        Path(args.base_manifest),
        Path(args.head_ids),
        Path(args.ceiling),
        None if path_decision is None else Path(path_decision),
    )
    attach_measurement(report, run_path, getattr(args, "run_id", None), getattr(args, "run_attempt", None))
    report["mode"] = mode
    text = verify_markdown(report, mode=mode)
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as handle:
            handle.write(text)
    if args.report_out:
        Path(args.report_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(text)
    if report.get("report_only_would_block"):
        print(
            "::warning title=verify-fast-duration::added fast tests exceed the per-test bucket (report only, "
            "not enforced)"
        )
    extension_flags = [
        label
        for key, label in (
            ("shared_growth_would_block", "shared-test growth"),
            ("tight_ratio_would_block", "the 1.10 ratio rule"),
            ("marker_escape_would_block", "the marker-escape rule"),
            ("new_fixture_would_block", "the new-fixture setup bucket"),
        )
        if report.get(key)
    ]
    if extension_flags:
        print(
            f"::warning title=verify-fast-duration::{', '.join(extension_flags)} would block (report only, "
            "not enforced)"
        )
    verdict = report["verdict"]
    if verdict == "would-block":
        if mode == "block":
            reasons = []
            if report.get("ceiling_rule_fired"):
                reasons.append(
                    f"fast tier {float(report['tier_total_seconds']):.1f} s plus the PR's net would exceed the ceiling "
                    f"{float(report['ceiling_seconds']):.1f} s and the PR adds {_format_net_seconds(float(report['net_added_seconds']))} s"
                )
            if report.get("net_budget_rule_fired"):
                reasons.append(
                    f"net added fast time {float(report['net_added_seconds']):+.2f} s exceeds the "
                    f"{float(report['net_budget_seconds']):.1f} s budget"
                )
            if report.get("ratio_rule_fired"):
                reasons.append(
                    f"summed ratio {float(report['sum_ratio']):.3f} > {1 + float(report['ratio_threshold']):.2f} and "
                    f"delta {float(report['delta_seconds']):+.1f} s > {float(report['delta_threshold_seconds']):.0f} s"
                )
            rerun_hint = (
                " The timings came from an earlier attempt and were re-read, not re-measured: re-run the whole "
                "workflow (not only this job or the failed jobs) to re-measure."
                if report.get("timings_reused")
                else ""
            )
            print(
                f"::error title=verify-fast-duration::fast-tier time exceeded the duration gate "
                f"({'; '.join(reasons)}).{rerun_hint}"
            )
            return 1
        print(
            "::warning title=verify-fast-duration::fast-tier time would be blocked by the duration gate (report only)"
        )
        return 0
    incomplete = {
        "rejected": f"run rejected: {report.get('reason')}",
        "neutral": f"nothing comparable: {report.get('reason')}",
    }.get(str(verdict))
    if incomplete is None and report.get("coverage_warning"):
        incomplete = f"coverage is under {GATE_COVERAGE_MINIMUM:.0%} of baseline ids"
    if incomplete is None:
        return 0
    if mode == "block":
        print(f"::error title=verify-fast-duration::{incomplete}")
        return 1
    print(f"::warning title=verify-fast-duration::{incomplete}")
    return 0


def file_sums(tests: dict[str, float], ids: set[str]) -> dict[str, float]:
    sums: dict[str, float] = {}
    for nodeid in ids:
        if nodeid in tests:
            path = nodeid.split("::", 1)[0]
            sums[path] = sums.get(path, 0.0) + tests[nodeid]
    return sums


def ceiling_growth(
    current: dict[str, float], previous: dict[str, float], ids: set[str], limit: int = 15
) -> list[dict[str, object]]:
    now = file_sums(current, ids)
    before = file_sums(previous, ids)
    rows = [
        {
            "file": path,
            "previous_seconds": before.get(path, 0.0),
            "current_seconds": total,
            "growth_seconds": total - before.get(path, 0.0),
        }
        for path, total in now.items()
    ]
    rows.sort(key=lambda row: (-float(row["growth_seconds"]), str(row["file"])))
    return rows[:limit]


def ceiling_markdown(report: dict[str, object]) -> str:
    state = "over" if report["over"] else "within"
    lines = [
        f"The refreshed fast-tier baseline sums to {float(report['total']):.1f} s over the currently collected "
        f"tests, {state} the ceiling of {float(report['ceiling']):.1f} s.",
        "",
    ]
    units = report.get(CEILING_STATE_UNITS_KEY)
    if units is not None:
        lines += [
            f"Baseline and ceiling seconds are both in {units} units.",
            "",
        ]
    growth = report.get("top_growth_files")
    if isinstance(growth, list):
        lines += [
            "Top test files by growth against the previous baseline:",
            "",
            "| File | Previous | Refreshed | Growth |",
            "| --- | --- | --- | --- |",
        ]
        for row in growth:
            lines.append(
                f"| `{row['file']}` | {row['previous_seconds']:.1f} s | {row['current_seconds']:.1f} s | "
                f"{row['growth_seconds']:+.1f} s |"
            )
    return "\n".join(lines) + "\n"


def ceiling_report(
    current_baseline: dict[str, Any],
    collected: set[str],
    ceiling_path: Path,
    previous_baseline: dict[str, Any] | None = None,
) -> dict[str, object]:
    current = baseline_tests_map(current_baseline)
    ceiling = baseline_ceiling_seconds(ceiling_path, current_baseline)
    total = float(sum(current[nodeid] for nodeid in collected if nodeid in current))
    report: dict[str, object] = {"total": total, "ceiling": ceiling, "over": total > ceiling}
    units = speed_units(current_baseline)
    if units is not None:
        report[CEILING_STATE_UNITS_KEY] = units
    if previous_baseline is not None:
        scale = previous_units_scale(current_baseline, previous_baseline)
        previous = {nodeid: value * scale for nodeid, value in baseline_tests_map(previous_baseline).items()}
        report["top_growth_files"] = ceiling_growth(current, previous, collected)
    return report


def ceiling_state(report: dict[str, object], issue: int | None) -> dict[str, object]:
    return {
        "over": bool(report["over"]),
        "total_seconds": round(float(report["total"]), 6),
        "ceiling_seconds": round(float(report["ceiling"]), 6),
        "issue": issue,
        **({CEILING_STATE_UNITS_KEY: report[CEILING_STATE_UNITS_KEY]} if CEILING_STATE_UNITS_KEY in report else {}),
    }


def ceiling_state_problems(state: object, tests: dict[str, float]) -> list[str]:
    if not isinstance(state, dict):
        return ["manifest: ceiling_state is missing"]
    if set(state) - {CEILING_STATE_UNITS_KEY} != CEILING_STATE_KEYS:
        return ["manifest: ceiling_state must hold exactly over, total_seconds, ceiling_seconds and issue"]
    units = state.get(CEILING_STATE_UNITS_KEY)
    if CEILING_STATE_UNITS_KEY in state and not (isinstance(units, str) and units):
        return ["manifest: ceiling_state.units must be a non-empty string"]
    problems: list[str] = []
    for key in ("total_seconds", "ceiling_seconds"):
        value = state[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            problems.append(f"manifest: ceiling_state.{key} must be a finite positive number")
    over, issue = state["over"], state["issue"]
    if not isinstance(over, bool):
        problems.append("manifest: ceiling_state.over must be a boolean")
    if issue is not None and (isinstance(issue, bool) or not isinstance(issue, int) or issue <= 0):
        problems.append("manifest: ceiling_state.issue must be null or a positive issue number")
    if problems:
        return problems
    if over != (state["total_seconds"] > state["ceiling_seconds"]):
        problems.append("manifest: ceiling_state.over disagrees with total_seconds and ceiling_seconds")
    if over and issue is None:
        problems.append("manifest: an over-ceiling refresh must record its issue")
    if not over and issue is not None:
        problems.append("manifest: ceiling_state.issue must be null when the baseline is within the ceiling")
    if state["total_seconds"] > sum(tests.values()) + 1e-6:
        problems.append("manifest: ceiling_state.total_seconds exceeds the sum of the baseline p50 values")
    return problems


def ceiling_state_differences(
    recorded: dict[str, Any], recomputed: dict[str, object], *, check_total: bool = True
) -> list[str]:
    problems: list[str] = []
    if abs(float(recorded["ceiling_seconds"]) - float(recomputed["ceiling_seconds"])) > 1e-5:
        problems.append("ceiling state: ceiling_seconds differs from the ceiling file rescaled to the rebuilt baseline")
    if recorded.get(CEILING_STATE_UNITS_KEY) != recomputed.get(CEILING_STATE_UNITS_KEY):
        problems.append("ceiling state: units differ from the rebuilt baseline")
    if recorded["over"] != recomputed["over"]:
        problems.append("ceiling state: over differs from the rebuilt baseline against the ceiling")
    expected = float(recomputed["total_seconds"])
    if check_total and abs(float(recorded["total_seconds"]) - expected) > expected * GATE_SUM_TOLERANCE:
        problems.append(
            "ceiling state: total_seconds is outside tolerance of the rebuilt baseline over the collected tier"
        )
    return problems


def ceiling_state_command(args: argparse.Namespace) -> int:
    directory = Path(args.baseline)
    current = read_sharded_baseline(directory)
    report = ceiling_report(current, read_collected_ids(Path(args.collected_ids)), Path(args.ceiling))
    current["ceiling_state"] = ceiling_state(report, args.issue)
    problems = ceiling_state_problems(current["ceiling_state"], baseline_tests_map(current))
    if problems:
        raise BaselineError("; ".join(problems))
    write_sharded_baseline(directory, current)
    print(json.dumps(current["ceiling_state"], indent=2))
    return 0


def ceiling_check_command(args: argparse.Namespace) -> int:
    report = ceiling_report(
        read_sharded_baseline(Path(args.baseline)),
        read_collected_ids(Path(args.collected_ids)),
        Path(args.ceiling),
        read_sharded_baseline(Path(args.previous)) if args.previous else None,
    )
    if args.report_out:
        Path(args.report_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    text = ceiling_markdown(report)
    if args.markdown_out:
        Path(args.markdown_out).write_text(text, encoding="utf-8")
    print(text)
    return 3 if report["over"] else 0


def build_command(args: argparse.Namespace) -> int:
    generated_at = args.generated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    baseline, _rejected = build_baseline(load_manifest(Path(args.manifest)), generated_at)
    if len(baseline["runs"]) < MIN_SOURCE_RUNS:
        raise BaselineError(f"only {len(baseline['runs'])} source runs are usable; a baseline needs {MIN_SOURCE_RUNS}")
    written = write_sharded_baseline(Path(args.output), baseline)
    print(f"baseline: {len(baseline['tests'])} tests from {len(baseline['runs'])} runs")
    print(f"rejected runs: {len(baseline['rejected_runs'])}")
    for rejected in baseline["rejected_runs"]:
        print(f"rejected run {rejected['run_id']}: {rejected['reason']}")
    for path in written:
        print(f"wrote {path}")
    return 0


def summary_command(args: argparse.Namespace) -> int:
    print(f"wrote {write_summary(Path(args.previous), Path(args.baseline))}")
    return 0


def reproduce_command(args: argparse.Namespace) -> int:
    if not args.repo:
        raise BaselineError("--repo or GITHUB_REPOSITORY is required")
    not_after = _utc(args.not_after) if args.not_after else datetime.now(timezone.utc)
    if not_after is None:
        raise BaselineError("--not-after must be a UTC timestamp ending in Z")
    problems = reproduce_problems(
        Path(args.baseline),
        Path(args.previous),
        Path(args.workdir),
        rev=args.rev,
        repo=str(args.repo),
        api=github_api,
        fetch=github_artifact_zip,
        collected_ids=read_collected_ids(Path(args.collected_ids)),
        ceiling_path=Path(args.ceiling),
        not_after=not_after,
    )
    if problems:
        print("error: the committed baseline is not reproduced from its source runs")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    print(f"reproduced {args.baseline} byte for byte from its source runs")
    return 0


def check_command(args: argparse.Namespace) -> int:
    baseline = read_sharded_baseline(Path(args.baseline))
    entries = load_manifest(Path(args.manifest))
    collected = {
        line.strip() for line in Path(args.collected_ids).read_text(encoding="utf-8").splitlines() if line.strip()
    }
    report = check_baseline(baseline, entries, collected)
    if args.report_out:
        Path(args.report_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["sum_within_tolerance"] and report["coverage_within_minimum"] else 2


def medium_drift_command(args: argparse.Namespace) -> int:
    recorded = read_medium_recorded(Path(args.recorded))
    measured = read_shard_measured([Path(item) for item in args.shard])
    report = medium_drift_report(recorded, measured)
    if args.projected_durations:
        if not args.collected:
            raise BaselineError("--projected-durations requires --collected")
        report["projected_max_to_mean_shard_seconds"] = projected_max_to_mean(
            Path(args.projected_durations), read_collected_ids(Path(args.collected)), measured
        )
    if args.report_out:
        Path(args.report_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(drift_markdown(report))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and check the fast-tier duration baseline.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    build_parser = subparsers.add_parser("build", help="Build a baseline JSON from a run manifest.")
    build_parser.add_argument("--manifest", required=True)
    build_parser.add_argument("--output", required=True)
    build_parser.add_argument("--generated-at", default=None)
    build_parser.set_defaults(handler=build_command)
    summary_parser = subparsers.add_parser("summary", help="Write the refresh summary next to a baseline.")
    summary_parser.add_argument("--previous", required=True)
    summary_parser.add_argument("--baseline", required=True)
    summary_parser.set_defaults(handler=summary_command)
    reproduce_parser = subparsers.add_parser(
        "reproduce",
        help="Rebuild a committed baseline and its summary from its source runs and compare the committed tree.",
    )
    reproduce_parser.add_argument("--baseline", required=True)
    reproduce_parser.add_argument("--previous", required=True)
    reproduce_parser.add_argument("--workdir", required=True)
    reproduce_parser.add_argument("--not-after", default=None)
    reproduce_parser.add_argument("--collected-ids", required=True)
    reproduce_parser.add_argument("--ceiling", required=True)
    reproduce_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    reproduce_parser.add_argument("--rev", default="HEAD")
    reproduce_parser.set_defaults(handler=reproduce_command)
    check_parser = subparsers.add_parser("check", help="Gate-check a baseline against its source runs.")
    check_parser.add_argument("--baseline", required=True)
    check_parser.add_argument("--manifest", required=True)
    check_parser.add_argument("--collected-ids", required=True)
    check_parser.add_argument("--report-out", default=None)
    check_parser.set_defaults(handler=check_command)
    drift_parser = subparsers.add_parser("medium-drift", help="Compare medium shard durations with shard junit.")
    drift_parser.add_argument("--recorded", required=True)
    drift_parser.add_argument("--shard", action="append", default=[])
    drift_parser.add_argument("--report-out", default=None)
    drift_parser.add_argument("--collected", default=None)
    drift_parser.add_argument("--projected-durations", default=None)
    drift_parser.set_defaults(handler=medium_drift_command)
    refresh_parser = subparsers.add_parser(
        "medium-refresh", help="Rebuild the medium shard durations from shard junit."
    )
    refresh_parser.add_argument("--run-dir", action="append", required=True)
    refresh_parser.add_argument("--output", required=True)
    refresh_parser.add_argument("--source", required=True)
    refresh_parser.add_argument("--generated-at", default=None)
    refresh_parser.add_argument("--collected", default=None)
    refresh_parser.set_defaults(handler=medium_refresh_command)
    verify_parser = subparsers.add_parser("verify", help="Report a PR fast-tier run against the committed baseline.")
    verify_parser.add_argument("--baseline", required=True)
    verify_parser.add_argument("--run-dir", required=True)
    verify_parser.add_argument("--ceiling", required=True)
    verify_parser.add_argument("--base-manifest", required=True)
    verify_parser.add_argument("--head-ids", required=True)
    verify_parser.add_argument("--path-decision", default=None)
    verify_parser.add_argument("--summary", default=None)
    verify_parser.add_argument("--report-out", default=None)
    verify_parser.add_argument("--run-id", default=None)
    verify_parser.add_argument("--run-attempt", default=None)
    verify_parser.add_argument("--mode", choices=["report", "block"], default=VERIFY_MODE)
    verify_parser.set_defaults(handler=verify_command)
    ceiling_parser = subparsers.add_parser("ceiling-check", help="Check a baseline against the absolute ceiling.")
    ceiling_parser.add_argument("--baseline", required=True)
    ceiling_parser.add_argument("--collected-ids", required=True)
    ceiling_parser.add_argument("--ceiling", required=True)
    ceiling_parser.add_argument("--previous", default=None)
    ceiling_parser.add_argument("--report-out", default=None)
    ceiling_parser.add_argument("--markdown-out", default=None)
    ceiling_parser.set_defaults(handler=ceiling_check_command)
    state_parser = subparsers.add_parser(
        "ceiling-state", help="Record the ceiling state of a baseline in its manifest."
    )
    state_parser.add_argument("--baseline", required=True)
    state_parser.add_argument("--collected-ids", required=True)
    state_parser.add_argument("--ceiling", required=True)
    state_parser.add_argument("--issue", type=int, default=None)
    state_parser.set_defaults(handler=ceiling_state_command)
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except BaselineError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
