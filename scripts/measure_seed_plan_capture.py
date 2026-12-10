from __future__ import annotations

import argparse
import json
import os
import sys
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
        "capture_time_ms_total": round(sum(capture_ms), 1),
    }


def find_companion(results_dir: Path) -> Path | None:
    candidates = sorted(results_dir.glob(f"*{PLANS_SUFFIX}"), key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def build_report(
    cell: str,
    wall_seconds_off: float,
    wall_seconds_on: float,
    companion: Path | None,
) -> dict[str, Any]:
    added = wall_seconds_on - wall_seconds_off
    added_pct = round(added / wall_seconds_off * 100, 2) if wall_seconds_off > 0 else None
    report: dict[str, Any] = {
        "cell": cell,
        "wall_seconds_capture_off": round(wall_seconds_off, 3),
        "wall_seconds_capture_on": round(wall_seconds_on, 3),
        "added_wall_seconds": round(added, 3),
        "added_wall_percent": added_pct,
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
    parser.add_argument("--wall-seconds-off", type=float, required=True)
    parser.add_argument("--wall-seconds-on", type=float, required=True)
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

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
