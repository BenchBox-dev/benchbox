from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.cli.commands.compare_plans import _output_summary_html, _output_summary_text
from benchbox.core.query_plans.comparison import generate_plan_comparison_summary
from benchbox.core.results.analytics import _extract_keyed_timings, detect_regressions
from benchbox.core.results.normalizer import NormalizedQuery, representative_query_times
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType, QueryPlanDAG
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

BUNDLES = Path(__file__).parents[4] / "results-data" / "bundles"


def _query(ms: float | None, run_type: str | None = "measurement", test_type: str | None = "power", status="SUCCESS"):
    return NormalizedQuery("14", ms, status=status, run_type=run_type, test_type=test_type)


def _scan(table: str) -> QueryPlanDAG:
    root = LogicalOperator(operator_type=LogicalOperatorType.SCAN, operator_id="scan", table_name=table)
    return QueryPlanDAG(query_id="14", platform="duckdb", logical_root=root)


def _results(platform: str, table: str, times: list[float]):
    rows = [
        {"query_id": "14", "run_type": "warmup", "test_type": "power", "execution_time_ms": 900.0, "status": "SUCCESS"}
    ]
    rows += [
        {"query_id": "14", "run_type": "measurement", "test_type": "power", "execution_time_ms": t, "status": "SUCCESS"}
        for t in times
    ]
    rows[0]["query_plan"] = _scan(table)
    return make_benchmark_results(platform=platform, query_results=rows)


def _published(pattern: str) -> str:
    return str(next(p for p in BUNDLES.rglob(pattern) if p.name.count(".") == 1))


def _bundle(tmp_path: Path, name: str, rows: list[tuple[str, float, str]]) -> str:
    source = json.loads(Path(_published("tpch_sf01_duckdb_sql_20261217_202533_643ac596.json")).read_text("utf-8"))
    source["queries"] = [
        {"id": query, "ms": ms, "rows": 1, "run_type": "measurement", "test_type": kind, "status": "SUCCESS"}
        for query, ms, kind in rows
    ]
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    return str(path)


def _changes(baseline: str, current: str) -> dict:
    return json.loads(_compare(baseline, current, "--format", "json").stdout)["performance_changes"]


def _compare(*args: str):
    return CliRunner().invoke(cli, ["compare", *args])


def test_query_time_is_the_median_of_power_runs() -> None:
    queries = [
        _query(900.0, run_type="warmup"),
        _query(5.0),
        _query(3.0),
        _query(4.0),
        _query(70.0, test_type="throughput"),
    ]
    assert representative_query_times(queries) == {"14": 4.0}


@pytest.mark.parametrize(
    ("queries", "expected"),
    [
        ([_query(900.0, run_type="warmup"), _query(70.0, test_type="throughput")], {"14": 70.0}),
        ([_query(8.0, run_type=None, test_type=None), _query(6.0, run_type=None, test_type=None)], {"14": 7.0}),
        ([_query(900.0, run_type="warmup")], {"14": 900.0}),
        ([_query(1.0, status="FAILED"), _query(5.0)], {"14": 5.0}),
        ([_query(None)], {}),
    ],
)
def test_query_time_falls_back_when_no_power_run_exists(queries, expected) -> None:
    assert representative_query_times(queries) == expected


def test_history_regression_check_uses_the_same_rule() -> None:
    rows = [
        {"id": "14", "ms": ms, "run_type": "measurement", "test_type": kind, "status": "SUCCESS"}
        for ms, kind in ((5.0, "power"), (3.0, "power"), (4.0, "power"), (70.0, "throughput"))
    ]
    assert _extract_keyed_timings({"queries": rows}) == {"14": 4.0}


@pytest.mark.parametrize("failed_ms", [0.1, 900.0])
def test_history_reports_a_newly_failed_query_and_leaves_it_out_of_the_totals(tmp_path: Path, failed_ms: float) -> None:
    source = json.loads(Path(_published("tpch_sf01_duckdb_sql_20261217_202533_643ac596.json")).read_text("utf-8"))
    for name, day, second in (("older", "01", (20.0, "SUCCESS")), ("newer", "02", (failed_ms, "FAILED"))):
        source["run"].update({"id": name, "timestamp": f"2026-01-{day}T00:00:00"})
        source["queries"] = [
            {"id": query, "ms": ms, "rows": 1, "run_type": "measurement", "test_type": "power", "status": status}
            for query, (ms, status) in (("1", (10.0, "SUCCESS")), ("2", second))
        ]
        (tmp_path / f"{name}.json").write_text(json.dumps(source), encoding="utf-8")
    outcome = detect_regressions(tmp_path)
    assert outcome["comparison"]["current"]["file"] == "newer.json"
    assert outcome["failed_queries"] == ["2"]
    assert outcome["improvements"] == outcome["regressions"] == []
    assert outcome["summary"]["total_runtime_delta_percent"] == 0


def test_plan_table_uses_the_median_and_not_the_row_that_holds_the_plan() -> None:
    summary = generate_plan_comparison_summary(
        _results("DuckDB", "orders", [5.0, 3.0, 4.0]), _results("DuckDB", "lineitem", [9.0, 8.0, 7.0])
    )
    timing = summary.performance_correlations[0]
    assert (timing.baseline_time_ms, timing.current_time_ms) == (4.0, 8.0)
    assert timing.is_regression


def test_plan_table_shows_no_time_change_for_a_failed_query() -> None:
    current = _results("DuckDB", "lineitem", [0.1])
    current.query_results[1]["status"] = "FAILED"
    timing = generate_plan_comparison_summary(_results("DuckDB", "orders", [4.0]), current).performance_correlations[0]
    assert (timing.current_time_ms, timing.perf_change_pct, timing.is_regression) == (None, None, False)


def test_plans_from_different_engines_are_never_a_regression() -> None:
    summary = generate_plan_comparison_summary(
        _results("DuckDB", "orders", [4.0]), _results("DataFusion", "lineitem", [40.0])
    )
    assert summary.engines_differ
    assert summary.plans_changed == 1
    assert not summary.performance_correlations[0].is_regression
    for report in (_output_summary_text(summary, return_string=True), _output_summary_html(summary)):
        assert "different engines" in report
        assert "No regressions detected" not in report


def test_both_tables_report_the_median_for_published_results() -> None:
    baseline = _published("tpch_sf01_duckdb_sql_20261206_070853_00cc3d64.json")
    current = _published("tpch_sf01_duckdb_sql_20261217_202533_643ac596.json")
    result = _compare(baseline, current, "--include-plans", "--format", "json")
    comparison = json.loads(result.stdout)
    query = next(q for q in comparison["query_comparisons"] if q["query_id"] == "14")
    plan = next(p for p in comparison["plan_comparison"]["query_plans"] if p["query_id"] == "14")
    assert query["change_percent"] == pytest.approx(-2.88, abs=0.01)
    assert plan["perf_change_pct"] == pytest.approx(query["change_percent"], abs=0.01)


def test_totals_add_up_every_power_run_and_leave_out_streams(tmp_path: Path) -> None:
    power = [("1", 10.0, "power"), ("1", 12.0, "power"), ("2", 20.0, "power"), ("2", 24.0, "power")]
    baseline = _bundle(tmp_path, "baseline", power)
    current = _bundle(tmp_path, "current", [*power, ("1", 900.0, "throughput"), ("2", 900.0, "throughput")])
    changes = _changes(baseline, current)
    assert changes["total_execution_time"]["baseline"] == pytest.approx(0.066)
    assert changes["average_query_time"]["baseline"] == pytest.approx(0.0165)
    assert changes["total_execution_time"]["change_percent"] == 0


def test_a_result_with_more_runs_is_not_a_regression(tmp_path: Path) -> None:
    one = _bundle(tmp_path, "one", [("1", 10.0, "power"), ("2", 20.0, "power")])
    three = _bundle(tmp_path, "three", [("1", 10.0, "power"), ("2", 20.0, "power")] * 3)
    assert _changes(one, three)["total_execution_time"]["change_percent"] == 0
    assert _compare(one, three, "--fail-on-regression", "10%", "--non-interactive").exit_code == 0


def test_missing_plan_note_does_not_break_json(tmp_path: Path) -> None:
    source = Path(_published("tpch_sf001_polars_df_20261217_203221_31559c61.json"))
    copy = tmp_path / source.name
    copy.write_bytes(source.read_bytes())
    result = _compare(str(copy), str(copy), "--include-plans", "--format", "json")
    assert "plan_comparison" not in json.loads(result.stdout)
    assert "No query plans found" in result.stderr


def test_text_plans_are_not_reported_as_missing(tmp_path: Path) -> None:
    source = Path(_published("tpch_sf001_polars_df_20261217_203221_31559c61.json"))
    copy = tmp_path / source.name
    copy.write_bytes(source.read_bytes())
    entry = {"plan": {"platform": "otherengine", "plan_text": "SCAN"}, "plan_format": "text"}
    copy.with_suffix(".plans.json").write_text(json.dumps({"queries": {"Q1": entry}}), encoding="utf-8")
    result = _compare(str(copy), str(copy), "--include-plans")
    assert "Plans were saved as text and cannot be compared" in result.stderr
    assert "--capture-plans" not in result.output
