from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PLANS_SUFFIX = ".plans.json"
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
    varied = (
        sum(
            1
            for key, entry in (queries or {}).items()
            if isinstance(entry, dict) and (entry.get("fingerprint_varied") or ":i" in key.partition("#")[2])
        )
        if isinstance(queries, dict)
        else 0
    )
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


def _added_percent(off: float, on: float) -> float | None:
    return round((on - off) / off * 100, 2) if off > 0 else None


def build_report(
    cell: str,
    wall_seconds_off: Sequence[float],
    wall_seconds_on: Sequence[float],
    companion: Path | None,
) -> dict[str, Any]:
    if not wall_seconds_off or len(wall_seconds_off) != len(wall_seconds_on):
        raise ValueError("wall times must be paired: one capture-off and one capture-on time per sample")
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
        "companion_present": companion is not None,
    }
    report["within_byte_cap"] = False
    report["has_viewable_plans"] = False
    report["complete_capture"] = False
    if companion is not None:
        report.update(measure_companion(companion))
        report["within_byte_cap"] = report["companion_bytes"] <= VIEWER_BYTE_CAP
        report["has_viewable_plans"] = report["serialized_entries"] > 0 and not report["truncated"]
        report["complete_capture"] = report["capture_failures"] == 0 and report["capture_error_entries"] == 0
    report["within_overhead_limit"] = added_pct is not None and added_pct <= WALL_TIME_OVERHEAD_LIMIT_PCT
    report["qualifies"] = all(
        report[gate] for gate in ("within_byte_cap", "has_viewable_plans", "complete_capture", "within_overhead_limit")
    )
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
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if len(args.wall_seconds_off) != len(args.wall_seconds_on):
        parser.error("--wall-seconds-off and --wall-seconds-on must list the same number of samples")

    report = build_report(
        args.cell,
        args.wall_seconds_off,
        args.wall_seconds_on,
        find_companion(args.results_dir),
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
