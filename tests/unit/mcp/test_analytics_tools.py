# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import sys
from pathlib import Path

import pytest

from tests.unit.mcp.public_api import get_tool

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _make_analytics_mcp(results_dir: Path):
    from mcp.server.mcpserver import MCPServer

    from benchbox.mcp.tools.analytics import register_analytics_tools

    mcp = MCPServer("test", version="test")
    register_analytics_tools(mcp, results_dir=results_dir)
    return mcp


def _get_tool(mcp, name: str):
    return get_tool(mcp, name)


@pytest.fixture
def analytics_mcp(tmp_path):
    return _make_analytics_mcp(tmp_path)


class TestGetQueryPlanTool:
    def test_invalid_format_returns_error(self, analytics_mcp):
        get_query_plan = _get_tool(analytics_mcp, "get_query_plan")

        result = get_query_plan.fn(result_file="test.json", query_id="1", format="invalid")

        assert "error" in result
        assert result["error_code"] == "VALIDATION_INVALID_FORMAT"

    def test_valid_formats_accepted(self, analytics_mcp):
        get_query_plan = _get_tool(analytics_mcp, "get_query_plan")

        for fmt in ["tree", "json", "summary"]:
            result = get_query_plan.fn(result_file="nonexistent.json", query_id="1", format=fmt)

            if "error" in result:
                assert result["error_code"] != "VALIDATION_INVALID_FORMAT"

    def test_missing_file_returns_error(self, analytics_mcp):
        get_query_plan = _get_tool(analytics_mcp, "get_query_plan")

        result = get_query_plan.fn(result_file="nonexistent_file.json", query_id="1", format="tree")

        assert "error" in result
        assert result["error_code"] == "RESOURCE_NOT_FOUND"


class TestAnalyzeResultsRegressions:
    def test_no_results_directory_returns_no_data(self, tmp_path):
        mcp = _make_analytics_mcp(tmp_path / "nonexistent")
        analyze_results = _get_tool(mcp, "analyze_results")

        result = analyze_results.fn(analysis="regressions")

        assert result["status"] in ["no_data", "insufficient_data"]

    def test_threshold_percent_default(self, analytics_mcp):
        analyze_results = _get_tool(analytics_mcp, "analyze_results")

        result = analyze_results.fn(analysis="regressions")

        assert "status" in result


class TestAnalyzeResultsTrends:
    def test_invalid_metric_returns_error(self, analytics_mcp):
        analyze_results = _get_tool(analytics_mcp, "analyze_results")

        result = analyze_results.fn(analysis="trends", metric="invalid_metric")

        assert "error" in result
        assert result["error_code"] == "VALIDATION_ERROR"

    def test_valid_metrics_accepted(self, analytics_mcp):
        analyze_results = _get_tool(analytics_mcp, "analyze_results")

        for metric in ["geometric_mean", "p50", "p95", "p99", "total_time"]:
            result = analyze_results.fn(analysis="trends", metric=metric)

            if "error" in result:
                assert result.get("error_code") != "VALIDATION_ERROR"

    def test_no_results_returns_no_data(self, tmp_path):
        mcp = _make_analytics_mcp(tmp_path / "nonexistent")
        analyze_results = _get_tool(mcp, "analyze_results")

        result = analyze_results.fn(analysis="trends")

        assert result["status"] in ["no_data", "no_matching_data"]


class TestAnalyzeResultsAggregate:
    def test_invalid_group_by_returns_error(self, analytics_mcp):
        analyze_results = _get_tool(analytics_mcp, "analyze_results")

        result = analyze_results.fn(analysis="aggregate", group_by="invalid")

        assert "error" in result
        assert result["error_code"] == "VALIDATION_ERROR"

    def test_valid_group_by_accepted(self, analytics_mcp):
        analyze_results = _get_tool(analytics_mcp, "analyze_results")

        for group in ["platform", "benchmark", "date"]:
            result = analyze_results.fn(analysis="aggregate", group_by=group)

            if "error" in result:
                assert result.get("error_code") != "VALIDATION_ERROR"


class TestAnalyticsHelperFunctions:
    def test_percentile_calculation(self):
        from benchbox.core.results.metrics import percentile_ms

        data = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]

        assert percentile_ms(data, 0.50) == 5
        assert percentile_ms(data, 0.0) == 1
        assert percentile_ms(data, 1.0) == 10

    def test_percentile_empty_data(self):
        from benchbox.core.results.metrics import percentile_ms

        assert percentile_ms([], 0.50) == 0

    def test_std_dev_calculation(self):
        from benchbox.core.results.metrics import sample_stdev_ms

        data = [2, 4, 4, 4, 5, 5, 7, 9]
        std = sample_stdev_ms(data)

        assert 2.1 < std < 2.2

    def test_std_dev_single_value(self):
        from benchbox.core.results.metrics import sample_stdev_ms

        assert sample_stdev_ms([5]) == 0

    def test_calculate_metric_geometric_mean(self):
        from benchbox.core.results.metrics import calculate_named_metric

        data = [1, 2, 4, 8]
        result = calculate_named_metric(data, "geometric_mean")

        assert 2.8 < result < 2.9

    def test_classify_regression_severity(self):
        from benchbox.core.results.regression_policy import classify_severity as _classify_regression_severity

        assert _classify_regression_severity(150) == "critical"
        assert _classify_regression_severity(75) == "high"
        assert _classify_regression_severity(30) == "medium"
        assert _classify_regression_severity(15) == "low"


def test_plan_variant_selection_separates_first_and_second_run():
    from benchbox.core.results.loader import _index_plan_entries
    from benchbox.mcp.tools.analytics import _plan_runtime_ms, _select_plan_variant

    bucket = {"0:power": {"plan": "first"}, "0:power:2": {"plan": "second"}}
    rows = [
        {"id": "Q1", "stream": 0, "test_type": "power", "run_type": "measurement", "ms": 1.0},
        {"id": "Q1", "stream": 0, "test_type": "power", "run_type": "measurement", "ms": 2.0, "run": 2},
    ]
    data = {"queries": rows}

    entries = _index_plan_entries({"queries": {f"Q1#{key}": value for key, value in bucket.items()}})
    bucket = entries["1"]

    entry, matches = _select_plan_variant(bucket, "0", "power", data, "1")
    assert entry == {"plan": "first"}
    assert _plan_runtime_ms(data, entries, entry, None) == 1.0
    entry, matches = _select_plan_variant(bucket, "0", "power:2", data, "1")
    assert entry == {"plan": "second"}
    assert _plan_runtime_ms(data, entries, entry, None) == 2.0
    entry, matches = _select_plan_variant(bucket, "0", None, data, "1")
    assert entry is None and sorted(matches) == sorted(bucket)


def _write_plan_files(tmp_path: Path, plan_keys: dict[str, str]) -> Path:
    import json

    rows = [
        {"id": "Q1", "stream": 0, "test_type": "power", "run_type": "measurement", "ms": 1.0},
        {"id": "Q1", "stream": 0, "test_type": "power", "run_type": "measurement", "ms": 2.0, "run": 2},
    ]
    result_path = tmp_path / "tpch.json"
    result_path.write_text(json.dumps({"queries": rows}), encoding="utf-8")
    plans = {"queries": {key: {"plan": {"label": label}} for key, label in plan_keys.items()}}
    (tmp_path / "tpch.plans.json").write_text(json.dumps(plans), encoding="utf-8")
    return result_path


@pytest.mark.parametrize("output_format", ["tree", "summary"])
def test_saved_polars_text_plan_is_readable(output_format):
    from benchbox.mcp.tools.analytics import _format_plan_response

    saved = {"platform": "polars-df", "plan_text": 'DF ["o_id"]; PROJECT */1 COLUMNS'}
    response = _format_plan_response(saved, output_format, "1", 1.0)

    assert response["status"] == "success"
    if output_format == "summary":
        assert response["summary"]["scan_count"] == 1
    else:
        assert "Scan" in response["plan_tree"]


class TestPlanRunVariants:
    def test_second_run_selected_by_name(self, tmp_path):
        from benchbox.mcp.tools.analytics import _get_query_plan_impl

        path = _write_plan_files(tmp_path, {"Q1#0:power": "first", "Q1#0:power:2": "second"})
        result = _get_query_plan_impl(path, path.name, "Q1", "json", stream=0, test_type="power:2")

        assert result["plan"] == {"label": "second"}
        assert result["runtime_ms"] == 2.0
        assert "available_variants" not in result

    def test_unnamed_run_returns_first_and_lists_runs(self, tmp_path):
        from benchbox.mcp.tools.analytics import _get_query_plan_impl

        path = _write_plan_files(tmp_path, {"Q1#0:power": "first", "Q1#0:power:2": "second"})
        result = _get_query_plan_impl(path, path.name, "Q1", "json", stream=0, test_type="power")

        assert result["plan"] == {"label": "first"}
        assert result["runtime_ms"] == 1.0
        assert result["available_variants"] == ["0:power", "0:power:2"]

    def test_single_run_response_has_no_variant_field(self, tmp_path):
        from benchbox.mcp.tools.analytics import _get_query_plan_impl

        path = _write_plan_files(tmp_path, {"Q1#0:power": "first"})
        result = _get_query_plan_impl(path, path.name, "Q1", "json", stream=0, test_type="power")

        assert result["plan"] == {"label": "first"}
        assert "available_variants" not in result
