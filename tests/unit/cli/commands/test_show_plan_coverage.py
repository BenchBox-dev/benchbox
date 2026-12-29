from __future__ import annotations

import importlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from click.testing import CliRunner

from benchbox.core.query_plans.parsers.cedardb import CedarDBQueryPlanParser
from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser
from benchbox.core.results.canonical_json import canonical_json_text
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType, QueryPlanDAG
from benchbox.core.results.schema import build_plans_payload, build_result_payload
from benchbox.mcp.tools.analytics import _get_query_plan_impl
from tests.fixtures.result_dict_fixtures import make_benchmark_results

mod = importlib.import_module("benchbox.cli.commands.show_plan")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _make_results(query_id: str = "q1", has_plan: bool = True):
    plan = SimpleNamespace(to_dict=lambda: {"node": "scan"}) if has_plan else None
    query_result: dict = {"query_id": query_id}
    if plan is not None:
        query_result["query_plan"] = plan
    return make_benchmark_results(query_results=[query_result])


LONG_TABLE_NAME = "lineitem_partition_" * 8


def _write_real_bundle(
    tmp_path: Path,
    query_id: str = "1",
    table_name: str = "lineitem",
    plan: QueryPlanDAG | None = None,
    platform: str = "duckdb",
) -> Path:
    if plan is None:
        root = LogicalOperator(operator_type=LogicalOperatorType.SCAN, operator_id="scan_1", table_name=table_name)
        plan = QueryPlanDAG(query_id=query_id, platform="duckdb", logical_root=root)
    results = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform=platform,
        scale_factor=1.0,
        execution_id="show-plan-real",
        timestamp=datetime(2025, 1, 1, 12, 0, 0),
        duration_seconds=1.0,
        total_queries=1,
        successful_queries=1,
        query_plans_captured=1,
        query_results=[
            {
                "query_id": query_id,
                "status": "SUCCESS",
                "execution_time_ms": 100.0,
                "rows_returned": 4,
                "query_plan": plan,
                "plan_fingerprint": plan.plan_fingerprint,
            }
        ],
    )
    main_path = tmp_path / "r.json"
    main_path.write_text(canonical_json_text(build_result_payload(results)), encoding="utf-8")
    plans_payload = build_plans_payload(results)
    assert plans_payload is not None
    (tmp_path / "r.plans.json").write_text(canonical_json_text(plans_payload), encoding="utf-8")
    return main_path


@pytest.mark.parametrize("platform", ["MotherDuck", "Hardcharger", "GizmoSQL"])
def test_shared_parser_uses_result_platform_for_step_times(tmp_path: Path, platform: str) -> None:
    node = {"operator_name": "TABLE_SCAN", "operator_timing": 0.015, "operator_cardinality": 12}
    plan = DuckDBQueryPlanParser().parse_explain_output("1", json.dumps({"children": [node]}))
    path = _write_real_bundle(tmp_path, plan=plan, platform=platform)
    args = ["--run", str(path), "--query-id", "1"]
    tree = CliRunner().invoke(mod.show_plan, args)
    summary = CliRunner().invoke(mod.show_plan, [*args, "--format", "summary"])
    assert platform.lower() in summary.output.lower()
    for output in (tree.output, _get_query_plan_impl(path, path.name, "1", "tree")["plan_tree"]):
        assert platform.lower() in output.lower()
        assert "actual: rows=12" in output
        assert ("time=15.000 ms (step only, all threads)" in output) == (platform == "GizmoSQL")


def test_cedardb_analyzed_rows_are_not_per_loop(tmp_path: Path) -> None:
    scan = {"operator": "tablescan", "tablename": "t", "cardinality": 499, "analyzePlanCardinality": 12}
    plan = CedarDBQueryPlanParser().parse_explain_output("1", json.dumps({"plan": scan}))
    path = _write_real_bundle(tmp_path, plan=plan, platform="cedardb")
    run = CliRunner().invoke(mod.show_plan, ["--run", str(path), "--query-id", "1", "--no-properties"])
    assert "actual: rows=12" in run.output
    assert "per loop" not in run.output and "time=" not in run.output


def _make_load(results):
    return lambda _p: (results, {})


def _write(path: Path, payload: str = "{}") -> None:
    path.write_text(payload, encoding="utf-8")


def test_show_plan_tree_summary_and_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    p = tmp_path / "r.json"
    _write(p)
    monkeypatch.setattr(mod, "load_result_file", _make_load(_make_results()))
    monkeypatch.setattr(mod, "render_plan", lambda *_a, **_k: "TREE")
    monkeypatch.setattr(mod, "render_summary", lambda *_a, **_k: "SUMMARY")

    r1 = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1", "--format", "tree"])
    assert r1.exit_code == 0
    r2 = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1", "--format", "summary"])
    assert r2.exit_code == 0
    r3 = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1", "--format", "json"])
    assert r3.exit_code == 0
    assert '"node": "scan"' in r3.output


def test_show_plan_uses_load_result_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    p = tmp_path / "r.json"
    _write(p)
    calls = []

    def _spy(path):
        calls.append(path)
        return (_make_results(), {})

    monkeypatch.setattr(mod, "load_result_file", _spy)
    monkeypatch.setattr(mod, "render_plan", lambda *_a, **_k: "TREE")
    CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1"])
    assert len(calls) == 1


def test_show_plan_missing_query_and_plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    p = tmp_path / "r.json"
    _write(p)

    monkeypatch.setattr(mod, "load_result_file", _make_load(_make_results(query_id="q2", has_plan=True)))
    miss_q = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1"])
    assert miss_q.exit_code == 1

    monkeypatch.setattr(mod, "load_result_file", _make_load(_make_results(query_id="q1", has_plan=False)))
    miss_p = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1"])
    assert miss_p.exit_code == 1


def test_show_plan_real_loader_renders_plan_from_bundle(tmp_path: Path) -> None:
    main_path = _write_real_bundle(tmp_path, query_id="1")

    result = CliRunner().invoke(mod.show_plan, ["--run", str(main_path), "--query-id", "1", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert '"logical_root"' in result.output
    assert '"lineitem"' in result.output


def test_show_plan_json_is_parseable_when_node_text_exceeds_console_width(tmp_path: Path) -> None:
    main_path = _write_real_bundle(tmp_path, query_id="1", table_name=LONG_TABLE_NAME)

    result = CliRunner().invoke(mod.show_plan, ["--run", str(main_path), "--query-id", "1", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["logical_root"]["table_name"] == LONG_TABLE_NAME


def test_show_plan_raw_plan_json_is_parseable_when_text_exceeds_console_width(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw = {"platform": "x", "plan_text": LONG_TABLE_NAME}
    results = make_benchmark_results(query_results=[{"query_id": "q1", "query_plan_raw": raw}])
    monkeypatch.setattr(mod, "load_result_file", _make_load(results))
    p = tmp_path / "r.json"
    _write(p)

    result = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == raw


def test_show_plan_reports_corrupt_companion_distinctly_from_no_plan(tmp_path: Path) -> None:
    main_path = _write_real_bundle(tmp_path, query_id="1")
    (tmp_path / "r.plans.json").write_text("{ not valid json", encoding="utf-8")

    result = CliRunner().invoke(mod.show_plan, ["--run", str(main_path), "--query-id", "1"])

    assert result.exit_code == 1
    assert "failed to load" in result.output
    assert "capture-plans" not in result.output


def test_show_plan_no_companion_says_no_plan_captured(tmp_path: Path) -> None:
    main_path = _write_real_bundle(tmp_path, query_id="1")
    (tmp_path / "r.plans.json").unlink()

    result = CliRunner().invoke(mod.show_plan, ["--run", str(main_path), "--query-id", "1"])

    assert result.exit_code == 1
    assert "No query plan captured" in result.output
    assert "capture-plans" in result.output


def test_show_plan_load_error_and_verbose_exception(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    _write(bad, "{bad")
    out = CliRunner().invoke(mod.show_plan, ["--run", str(bad), "--query-id", "q1"])
    assert out.exit_code == 1

    p = tmp_path / "ok.json"
    _write(p)
    monkeypatch.setattr(mod, "load_result_file", _make_load(_make_results(query_id="q1", has_plan=True)))
    monkeypatch.setattr(mod, "render_plan", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    res = CliRunner().invoke(mod.show_plan, ["--run", str(p), "--query-id", "q1"], obj={"verbose": True})
    assert res.exit_code == 1
    assert isinstance(res.exception, RuntimeError)


def test_show_plan_prints_measured_values_from_saved_bundle(tmp_path: Path) -> None:
    with duckdb.connect() as connection:
        raw = connection.execute("EXPLAIN (ANALYZE, FORMAT JSON) SELECT sum(range) FROM range(100)").fetchall()
    plan = DuckDBQueryPlanParser().parse_explain_output("1", raw[0][1])
    main_path = _write_real_bundle(tmp_path, plan=plan)

    result = CliRunner().invoke(mod.show_plan, ["--run", str(main_path), "--query-id", "1"])

    assert result.exit_code == 0, result.output
    assert "actual: rows=100, time=" in result.output


def test_show_plan_keeps_bracketed_plan_text(tmp_path: Path) -> None:
    scan = LogicalOperator(
        operator_type=LogicalOperatorType.SCAN,
        operator_id="scan_1",
        table_name="t",
        filter_expressions=["[col] > 1"],
    )
    root = LogicalOperator(
        operator_type=LogicalOperatorType.AGGREGATE,
        operator_id="agg_1",
        aggregation_functions=["sum(x)"],
        children=[scan],
    )
    main_path = _write_real_bundle(tmp_path, plan=QueryPlanDAG(query_id="1", platform="duckdb", logical_root=root))

    mod = importlib.import_module("benchbox.cli.commands.show_plan")
    result = CliRunner().invoke(mod.show_plan, ["--run", str(main_path), "--query-id", "1"])

    assert result.exit_code == 0, result.output
    assert "aggs=[sum(x)]" in result.output
    assert "filter='[col] > 1'" in result.output
