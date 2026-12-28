from __future__ import annotations

import argparse
from pathlib import Path

from benchbox.core.config import BenchmarkConfig, DatabaseConfig
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.examples import execute_example_dry_run
from benchbox.platforms.duckdb import DuckDBAdapter

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_OUTPUT_ROOT = _PROJECT_ROOT / "benchmark_runs" / "getting_started" / "duckdb"

LAYOUTS = ("unshredded", "envelope", "deep", "mixed", "json", "struct")


def semi_structured_config(scale_factor: float, layout: str, *, force_regenerate: bool) -> BenchmarkConfig:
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


def duckdb_config() -> DatabaseConfig:
    return DatabaseConfig(type="duckdb", name="duckdb_semi_structured", options={"database_path": ":memory:"})


def run_layout(scale_factor: float, layout: str, *, force_regenerate: bool) -> BenchmarkResults:
    return run_benchmark_lifecycle(
        semi_structured_config(scale_factor, layout, force_regenerate=force_regenerate),
        duckdb_config(),
        None,
        platform_adapter=DuckDBAdapter(database_path=":memory:"),
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        output_root=str(_OUTPUT_ROOT / f"semi_structured_{layout}_sf_{scale_factor}"),
    )


def run_example(
    scale_factor: float = 0.01,
    *,
    layout: str = "envelope",
    force_regenerate: bool = False,
    dry_run_output: Path | None = None,
) -> None:
    _OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

    if dry_run_output is not None:
        execute_example_dry_run(
            benchmark_config=semi_structured_config(scale_factor, layout, force_regenerate=force_regenerate),
            database_config=duckdb_config(),
            output_dir=Path(dry_run_output),
            filename_prefix="duckdb_semi_structured",
        )
        return

    results = run_layout(scale_factor, layout, force_regenerate=force_regenerate)
    evidence = (results.execution_metadata or {}).get("semi_structured", {})

    print(f"Semi-Structured benchmark complete on the {layout} layout")
    print(f"Queries executed: {results.total_queries}")
    print(f"Successful queries: {results.successful_queries}")
    print(f"Queries validated against the oracle: {len(evidence.get('validated_queries', []))}")
    print(f"Total execution time (s): {results.total_execution_time:.2f}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Semi-Structured Parquet VARIANT benchmark on DuckDB")
    parser.add_argument("--scale", type=float, default=0.01, help="Scale factor (0.01 = 10,000 events)")
    parser.add_argument("--layout", choices=LAYOUTS, default="envelope", help="Physical layout of the events")
    parser.add_argument("--force", action="store_true", help="Regenerate data even if files already exist")
    parser.add_argument(
        "--dry-run",
        type=str,
        metavar="OUTPUT_DIR",
        help="Preview the run plan without executing queries",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    run_example(
        scale_factor=args.scale,
        layout=args.layout,
        force_regenerate=args.force,
        dry_run_output=Path(args.dry_run) if args.dry_run else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
