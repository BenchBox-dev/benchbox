from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import click

from benchbox.cli.shared import console


def validate_paired_request(s: SimpleNamespace) -> None:
    if s.parsed_benchmark_options.get("pair_widths") and not s.parsed_benchmark_options.get("paired"):
        raise click.UsageError("pair_widths requires --benchmark-option paired=true")
    if s.parsed_benchmark_options.get("paired") is True:
        if not {"standard", "power"}.intersection(s.phases_to_run):
            raise click.UsageError("paired=true requires a power or standard phase")
        if s.iterations is not None and not 1 <= s.iterations <= 20:
            raise click.UsageError("paired=true requires 1 to 20 iterations")
        if s.queries_to_run is not None:
            from benchbox.core.benchmark_loader import get_core_benchmark_class
            from benchbox.core.read_primitives.pairs import select_pairs

            if s.parsed_benchmark_options.get("pair_widths"):
                from benchbox.core.read_primitives.complexity import ANCHORS

                if not set(ANCHORS.values()).intersection(q.casefold() for q in s.queries_to_run):
                    raise click.UsageError("pair_widths requires at least one of: " + ", ".join(ANCHORS.values()))
            try:
                select_pairs(get_core_benchmark_class(s.benchmark), s.queries_to_run)
            except ValueError as exc:
                raise click.UsageError(str(exc)) from exc


def report_pairs(result: Any, benchmark: str, *, quiet: bool) -> None:
    metadata = getattr(result, "execution_metadata", None)
    report = metadata.get("paired_diagnostics") if isinstance(metadata, dict) else None
    if not report:
        if quiet or not getattr(result, "total_queries", None):
            return
        from benchbox.core.hooks.benchmark_hooks import BenchmarkHookRegistry

        if "paired" in BenchmarkHookRegistry.list_option_specs(benchmark):
            console.print("Compare equivalent queries on your next run with --benchmark-option paired=true.")
        return

    if report.get("status") == "failed":
        raise click.ClickException(f"Benchmark saved, but paired diagnostics failed: {report['error_type']}")
    failures = []
    if not quiet:
        console.print(
            "[bold]Paired diagnostics[/bold] (challenge / reference; timing alone does not prove simplification)"
        )
    for case in report["cases"]:
        status = case["correctness"]
        if status not in {"match", "unsupported"}:
            failures.append(case["query_id"])
        if not quiet:
            ratio = case.get("median_ratio")
            timing = f"{ratio:.3f}x" if ratio is not None else "no ratio"
            console.print(
                f"{case['query_id']} / {case['reference_id']}: {status}, {timing}, plans: {case['plan_comparison']}"
            )
    if failures:
        raise click.ClickException("Paired validation failed: " + ", ".join(failures))
