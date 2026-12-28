from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from benchbox.core.config import BenchmarkConfig, DatabaseConfig
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.semi_structured.report import build_comparison_report
from benchbox.examples import execute_example_dry_run
from benchbox.platforms.duckdb import DuckDBAdapter

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_OUTPUT_ROOT = _PROJECT_ROOT / "benchmark_runs" / "getting_started" / "duckdb"

BASELINE_LAYOUT = "envelope"
CANDIDATE_LAYOUT = "unshredded"


def _benchmark_config(scale_factor: float, layout: str, force_regenerate: bool) -> BenchmarkConfig:
    return BenchmarkConfig(
        name="semi_structured",
        display_name="Semi-Structured",
        scale_factor=scale_factor,
        options={
            "force_regenerate": force_regenerate,
            "table_mode": "external",
            "benchmark_options": {"layout": layout},
        },
        test_execution_type="power",
    )


def _database_config() -> DatabaseConfig:
    return DatabaseConfig(type="duckdb", name="duckdb_semi_structured", options={"database_path": ":memory:"})


def _exported_payload(scale_factor: float, layout: str, force_regenerate: bool) -> dict[str, Any]:
    layout_root = _OUTPUT_ROOT / f"semi_structured_{layout}_sf_{scale_factor}"
    results = run_benchmark_lifecycle(
        _benchmark_config(scale_factor, layout, force_regenerate),
        _database_config(),
        None,
        platform_adapter=DuckDBAdapter(database_path=":memory:"),
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        output_root=str(layout_root),
    )
    exported = ResultExporter(output_dir=layout_root / "results").export_result(results, ["json"])
    print(
        f"{layout}: {results.successful_queries}/{results.total_queries} queries succeeded, result {exported['json']}"
    )
    return json.loads(Path(exported["json"]).read_text(encoding="utf-8"))


def run_example(
    scale_factor: float = 0.01,
    *,
    force_regenerate: bool = False,
    dry_run_output: Path | None = None,
) -> dict[str, Any] | None:
    _OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

    if dry_run_output is not None:
        for layout in (BASELINE_LAYOUT, CANDIDATE_LAYOUT):
            execute_example_dry_run(
                benchmark_config=_benchmark_config(scale_factor, layout, force_regenerate),
                database_config=_database_config(),
                output_dir=Path(dry_run_output),
                filename_prefix=f"duckdb_semi_structured_{layout}",
            )
        return None

    baseline = _exported_payload(scale_factor, BASELINE_LAYOUT, force_regenerate)
    candidate = _exported_payload(scale_factor, CANDIDATE_LAYOUT, force_regenerate)
    report = build_comparison_report(baseline, candidate)

    print(f"Changed axis: {report['changed_axis']}")
    fixed_mix = report["fixed_mix"]
    if fixed_mix is None:
        print("Fixed mix: not available (a run lacks a complete, validated mix)")
    else:
        print(f"Fixed mix {BASELINE_LAYOUT}/{CANDIDATE_LAYOUT} time ratio: {fixed_mix['baseline_over_candidate']:.3f}")
    for query_id, row in sorted(report["per_query"].items()):
        print(f"{query_id}: {row['baseline_over_candidate']:.3f}")
    print("A ratio above 1 means the candidate layout took less time; smoke-scale timings are not a ranking.")
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"Compare the {BASELINE_LAYOUT} and {CANDIDATE_LAYOUT} Semi-Structured layouts on DuckDB"
    )
    parser.add_argument("--scale", type=float, default=0.01, help="Scale factor (0.01 = 10,000 events)")
    parser.add_argument("--force", action="store_true", help="Regenerate data even if files already exist")
    parser.add_argument(
        "--dry-run",
        type=str,
        metavar="OUTPUT_DIR",
        help="Preview both run plans without executing queries",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    run_example(
        scale_factor=args.scale,
        force_regenerate=args.force,
        dry_run_output=Path(args.dry_run) if args.dry_run else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
