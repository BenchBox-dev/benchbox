import json
from html import escape
from pathlib import Path

import click
from rich.text import Text

from benchbox.cli.shared import console
from benchbox.core.query_plans.comparison import (
    ENGINES_DIFFER_WARNING,
    compare_query_plans,
    format_similarity,
    generate_plan_comparison_summary,
    results_report_rows_read,
    scan_information,
    scan_information_lines,
)
from benchbox.core.query_plans.visualization import render_comparison
from benchbox.core.results.loader import find_plan_execution, iter_query_results, load_result_file
from benchbox.core.results.plan_diagnostics import (
    VERSION_CAUSE,
    not_comparable_causes,
    plan_failure_warnings,
    run_plan_failures,
)
from benchbox.core.results.tpcdi_audit import LEGACY_TPCDI_REFUSAL, legacy_tpcdi_note


@click.command(
    "compare-plans",
    hidden=True,
    deprecated=True,
    help=("Compare query plans between benchmark runs. Deprecated; use `benchbox compare --include-plans`."),
)
@click.option("--run1", "run1_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--run2", "run2_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--query-id", help="Query ID to compare")
@click.option(
    "--output", "output_format", type=click.Choice(["text", "json", "html"], case_sensitive=False), default="text"
)
@click.option("--output-file", "output_file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--threshold", type=float, default=0.0)
@click.option("--summary", "show_summary", is_flag=True)
@click.option("--regression-threshold", type=float, default=20.0)
@click.pass_context
def compare_plans(
    ctx, run1_path, run2_path, query_id, output_format, output_file, threshold, show_summary, regression_threshold
):
    try:
        results1, _ = load_result_file(run1_path)
        results2, _ = load_result_file(run2_path)
        if legacy_tpcdi_note(results1) or legacy_tpcdi_note(results2):
            raise ValueError(LEGACY_TPCDI_REFUSAL)
        for load_error in _plans_load_errors(results1, results2):
            click.echo(f"Warning: plans file exists but failed to load: {load_error}", err=True)
        runs = {"run 1": results1, "run 2": results2}
        if show_summary:
            for warning in plan_failure_warnings(runs):
                click.echo(warning, err=True)
            _run_summary_mode(results1, results2, output_format, output_file, regression_threshold)
            return

        query_ids = _resolve_query_ids(query_id, results1, results2, ctx)
        failure_warnings = plan_failure_warnings(runs, query_ids)
        for warning in failure_warnings:
            click.echo(warning, err=True)
        comparisons = _build_comparisons(query_ids, results1, results2, threshold, query_id)
        if not comparisons:
            if threshold > 0.0 and any(_has_plan_pair(results1, results2, qid) for qid in query_ids):
                console.print(f"[green]Success:[/green] All queries have similarity >= {threshold:.1%}")
            elif failure_warnings and output_format == "json":
                click.echo("No plans available for comparison", err=True)
            else:
                console.print("[yellow]No plans available for comparison[/yellow]")
            return
        _emit_comparisons(comparisons, output_format, output_file, query_id, results1, results2)
    except FileNotFoundError as e:
        console.print(f"[red]Error:[/red] Results file not found: {e.filename}")
        ctx.exit(1)
    except json.JSONDecodeError as e:
        console.print(f"[red]Error:[/red] Invalid JSON in results file: {e}")
        ctx.exit(1)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        if ctx.obj and ctx.obj.get("verbose"):
            raise
        ctx.exit(1)


def _run_summary_mode(
    results1, results2, output_format: str, output_file: Path | None, regression_threshold: float
) -> None:
    summary = generate_plan_comparison_summary(results1, results2, regression_threshold_pct=regression_threshold)
    errors = _plans_load_errors(results1, results2)
    writers = {
        "json": lambda: _output_summary_json(summary, return_string=output_file is not None, load_errors=errors),
        "html": lambda: _output_summary_html(summary, load_errors=errors),
        "text": lambda: _output_summary_text(summary, return_string=output_file is not None, load_errors=errors),
    }
    output = writers[output_format]()
    if output_file and output is not None:
        output_file.write_text(output, encoding="utf-8")
        console.print(f"[green]Report written to:[/green] {output_file}")


def _plans_load_errors(results1, results2) -> list[str]:
    return [error for results in (results1, results2) if (error := getattr(results, "plans_load_error", None))]


def _has_plan_pair(results1, results2, query_id: str) -> bool:
    return all((find_plan_execution(results, query_id) or {}).get("query_plan") for results in (results1, results2))


def _collect_query_ids(results) -> set[str]:
    return {str(qr["query_id"]) for qr in iter_query_results(results) if qr.get("query_id") is not None}


def _resolve_query_ids(query_id: str | None, results1, results2, ctx) -> list[str]:
    if query_id:
        return [query_id]
    common = sorted(_collect_query_ids(results1) & _collect_query_ids(results2))
    if not common:
        console.print("[yellow]Warning:[/yellow] No common queries found between runs")
        ctx.exit(1)
    return common


def _build_comparisons(
    query_ids: list[str], results1, results2, threshold: float, explicit_query_id: str | None
) -> list:
    comparisons = []
    for qid in query_ids:
        exec1 = find_plan_execution(results1, qid)
        exec2 = find_plan_execution(results2, qid)
        if not exec1 or not exec2:
            _warn_if_explicit(explicit_query_id, f"Query '{qid}' not found in both runs")
            continue
        plan1 = exec1.get("query_plan")
        plan2 = exec2.get("query_plan")
        if not plan1 or not plan2:
            if not (run_plan_failures(results1, qid) or run_plan_failures(results2, qid)):
                _warn_if_explicit(explicit_query_id, f"Query '{qid}' missing plan in one or both runs")
            continue
        comparison = compare_query_plans(plan1, plan2)
        if not results_report_rows_read(results1, results2):
            comparison.rows_read = None
        if (
            explicit_query_id
            or not comparison.comparable
            or comparison.similarity.overall_similarity < threshold
            or threshold == 0.0
        ):
            comparisons.append((qid, comparison))
    return comparisons


def _warn_if_explicit(explicit_query_id: str | None, message: str) -> None:
    if explicit_query_id:
        console.print(f"[yellow]Warning:[/yellow] {message}")


def _emit_comparisons(comparisons, output_format, output_file, explicit_query_id, results1, results2) -> None:
    writers = {
        "json": lambda: _output_json(comparisons, return_string=output_file is not None),
        "html": lambda: _output_html(comparisons, explicit_query_id is not None, results1, results2),
        "text": lambda: _output_text(comparisons, explicit_query_id is not None, return_string=output_file is not None),
    }
    output = writers[output_format]()
    if output_file and output is not None:
        output_file.write_text(output, encoding="utf-8")
        console.print(f"[green]Report written to:[/green] {output_file}")


def _output_text(comparisons: list, single_query: bool, return_string: bool = False) -> str | None:
    if single_query:
        comparison = comparisons[0][1]
        rendered = str(render_comparison(comparison)) if comparison.comparable else comparison.summary
        rendered = "\n".join([rendered, *_scan_lines(comparisons)])
        console.print(Text(rendered)) if not return_string else None
        return rendered if return_string else None

    lines = ["Query Plan Comparison Summary", "Query  Similarity  Type  Prop  Struct  Status"]
    for query_id, comparison in comparisons:
        sim = comparison.similarity
        if not comparison.comparable:
            lines.append(f"{query_id}  -  -  -  -  Not comparable")
            continue
        lines.append(
            f"{query_id}  {format_similarity(sim.overall_similarity)}  "
            f"{sim.type_mismatches or '-'}  {sim.property_mismatches or '-'}  "
            f"{sim.structure_mismatches or '-'}  {_status_label(sim.overall_similarity)}"
        )
    if scan_lines := _scan_lines(comparisons):
        lines.extend(["", *scan_lines])
    lines.extend(["", f"Summary: {len(comparisons)} queries compared"])
    output = "\n".join(lines)
    if return_string:
        return output
    console.print(output)
    return None


def _scan_lines(comparisons: list) -> list[str]:
    return [
        line
        for query_id, comparison in comparisons
        for line in scan_information_lines(query_id, scan_information(comparison))
    ]


def _summary_scan_lines(summary) -> list[str]:
    return [
        line
        for change in summary.structural_differences
        for line in scan_information_lines(change.query_id, scan_information(change))
    ]


def _html_paragraphs(lines: list[str]) -> str:
    return "".join(f"<p>{escape(line)}</p>" for line in lines)


def _status_label(similarity: float) -> str:
    labels = ((0.95, "Nearly Identical"), (0.75, "Very Similar"), (0.50, "Somewhat Similar"), (0.0, "Different"))
    return next(label for cutoff, label in labels if similarity >= cutoff)


def _output_json(comparisons: list, return_string: bool = False) -> str | None:
    output = [
        {
            "query_id": query_id,
            "comparable": comparison.comparable,
            "plans_identical": comparison.plans_identical,
            "fingerprints_match": comparison.fingerprints_match,
            "similarity": {
                "overall": comparison.similarity.overall_similarity,
                "structural": comparison.similarity.structural_similarity,
                "operator": comparison.similarity.operator_similarity,
                "property": comparison.similarity.property_similarity,
            }
            if comparison.comparable
            else None,
            "differences": {
                "type_mismatches": comparison.similarity.type_mismatches,
                "property_mismatches": comparison.similarity.property_mismatches,
                "structure_mismatches": comparison.similarity.structure_mismatches,
            },
            "summary": comparison.summary,
            **scan_information(comparison),
        }
        for query_id, comparison in comparisons
    ]
    if return_string:
        return json.dumps(output, indent=2)
    console.print_json(data=output)
    return None


def _nothing_compared_note(summary) -> str | None:
    if summary.plans_compared or summary.plans_not_comparable:
        return None
    return "No plans were compared; regressions were not checked"


def _output_summary_text(summary, return_string: bool = False, load_errors: list[str] | None = None) -> str | None:
    lines = [
        "PLAN COMPARISON SUMMARY",
        f"Baseline: {summary.baseline_run_id}",
        f"Current: {summary.current_run_id}",
        f"Plans Compared: {summary.plans_compared}",
        f"Unchanged: {summary.plans_unchanged}",
        f"Changed: {summary.plans_changed}",
        f"Not comparable: {summary.plans_not_comparable}",
    ]
    lines.extend(f"Plans file failed to load: {error}" for error in load_errors or [])
    changed = [diff for diff in summary.structural_differences if diff.change_type != "unchanged"]
    if changed:
        lines.append("Structural Differences:")
        lines.extend(
            f"  {diff.query_id}: {diff.change_type} ({_format_similarity(diff.similarity)})\n    {diff.details[:80]}"
            for diff in changed
        )
    lines.extend(_summary_scan_lines(summary))
    if summary.engines_differ:
        lines.append(ENGINES_DIFFER_WARNING)
    if nothing_compared := _nothing_compared_note(summary):
        lines.append(nothing_compared)
    elif summary.plans_not_comparable or not summary.engines_differ:
        regressions = [corr for corr in summary.performance_correlations if corr.is_regression]
        lines.extend(_summary_regression_lines(regressions, summary, _untimed_note(summary)))
    if note := _untimed_note(summary):
        lines.append(note)
    text = "\n".join(lines)
    if return_string:
        return text
    console.print(text)
    return None


def _format_similarity(similarity: float | None) -> str:
    return "n/a" if similarity is None else format_similarity(similarity)


def _not_checked_note(summary) -> str:
    causes = "; ".join(not_comparable_causes(summary.structural_differences)) or VERSION_CAUSE
    return f"Plan regressions not checked for {summary.plans_not_comparable} queries: {causes}"


def _untimed_note(summary) -> str | None:
    untimed = [
        corr.query_id for corr in summary.performance_correlations if corr.plan_changed and corr.perf_change_pct is None
    ]
    return f"Plan regressions not checked, timing unavailable: {', '.join(untimed)}" if untimed else None


def _summary_regression_lines(regressions: list, summary, untimed: str | None = None) -> list[str]:
    if not regressions:
        if summary.plans_not_comparable:
            return [_not_checked_note(summary)]
        return [] if untimed else ["No regressions detected"]
    return [f"REGRESSIONS DETECTED: {len(regressions)}"] + [
        f"  {reg.query_id}: {reg.baseline_time_ms:.2f}ms -> {reg.current_time_ms:.2f}ms (+{reg.perf_change_pct:.1f}%)"
        for reg in regressions
    ]


def _output_summary_json(summary, return_string: bool = False, load_errors: list[str] | None = None) -> str | None:
    data = summary.to_dict()
    if load_errors:
        data["plans_load_errors"] = load_errors
    if return_string:
        return json.dumps(data, indent=2)
    console.print_json(data=data)
    return None


def _output_summary_html(summary, load_errors: list[str] | None = None) -> str:
    body = _html_table(
        ["Query", "Change", "Similarity", "Details"],
        [
            [diff.query_id, diff.change_type, _format_similarity(diff.similarity), diff.details[:80]]
            for diff in summary.structural_differences
            if diff.change_type != "unchanged"
        ],
    )
    body += _html_paragraphs(_summary_scan_lines(summary))
    for error in load_errors or []:
        body += f"<p><strong>Plans file failed to load: {escape(error)}</strong></p>"
    if nothing_compared := _nothing_compared_note(summary):
        body += f"<p><strong>{nothing_compared}</strong></p>"
    if summary.engines_differ:
        body += f"<p>{ENGINES_DIFFER_WARNING}</p>"
    if summary.plans_not_comparable:
        body += f"<p><strong>{escape(_not_checked_note(summary))}</strong></p>"
    if note := _untimed_note(summary):
        body += f"<p><strong>{escape(note)}</strong></p>"
    if regressions := [corr for corr in summary.performance_correlations if corr.is_regression]:
        body += "<h2>Performance Regressions</h2>"
        body += _html_table(
            ["Query", "Baseline (ms)", "Current (ms)", "Change"],
            [
                [
                    reg.query_id,
                    f"{reg.baseline_time_ms:.2f}",
                    f"{reg.current_time_ms:.2f}",
                    f"+{reg.perf_change_pct:.1f}%",
                ]
                for reg in regressions
            ],
        )
    return _html_document("Query Plan Comparison Report", body)


def _output_html(comparisons: list, single_query: bool, results1, results2) -> str:
    body = _html_table(
        ["Query", "Similarity", "Type Diff", "Prop Diff", "Struct Diff", "Status"],
        [
            [query_id, "-", "-", "-", "-", "Not comparable"]
            if not comparison.comparable
            else [
                query_id,
                format_similarity(comparison.similarity.overall_similarity),
                comparison.similarity.type_mismatches or "-",
                comparison.similarity.property_mismatches or "-",
                comparison.similarity.structure_mismatches or "-",
                _status_label(comparison.similarity.overall_similarity),
            ]
            for query_id, comparison in comparisons
        ],
    )
    body += _html_paragraphs(_scan_lines(comparisons))
    return _html_document("Query Plan Comparison", body)


def _html_document(title: str, body: str) -> str:
    style = "body{font-family:sans-serif;margin:40px}td,th{padding:6px}"
    return f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>{title}</title><style>{style}</style></head><body><h1>{title}</h1>{body}</body></html>"


def _html_table(headers: list[str], rows: list[list]) -> str:
    if not rows:
        return ""
    header_html = "".join(f"<th>{header}</th>" for header in headers)
    row_html = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{header_html}</tr></thead><tbody>{row_html}</tbody></table>"
