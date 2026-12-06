#!/usr/bin/env python3

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import statistics
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CLI_DESCRIPTION = "Build per-CPU-model perf-smoke baselines from CI result files, or pick the baseline for a result."

MIN_SOURCE_RESULTS = 5
FLAT_FLOOR_MS = 5
FLAT_FLOOR_SPREAD_LIMIT_MS = 4.0
SPREAD_FLOOR_FACTOR = 1.25
FLOOR_CAP_MS = 15
FIRST_BASELINE_DEADLINE = datetime(2026, 12, 16, tzinfo=UTC)


class BaselineError(ValueError):
    pass


def _entry_key(entry: Mapping[str, Any]) -> tuple[str, str, int]:
    return str(entry["id"]), str(entry["run_type"]), int(entry["iter"])


def _entry_layout(result: Mapping[str, Any]) -> list[tuple[str, str, int]]:
    return sorted(_entry_key(entry) for entry in result["queries"])


def _require_comparable(results: Sequence[Mapping[str, Any]]) -> None:
    if len(results) < MIN_SOURCE_RESULTS:
        raise BaselineError(f"need at least {MIN_SOURCE_RESULTS} result files, got {len(results)}")
    layout = _entry_layout(results[0])
    for result in results[1:]:
        if _entry_layout(result) != layout:
            raise BaselineError("result files record different queries or iterations")
    effective_timing_method(results)
    for result in results:
        failed = [entry for entry in result["queries"] if entry.get("status") != "SUCCESS"]
        if failed:
            raise BaselineError("a source result contains a failed query")


def effective_timing_method(results: Sequence[Mapping[str, Any]]) -> int:
    methods = {result.get("run", {}).get("timing_method") for result in results}
    if None in methods:
        raise BaselineError("a source result records no run.timing_method")
    if len(methods) != 1:
        raise BaselineError(f"source results mix timing methods {sorted(methods)}")
    return int(methods.pop())


def _final_values(result: Mapping[str, Any]) -> dict[str, float]:
    values: dict[str, float] = {}
    for entry in result["queries"]:
        values[str(entry["id"])] = float(entry["ms"])
    return values


def largest_spread_ms(results: Sequence[Mapping[str, Any]]) -> tuple[float, str]:
    _require_comparable(results)
    per_result = [_final_values(result) for result in results]
    worst_query, worst_spread = "", 0.0
    for query_id in per_result[0]:
        values = [values_by_query[query_id] for values_by_query in per_result]
        spread = max(values) - min(values)
        if spread > worst_spread:
            worst_query, worst_spread = query_id, spread
    return worst_spread, worst_query


def regression_floor_ms(spread_ms: float) -> int:
    if spread_ms <= FLAT_FLOOR_SPREAD_LIMIT_MS:
        return FLAT_FLOOR_MS
    return min(FLOOR_CAP_MS, math.ceil(SPREAD_FLOOR_FACTOR * spread_ms))


def _nearest_rank(sorted_values: Sequence[float], percentile: int) -> float:
    return sorted_values[min(len(sorted_values) - 1, math.ceil(percentile / 100 * len(sorted_values)) - 1)]


def runner_class(result: Mapping[str, Any]) -> str:
    return " ".join(str(result["environment"].get("cpu_model") or "").lower().split())


def normalize_cpu_model(cpu_model: str) -> str:
    return " ".join(cpu_model.lower().split())


def cpu_slug(cpu_model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", normalize_cpu_model(cpu_model)).strip("-")


def _total_ms(result: Mapping[str, Any]) -> float:
    return float(result["summary"]["timing"]["total_ms"])


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def result_time(result: Mapping[str, Any]) -> datetime:
    return _as_utc(datetime.fromisoformat(str(result["execution"]["timestamp"])))


def _commit_time(ref: str) -> str | None:
    completed = subprocess.run(
        ["git", "show", "-s", "--format=%cI", ref],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 and completed.stdout.strip() else None


def parse_since(value: str) -> datetime:
    try:
        return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        pass
    committed = _commit_time(value)
    if committed is None:
        raise BaselineError(f"--since {value!r} is neither an ISO timestamp nor a commit this clone knows")
    return _as_utc(datetime.fromisoformat(committed))


def group_by_cpu_model(sources: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Mapping[str, Any]]]:
    groups: dict[str, dict[str, Mapping[str, Any]]] = {}
    for run_id, result in sources.items():
        model = runner_class(result)
        if not cpu_slug(model):
            raise BaselineError(f"source {run_id} records no CPU model, so it cannot belong to any model's baseline")
        groups.setdefault(model, {})[run_id] = result
    return groups


def median_result(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    _require_comparable(results)
    latest = max(results, key=lambda result: result["execution"]["timestamp"])
    merged = copy.deepcopy(dict(latest))
    samples: dict[tuple[str, str, int], list[float]] = {}
    for result in results:
        for entry in result["queries"]:
            samples.setdefault(_entry_key(entry), []).append(float(entry["ms"]))
    for entry in merged["queries"]:
        entry["ms"] = round(statistics.median(samples[_entry_key(entry)]), 1)
    measured = sorted(entry["ms"] for entry in merged["queries"] if entry["run_type"] != "warmup")
    timing = merged["summary"]["timing"]
    timing.update(
        total_ms=round(sum(measured), 1),
        avg_ms=round(statistics.mean(measured), 1),
        min_ms=measured[0],
        max_ms=measured[-1],
        geometric_mean_ms=round(math.exp(sum(math.log(value) for value in measured) / len(measured)), 1),
        stdev_ms=round(statistics.stdev(measured), 1),
        p90_ms=_nearest_rank(measured, 90),
        p95_ms=_nearest_rank(measured, 95),
        p99_ms=_nearest_rank(measured, 99),
    )
    merged["run"]["query_time_ms"] = round(sum(measured))
    merged["run"]["timing_method"] = effective_timing_method(results)
    return merged


METHOD = (
    "Hosted runners come from several CPU models whose totals differ by up to 25%, so each CPU model has its "
    "own baseline, built only from source results that ran on that model. Each query entry (warmup and every "
    "measured iteration) is the median of the same entry across those results; summary timings are recomputed "
    "from the measured entries; all other fields come from the newest of them. The floor is derived from the "
    "same source results. A night on a CPU model without a baseline is not compared."
)


def sources_record(
    sources: Mapping[str, Mapping[str, Any]],
    baseline: Mapping[str, Any],
    spread: float,
    worst: str,
    since: str | None,
) -> dict[str, Any]:
    ordered = sorted(sources.items(), key=lambda item: item[1]["execution"]["timestamp"])
    return {
        "method": METHOD,
        "timing_method": baseline["run"]["timing_method"],
        "baseline_cpu_model": baseline["environment"].get("cpu_model"),
        "since": since,
        "regression_floor": {
            "largest_spread_ms": round(spread, 2),
            "largest_spread_query": worst,
            "floor_ms": regression_floor_ms(spread),
            "rule": "5 ms, or 1.25 x the largest spread rounded up when that spread exceeds 4 ms, capped at 15 ms",
        },
        "duckdb": baseline["platform"].get("version"),
        "source_runs": [
            {
                "workflow_run_id": run_id,
                "benchbox_timestamp": result["execution"]["timestamp"],
                "cpu_model": result["environment"].get("cpu_model"),
                "total_ms": _total_ms(result),
            }
            for run_id, result in ordered
        ],
    }


def build_baselines(
    sources: Mapping[str, Mapping[str, Any]], *, since: datetime | None, since_label: str | None, cpu_model: str | None
) -> tuple[dict[str, tuple[dict[str, Any], dict[str, Any]]], dict[str, int]]:
    kept = {run_id: result for run_id, result in sources.items() if since is None or result_time(result) > since}
    groups = group_by_cpu_model(kept)
    if cpu_model is not None:
        groups = {name: group for name, group in groups.items() if name == normalize_cpu_model(cpu_model)}
    built: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    skipped = {name: len(group) for name, group in groups.items() if len(group) < MIN_SOURCE_RESULTS}
    for name, group in sorted(groups.items()):
        if name in skipped:
            continue
        results = list(group.values())
        try:
            spread, worst = largest_spread_ms(results)
            baseline = median_result(results)
        except BaselineError as error:
            raise BaselineError(f"{name}: {error}") from error
        built[cpu_slug(name)] = (baseline, sources_record(group, baseline, spread, worst, since_label))
    if not built:
        counts = ", ".join(f"{name}: {count}" for name, count in sorted(skipped.items())) or "no results"
        raise BaselineError(f"no CPU model has {MIN_SOURCE_RESULTS} source results after the cut-off ({counts})")
    return built, skipped


def select_baseline(result: Mapping[str, Any], baselines_dir: Path) -> tuple[Path | None, str]:
    model = runner_class(result)
    slug = cpu_slug(model)
    if not slug:
        return None, "unrecorded"
    path = baselines_dir / f"{slug}.json"
    return (path if path.is_file() else None), model


def parse_sources(arguments: Sequence[str]) -> dict[str, dict[str, Any]]:
    sources: dict[str, dict[str, Any]] = {}
    for argument in arguments:
        run_id, separator, path = argument.partition("=")
        if not separator or not run_id or not path:
            raise BaselineError(f"expected RUN_ID=PATH, got {argument!r}")
        if run_id in sources:
            raise BaselineError(f"duplicate run id {run_id!r}")
        sources[run_id] = json.loads(Path(path).read_text(encoding="utf-8"))
    return sources


def _append_summary(path: Path | None, text: str) -> None:
    if path is not None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)


def _select_main(args: argparse.Namespace, today: datetime | None = None) -> int:
    try:
        result = json.loads(args.select_for.read_text(encoding="utf-8"))
        path, model = select_baseline(result, args.baselines_dir)
    except (OSError, KeyError, ValueError) as error:
        print(f"perf_smoke_baseline: error: {error}", file=sys.stderr)
        return 2
    if path is None:
        now = today or datetime.now(UTC)
        committed = sorted(args.baselines_dir.glob("*.json")) if args.baselines_dir.is_dir() else []
        if not committed and now >= FIRST_BASELINE_DEADLINE:
            message = (
                f"No per-model perf baseline has been committed and the deadline "
                f"{FIRST_BASELINE_DEADLINE.date().isoformat()} has passed; rebuild the baselines with the procedure "
                "in docs/internal/perf-smoke.md (Refreshing the baselines)."
            )
            _append_summary(args.summary, f"Perf smoke verdict: **failed**. {message}\n")
            print(f"::error::{message}", file=sys.stderr)
            return 1
        verdict = (
            f"Perf smoke verdict: **neutral**. No baseline exists for CPU model `{model}` "
            f"(`{cpu_slug(model)}.json` is absent from `{args.baselines_dir}`), so this night was not compared. "
            f"A model needs at least {MIN_SOURCE_RESULTS} post-fix results to get a baseline; "
            f"rebuild with the procedure in docs/internal/perf-smoke.md (Refreshing the baselines).\n"
        )
        _append_summary(args.summary, verdict)
        print(f"::warning::{verdict.strip()}".replace("**", "").replace("`", ""), file=sys.stderr)
        return 0
    _append_summary(args.summary, f"Perf smoke compares against the baseline for CPU model `{model}`.\n")
    print(path)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("sources", nargs="*", metavar="RUN_ID=RESULT.json")
    parser.add_argument("--output-dir", type=Path, help="write <cpu-slug>.json and <cpu-slug>.sources.json here")
    parser.add_argument("--since", help="ignore source results at or before this ISO timestamp or commit")
    parser.add_argument("--cpu-model", help="build only this CPU model")
    parser.add_argument("--select-for", type=Path, metavar="RESULT.json", help="print the baseline for this result")
    parser.add_argument("--baselines-dir", type=Path, help="directory of per-model baselines for --select-for")
    parser.add_argument("--summary", type=Path, help="file to append the --select-for verdict to")
    args = parser.parse_args(argv)
    if args.select_for is not None:
        if args.baselines_dir is None:
            parser.error("--select-for needs --baselines-dir")
        return _select_main(args)
    if not args.sources or args.output_dir is None:
        parser.error("building needs RUN_ID=RESULT.json sources and --output-dir")
    try:
        sources = parse_sources(args.sources)
        since = parse_since(args.since) if args.since else None
        built, skipped = build_baselines(sources, since=since, since_label=args.since, cpu_model=args.cpu_model)
    except (BaselineError, OSError, KeyError, ValueError) as error:
        print(f"perf_smoke_baseline: error: {error}", file=sys.stderr)
        return 2
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for slug, (baseline, record) in built.items():
        (args.output_dir / f"{slug}.json").write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
        (args.output_dir / f"{slug}.sources.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        floor = record["regression_floor"]
        print(
            f"wrote {args.output_dir / slug}.json for {record['baseline_cpu_model']!r} from "
            f"{len(record['source_runs'])} results; largest spread {floor['largest_spread_ms']:.2f} ms "
            f"({floor['largest_spread_query']}); floor {floor['floor_ms']} ms"
        )
    for name, count in sorted(skipped.items()):
        print(f"skipped {name!r}: {count} results, need {MIN_SOURCE_RESULTS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
