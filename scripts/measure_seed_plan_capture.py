from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from scripts.seed_addition_guard import CI_PRODUCER
from scripts.stage_seed_corpus_bundle import StagingError, stage_seed_bundle
from scripts.verify_seed_intake import Refusal, check_plans

PLANS_SUFFIX = ".plans.json"
SAMPLE_GATES = ("within_byte_cap", "has_viewable_plans", "complete_capture", "verified")
VIEWER_BYTE_CAP = 2_000_000
WALL_TIME_OVERHEAD_LIMIT_PCT = 10.0


def _rate(count: int, total: int) -> float | None:
    return round(count / total, 6) if total else None


def measure_companion(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    payload = json.loads(raw)
    queries = payload.get("queries") if isinstance(payload, dict) else None
    entries = [entry for entry in queries.values() if isinstance(entry, dict)] if isinstance(queries, dict) else []
    fingerprints = [entry["fingerprint"] for entry in entries if entry.get("fingerprint")]
    distinct = len(set(fingerprints))
    varied = sum(1 for entry in entries if entry.get("fingerprint_varied"))
    errors = payload.get("errors") if isinstance(payload, dict) else None
    reported_failures = payload.get("capture_failures") if isinstance(payload, dict) else None
    capture_ms = [
        entry["capture_time_ms"] for entry in entries if isinstance(entry.get("capture_time_ms"), int | float)
    ]
    return {
        "companion_bytes": len(raw),
        "serialized_entries": len(entries),
        "fingerprinted_entries": len(fingerprints),
        "distinct_fingerprints": distinct,
        "fingerprint_duplicate_rate": _rate(len(fingerprints) - distinct, len(fingerprints)),
        "fingerprint_variation_rate": _rate(varied, len(entries)),
        "capture_error_entries": len(errors) if isinstance(errors, list) else 0,
        "capture_failures": reported_failures if isinstance(reported_failures, int) else 0,
        "truncated": bool(payload.get("truncated")) if isinstance(payload, dict) else False,
        "raw_explain_omitted": isinstance(payload, dict) and payload.get("raw_explain_omitted") is True,
        "raw_text_kept": not (isinstance(payload, dict) and payload.get("raw_explain_omitted") is True),
        "capture_time_ms_total": round(sum(capture_ms), 1),
    }


def find_companion(results_dir: Path) -> Path | None:
    candidates = sorted(results_dir.glob(f"*{PLANS_SUFFIX}"), key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def assess_pair(primary: dict[str, Any], companion: Path) -> dict[str, Any]:
    sample = measure_companion(companion)
    sample["within_byte_cap"] = sample["companion_bytes"] <= VIEWER_BYTE_CAP
    sample["has_viewable_plans"] = sample["serialized_entries"] > 0 and not sample["truncated"]
    sample["complete_capture"] = sample["capture_failures"] == 0 and sample["capture_error_entries"] == 0
    try:
        check_plans(primary, json.loads(companion.read_bytes()))
    except Refusal as refusal:
        sample["verified"] = False
        sample["verification_error"] = str(refusal)
    else:
        sample["verified"] = True
    return sample


def measure_sample(results_dir: Path, staged: Path) -> dict[str, Any]:
    sample: dict[str, Any] = dict.fromkeys(SAMPLE_GATES, False)
    companion = find_companion(results_dir)
    sample["companion_present"] = companion is not None
    if companion is None:
        return sample
    source = companion.with_name(companion.name.removesuffix(PLANS_SUFFIX) + ".json")
    try:
        admitted = stage_seed_bundle(source, staged, producer=CI_PRODUCER)
    except (StagingError, OSError, ValueError) as error:
        sample["verification_error"] = f"staging failed: {error}"
        return sample
    if not admitted:
        sample["verification_error"] = "the result is not admissible to the seed corpus"
        return sample
    sample["staged_companion"] = str(staged / companion.name)
    primary = json.loads((staged / source.name).read_bytes())
    sample.update(assess_pair(primary, staged / companion.name))
    return sample


def _added_percent(off: float, on: float) -> float | None:
    return round((on - off) / off * 100, 2) if off > 0 else None


def build_report(
    cell: str,
    wall_seconds_off: Sequence[float],
    wall_seconds_on: Sequence[float],
    capture_on_samples: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    if not wall_seconds_off or len(wall_seconds_off) != len(wall_seconds_on):
        raise ValueError("wall times must be paired: one capture-off and one capture-on time per sample")
    if len(capture_on_samples) != len(wall_seconds_on):
        raise ValueError("every capture-on sample needs its own companion measurement")
    per_sample = [_added_percent(off, on) for off, on in zip(wall_seconds_off, wall_seconds_on, strict=True)]
    measurable = [pct for pct in per_sample if pct is not None]
    added_pct = round(statistics.median(measurable), 2) if len(measurable) == len(per_sample) else None
    report: dict[str, Any] = {
        "cell": cell,
        "samples": len(wall_seconds_off),
        "wall_seconds_capture_off": [round(value, 3) for value in wall_seconds_off],
        "wall_seconds_capture_on": [round(value, 3) for value in wall_seconds_on],
        "added_wall_percent_per_sample": per_sample,
        "median_added_wall_percent": added_pct,
        "capture_on_samples": list(capture_on_samples),
    }
    for gate in SAMPLE_GATES:
        report[gate] = all(sample[gate] for sample in capture_on_samples)
    report["within_overhead_limit"] = added_pct is not None and added_pct <= WALL_TIME_OVERHEAD_LIMIT_PCT
    report["qualifies"] = all(report[gate] for gate in (*SAMPLE_GATES, "within_overhead_limit"))
    return report


def render_summary(report: dict[str, Any]) -> str:
    lines = [f"### Plan capture measurement: `{report['cell']}`", "", "| Metric | Value |", "| --- | --- |"]
    for key, value in report.items():
        if key != "cell":
            lines.append(f"| {key} | {value} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cell", required=True)
    parser.add_argument("--wall-seconds-off", type=float, nargs="+", required=True)
    parser.add_argument("--wall-seconds-on", type=float, nargs="+", required=True)
    parser.add_argument("--results-dir", type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if len(args.wall_seconds_off) != len(args.wall_seconds_on):
        parser.error("--wall-seconds-off and --wall-seconds-on must list the same number of samples")
    if len(args.results_dir) != len(args.wall_seconds_on):
        parser.error("--results-dir must list one directory per capture-on sample")

    report = build_report(
        args.cell,
        args.wall_seconds_off,
        args.wall_seconds_on,
        [measure_sample(results_dir, results_dir.parent / "staged") for results_dir in args.results_dir],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = render_summary(report)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as handle:
            handle.write(summary)
    sys.stdout.write(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
