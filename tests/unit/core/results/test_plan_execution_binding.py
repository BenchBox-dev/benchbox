from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.compare import compare
from benchbox.cli.commands.compare_plans import compare_plans
from benchbox.core.query_plans.comparison import generate_plan_comparison_summary
from benchbox.core.query_plans.visualization import render_plan
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType, QueryPlanDAG
from benchbox.core.results.schema import build_plans_payload
from benchbox.mcp.tools.analytics import _get_query_plan_impl
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _plan(table: str = "lineitem", filters: list[str] | None = None) -> QueryPlanDAG:
    scan = LogicalOperator(
        operator_id="2", operator_type=LogicalOperatorType.SCAN, table_name=table, filter_expressions=filters
    )
    root = LogicalOperator(operator_id="1", operator_type=LogicalOperatorType.SORT, children=[scan])
    return QueryPlanDAG(query_id="Q1", platform="duckdb", logical_root=root, raw_explain_output="test")


def _row(ms: float, iteration: int, plan: QueryPlanDAG | None = None) -> dict:
    row = {
        "query_id": "1",
        "execution_time_ms": ms,
        "status": "SUCCESS",
        "iteration": iteration,
        "stream_id": 0,
        "run_type": "warmup" if iteration == 0 else "measurement",
        "test_type": "power",
    }
    if plan is not None:
        row.update(query_plan=plan, plan_fingerprint=plan.plan_fingerprint)
    return row


def _save(directory: Path, rows: list[dict], **extras) -> Path:
    extras.setdefault("query_plans_captured", sum("query_plan" in row for row in rows))
    result = make_benchmark_results(
        benchmark_name="TPC-H",
        benchmark_id="tpch",
        platform="duckdb",
        query_results=rows,
        total_queries=1,
        successful_queries=1,
        **extras,
    )
    return ResultExporter(output_dir=directory).export_result(result)["json"]


def _companion(path: Path) -> Path:
    return path.with_name(f"{path.stem}.plans.json")


def _iteration_three(directory: Path) -> Path:
    return _save(directory, [_row(9.0, 0), _row(10.0, 1), _row(11.0, 2), _row(12.0, 3, _plan())])


def test_mcp_plan_reports_the_time_of_the_captured_iteration(tmp_path: Path) -> None:
    path = _iteration_three(tmp_path)

    response = _get_query_plan_impl(path, path.name, "1", "json")

    assert response["runtime_ms"] == 12.0


def test_compare_plans_finds_the_plan_on_a_later_iteration(tmp_path: Path) -> None:
    path = _iteration_three(tmp_path)

    run = CliRunner().invoke(
        compare_plans, ["--run1", str(path), "--run2", str(path), "--query-id", "1", "--output", "json"]
    )

    assert '"plans_identical": true' in run.output


@pytest.mark.parametrize(("revisions", "current_ms"), [(({"1": "a"}, {"1": "b"}), 30.0), ((None, None), float("nan"))])
def test_plan_comparison_marks_ineligible_timing_unavailable(revisions, current_ms) -> None:
    baseline, current = (
        make_benchmark_results(benchmark_id="tpch", query_results=[_row(ms, 1, plan)], query_revisions=revision)
        for ms, plan, revision in zip((10.0, current_ms), (_plan("lineitem"), _plan("orders")), revisions, strict=True)
    )

    summary = generate_plan_comparison_summary(baseline, current)

    assert summary.plans_changed == 1
    assert summary.performance_correlations[0].perf_change_pct is None
    assert not summary.performance_correlations[0].is_regression


def _regressed_pair(tmp_path: Path) -> tuple[Path, Path]:
    return (
        _save(tmp_path / "a", [_row(10.0, 1, _plan("lineitem", ["l_tax > 0"]))]),
        _save(tmp_path / "b", [_row(30.0, 1, _plan("lineitem", ["l_tax > 1"]))]),
    )


@pytest.mark.parametrize("output_format", ["text", "json", "markdown", "html"])
def test_similar_plan_regression_survives_the_display_threshold(tmp_path: Path, output_format: str) -> None:
    baseline, current = _regressed_pair(tmp_path)
    args = [str(baseline), str(current), "--include-plans", "--format", output_format]

    shown = CliRunner().invoke(compare, args)
    filtered = CliRunner().invoke(compare, [*args, "--plan-threshold", "0.5"])

    if output_format == "json":
        for run in (shown, filtered):
            assert json.loads(run.stdout)["plan_comparison"]["regressions_detected"] == 1
    else:
        assert ("REGRESSION</td>" if output_format == "html" else "🔴 REGRESSION") in shown.stdout
        assert "plan similarity" in filtered.stdout


@pytest.mark.parametrize("output_format", ["text", "markdown", "html"])
def test_plan_report_gives_no_all_clear_without_timing(tmp_path: Path, output_format: str) -> None:
    baseline = _save(tmp_path / "a", [_row(0.0, 1, _plan("lineitem"))])
    current = _save(tmp_path / "b", [_row(30.0, 1, _plan("orders"))])

    run = CliRunner().invoke(compare, [str(baseline), str(current), "--include-plans", "--format", output_format])

    assert "timing unavailable: 1" in run.stdout
    assert "No plan-correlated regressions" not in run.stdout


@pytest.mark.parametrize("extra", [["--threshold", "0.9"], ["--summary"], ["--summary", "--output", "html"]])
def test_refused_plans_give_no_compare_plans_all_clear(tmp_path: Path, extra: list[str]) -> None:
    baseline, current = _regressed_pair(tmp_path)
    payload = json.loads(_companion(current).read_text(encoding="utf-8"))
    _companion(current).write_text(json.dumps({**payload, "run_id": "other-run"}), encoding="utf-8")
    report = tmp_path / "report"
    if "--summary" in extra:
        extra = [*extra, "--output-file", str(report)]

    run = CliRunner().invoke(compare_plans, ["--run1", str(baseline), "--run2", str(current), *extra])

    assert "failed to load" in run.stderr
    assert "All queries have similarity" not in run.stdout
    if "--summary" in extra:
        content = report.read_text(encoding="utf-8")
        assert "failed to load" in content
        assert "No plans were compared" in content
        assert "No regressions detected" not in content


@pytest.mark.parametrize(("output_format", "start"), [("html", "<!DOCTYPE html>"), ("markdown", "#")])
def test_document_stdout_holds_no_compatibility_notices(tmp_path: Path, output_format: str, start: str) -> None:
    baseline, current = _regressed_pair(tmp_path)

    run = CliRunner().invoke(compare, [str(baseline), str(current), "--format", output_format])

    assert "Note:" in run.stderr or "Warning:" in run.stderr
    assert run.stdout.lstrip().startswith(start)


@pytest.mark.parametrize("threshold", ["10%", "900%"])
def test_json_stdout_is_one_document_with_the_regression_gate(tmp_path: Path, threshold: str) -> None:
    baseline, current = _regressed_pair(tmp_path)

    run = CliRunner().invoke(
        compare, [str(baseline), str(current), "--format", "json", "--fail-on-regression", threshold]
    )

    assert run.exit_code == (3 if threshold == "10%" else 0)
    assert json.loads(run.stdout)["query_comparisons"]
    assert "regression" in run.stderr


def test_compare_reads_each_file_once_and_skips_unrequested_plans(tmp_path: Path, monkeypatch) -> None:
    baseline, current = _regressed_pair(tmp_path)
    opened: list[str] = []
    real_open = open

    def counting_open(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    run = CliRunner().invoke(compare, [str(baseline), str(current), "--format", "json"])

    assert run.exit_code == 0
    assert opened.count(str(baseline)) == 1
    assert opened.count(str(current)) == 1
    assert not [name for name in opened if name.endswith(".plans.json")]


@pytest.mark.parametrize(
    "operator",
    [
        {"filter_expressions": ["l_shipdate <= CAST('1998-09-02' AS DATE) AND l_tax > 0"]},
        {"aggregation_functions": ["sum(l_extendedprice * (1 - l_discount))", "avg(l_quantity)"]},
    ],
)
def test_long_properties_are_printed(operator) -> None:
    plan = _plan()
    for name, value in operator.items():
        setattr(plan.logical_root, name, value)

    tree = render_plan(plan)

    assert all(text in tree for values in operator.values() for text in values)


def test_group_keys_projection_limit_and_offset_are_printed() -> None:
    plan = _plan()
    plan.logical_root.group_by_keys = ["l_returnflag"]
    plan.logical_root.projection_expressions = ["l_linestatus"]
    plan.logical_root.limit_count = 7
    plan.logical_root.offset_count = 3

    tree = render_plan(plan)

    assert all(text in tree for text in ("l_returnflag", "l_linestatus", "Limit: 7", "Offset: 3"))


@pytest.mark.parametrize("companion_run_id", ["other-run", None])
def test_companion_from_another_run_is_refused(tmp_path: Path, companion_run_id: str | None) -> None:
    path = _iteration_three(tmp_path)
    payload = json.loads(_companion(path).read_text(encoding="utf-8"))
    payload["run_id"] = companion_run_id
    _companion(path).write_text(json.dumps(payload), encoding="utf-8")

    result, _ = load_result_file(path)
    response = _get_query_plan_impl(path, path.name, "1", "json")

    attached = any(row.get("query_plan") for row in result.query_results)
    assert attached is (companion_run_id is None)
    assert bool(result.plans_load_error) is (companion_run_id is not None)
    assert (response.get("status") == "success") is (companion_run_id is None)


def test_failure_only_companion_survives_save_load_save(tmp_path: Path) -> None:
    errors = [
        {
            "query_id": "1",
            "error": "EXPLAIN failed",
            "reason": "timeout",
            "stream_id": 0,
            "iteration": 2,
            "test_type": "power",
            "run": 2,
        }
    ]
    path = _save(tmp_path, [_row(10.0, 1)], plan_capture_errors=errors, plan_capture_failures=1)
    saved = json.loads(_companion(path).read_text(encoding="utf-8"))

    result, _ = load_result_file(path)

    assert build_plans_payload(result)["errors"] == saved["errors"] == errors
