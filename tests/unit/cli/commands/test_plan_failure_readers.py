from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.compare import compare
from benchbox.cli.commands.compare_plans import compare_plans
from benchbox.cli.commands.show_plan import show_plan
from benchbox.core.query_plans.comparison import QueryPlanChange
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.plan_diagnostics import not_comparable_causes, plan_failures
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType, QueryPlanDAG
from benchbox.mcp.tools.analytics import _get_query_plan_impl
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SECRET = "password=hunter2 at /srv/private"


def _row(query_id: str, stream: int, plan: QueryPlanDAG | None = None) -> dict:
    row = {
        "query_id": query_id,
        "execution_time_ms": 5.0,
        "status": "SUCCESS",
        "rows_returned": 1,
        "stream_id": stream,
        "test_type": "throughput",
        "run_type": "measurement",
        "iteration": 1,
    }
    if plan:
        row |= {"query_plan": plan, "plan_fingerprint": plan.plan_fingerprint}
    return row


def _error(query_id: str, stream: int, reason: str) -> dict:
    return {"query_id": query_id, "reason": reason, "message": SECRET, "stream_id": stream, "iteration": 1}


def _bundle(directory: Path, rows: list[dict], errors: list[dict], captured: int = 0) -> Path:
    results = make_benchmark_results(
        benchmark_id="plan-failures",
        total_queries=len(rows),
        successful_queries=len(rows),
        query_plans_captured=captured,
        plan_capture_failures=len(errors),
        plan_capture_errors=errors,
        query_results=rows,
    )
    return ResultExporter(output_dir=directory).export_result(results, ["json"])["json"]


def _plan() -> QueryPlanDAG:
    return QueryPlanDAG(
        query_id="2",
        platform="duckdb",
        logical_root=LogicalOperator(operator_id="scan_1", operator_type=LogicalOperatorType.SCAN, table_name="t"),
    )


@pytest.fixture
def mixed(tmp_path: Path) -> Path:
    plan = _plan()
    rows = [_row("1", 0), _row("2", 0, plan), _row("2", 1)]
    errors = [_error("1", 0, "not_supported"), _error("2", 1, "explain_failed")]
    return _bundle(tmp_path, rows, errors, captured=1)


@pytest.mark.parametrize("output_format", ["tree", "json"])
def test_show_plan_reports_stored_reason_without_diagnostics(mixed, output_format):
    result = CliRunner().invoke(show_plan, ["--run", str(mixed), "--query-id", "1", "--format", output_format])

    assert result.exit_code == 1
    text = " ".join(result.output.split())
    assert "not supported on this platform" in text
    assert "--capture-plans" not in text
    assert "hunter2" not in text
    if output_format == "json":
        assert result.stdout == ""


def test_compare_plans_json_stays_clean_when_only_failures(mixed):
    result = CliRunner().invoke(
        compare_plans, ["--run1", str(mixed), "--run2", str(mixed), "--query-id", "1", "--output", "json"]
    )

    assert result.exit_code == 0
    assert result.stdout == ""
    assert "not supported on this platform" in result.stderr
    assert "hunter2" not in result.output


def test_compare_include_plans_reports_reason_instead_of_capture_advice(tmp_path):
    path = _bundle(tmp_path, [_row("1", 0)], [_error("1", 0, "explain_failed")])

    result = CliRunner().invoke(compare, [str(path), str(path), "--include-plans"])

    assert "refused or failed" in result.stderr
    assert "--capture-plans" not in result.stderr
    assert "hunter2" not in result.output


def test_mcp_failed_stream_is_not_replaced_by_captured_stream(mixed):
    failed = _get_query_plan_impl(mixed, mixed.name, "2", "json", stream=1)
    captured = _get_query_plan_impl(mixed, mixed.name, "2", "json", stream=0)

    assert failed["status"] == "no_plan"
    assert [(f["reason"], f["stream_id"]) for f in failed["capture_failures"]] == [("explain_failed", 1)]
    assert "hunter2" not in json.dumps(failed)
    assert captured["status"] == "success"


def test_mcp_refuses_failures_from_another_run(mixed):
    companion = mixed.with_suffix("").with_suffix(".plans.json")
    payload = json.loads(companion.read_text(encoding="utf-8"))
    companion.write_text(json.dumps(payload | {"run_id": "other-run"}), encoding="utf-8")

    result = _get_query_plan_impl(mixed, mixed.name, "1", "json")

    assert result.get("error")
    assert "capture_failures" not in result


def test_failures_of_other_streams_and_iterations_do_not_apply():
    rows = [{"stream_id": 0, "iteration": 2, "run_type": "measurement"}]
    errors = [
        _error("1", 1, "timeout") | {"iteration": 2},
        _error("1", 0, "parse_error"),
        {"query_id": "1", "error": SECRET},
    ]

    assert [failure["reason"] for failure in plan_failures(errors, "Q1", rows)] == ["capture_failed"]


def test_not_comparable_causes_use_stored_details():
    details = [
        "Plans are not comparable: fingerprint version 2 vs 3; capture both runs with the same BenchBox version",
        "Plans are not comparable: nested plan is incomplete",
    ]
    changes = [QueryPlanChange("1", "not_comparable", None, detail) for detail in details]

    assert not_comparable_causes(changes) == [
        "plans come from different BenchBox versions",
        "nested plan is incomplete",
    ]
