# Copyright 2026 Joe Harris / BenchBox Project

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.comparison.plotter import UnifiedComparisonPlotter
from benchbox.core.comparison.suite import UnifiedBenchmarkSuite, run_unified_comparison
from benchbox.core.comparison.types import (
    PlatformType,
    UnifiedBenchmarkConfig,
    UnifiedPlatformResult,
    UnifiedQueryResult,
)
from benchbox.utils.path_utils import get_benchmark_runs_datagen_path

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _qr(query_id: str, platform: str, mean_ms: float, status: str = "SUCCESS") -> UnifiedQueryResult:
    return UnifiedQueryResult(
        query_id=query_id,
        platform=platform,
        platform_type=PlatformType.SQL,
        mean_time_ms=mean_ms,
        status=status,
    )


def _pr(platform: str, geomean: float, total: float = 0.0, success_rate: float = 100.0) -> UnifiedPlatformResult:
    return UnifiedPlatformResult(
        platform=platform,
        platform_type=PlatformType.SQL,
        geometric_mean_ms=geomean,
        total_time_ms=total,
        success_rate=success_rate,
    )


def _pr_with_queries(platform: str, query_ids_ms: dict) -> UnifiedPlatformResult:
    qrs = [_qr(qid, platform, ms) for qid, ms in query_ids_ms.items()]
    suite = UnifiedBenchmarkSuite()
    return suite._build_platform_result(platform, PlatformType.SQL, qrs)


class TestUnifiedBenchmarkSuiteInit:
    def test_default_config_created(self):
        suite = UnifiedBenchmarkSuite()
        assert suite.config is not None
        assert suite.config.platform_type == PlatformType.AUTO
        assert suite.config.benchmark == "tpch"

    def test_custom_config_stored(self):
        config = UnifiedBenchmarkConfig(platform_type=PlatformType.SQL, scale_factor=1.0)
        suite = UnifiedBenchmarkSuite(config=config)
        assert suite.config is config
        assert suite.config.scale_factor == 1.0


class TestGetAvailablePlatforms:
    def test_returns_sql_platforms(self):
        suite = UnifiedBenchmarkSuite()
        with (
            patch("benchbox.core.comparison.suite.UnifiedBenchmarkSuite.get_available_platforms") as mock_method,
        ):
            mock_method.return_value = ["duckdb", "sqlite"]
            result = suite.get_available_platforms(PlatformType.SQL)
        with (
            patch("benchbox.platforms.list_available_platforms", return_value=["duckdb", "sqlite"]),
            patch("benchbox.platforms.list_available_dataframe_platforms", return_value={}),
        ):
            result = suite.get_available_platforms(PlatformType.SQL)
            assert "duckdb" in result

    def test_returns_dataframe_platforms(self):
        suite = UnifiedBenchmarkSuite()
        with (
            patch("benchbox.platforms.list_available_platforms", return_value=[]),
            patch(
                "benchbox.platforms.list_available_dataframe_platforms",
                return_value={"polars-df": True, "pandas-df": False},
            ),
        ):
            result = suite.get_available_platforms(PlatformType.DATAFRAME)
            assert "polars-df" in result
            assert "pandas-df" not in result

    def test_returns_all_platforms_when_none_type(self):
        suite = UnifiedBenchmarkSuite()
        with (
            patch("benchbox.platforms.list_available_platforms", return_value=["duckdb"]),
            patch(
                "benchbox.platforms.list_available_dataframe_platforms",
                return_value={"polars-df": True},
            ),
        ):
            result = suite.get_available_platforms(None)
            assert "duckdb" in result
            assert "polars-df" in result


class TestRunComparison:
    def test_raises_on_empty_platforms(self):
        suite = UnifiedBenchmarkSuite()
        with pytest.raises(ValueError, match="At least one"):
            suite.run_comparison([])

    def test_routes_to_sql_comparison(self):
        config = UnifiedBenchmarkConfig(platform_type=PlatformType.SQL)
        suite = UnifiedBenchmarkSuite(config=config)
        with patch.object(suite, "_run_sql_comparison", return_value=[]) as mock_sql:
            suite.run_comparison(["duckdb"])
            mock_sql.assert_called_once_with(["duckdb"], None)

    def test_routes_to_dataframe_comparison(self):
        config = UnifiedBenchmarkConfig(platform_type=PlatformType.DATAFRAME)
        suite = UnifiedBenchmarkSuite(config=config)
        with patch.object(suite, "_run_dataframe_comparison", return_value=[]) as mock_df:
            suite.run_comparison(["polars-df"])
            mock_df.assert_called_once_with(["polars-df"], None)

    def test_auto_detects_sql(self):
        config = UnifiedBenchmarkConfig(platform_type=PlatformType.AUTO)
        suite = UnifiedBenchmarkSuite(config=config)
        with patch.object(suite, "_run_sql_comparison", return_value=[]) as mock_sql:
            suite.run_comparison(["duckdb", "sqlite"])
            mock_sql.assert_called_once()

    def test_auto_detects_dataframe(self):
        config = UnifiedBenchmarkConfig(platform_type=PlatformType.AUTO)
        suite = UnifiedBenchmarkSuite(config=config)
        with patch.object(suite, "_run_dataframe_comparison", return_value=[]) as mock_df:
            suite.run_comparison(["polars-df"])
            mock_df.assert_called_once()

    def test_raises_on_mixed_platform_types(self):
        config = UnifiedBenchmarkConfig(platform_type=PlatformType.AUTO)
        suite = UnifiedBenchmarkSuite(config=config)
        with pytest.raises(ValueError, match="Mixed platform types"):
            suite.run_comparison(["duckdb", "polars-df"])


class TestRunSqlComparison:
    def test_collects_results_for_each_platform(self):
        suite = UnifiedBenchmarkSuite()
        mock_result = _pr("duckdb", geomean=100.0)
        with patch.object(suite, "_benchmark_sql_platform", return_value=mock_result):
            results = suite._run_sql_comparison(["duckdb"])
        assert len(results) == 1
        assert results[0].platform == "duckdb"

    def test_captures_exception_as_error_result(self):
        suite = UnifiedBenchmarkSuite()
        with patch.object(suite, "_benchmark_sql_platform", side_effect=RuntimeError("boom")):
            results = suite._run_sql_comparison(["bad-platform"])
        assert len(results) == 1
        assert results[0].query_results[0].status == "ERROR"
        assert "boom" in results[0].query_results[0].error_message


class TestBuildPlatformResult:
    def test_calculates_geometric_mean(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 100.0), _qr("Q2", "duckdb", 400.0)]
        result = suite._build_platform_result("duckdb", PlatformType.SQL, qrs)
        expected_geomean = math.exp((math.log(100.0) + math.log(400.0)) / 2)
        assert abs(result.geometric_mean_ms - expected_geomean) < 0.01

    def test_calculates_total_time(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 150.0), _qr("Q2", "duckdb", 250.0)]
        result = suite._build_platform_result("duckdb", PlatformType.SQL, qrs)
        assert result.total_time_ms == 400.0

    def test_excludes_error_queries_from_geomean(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 100.0), _qr("Q2", "duckdb", 0.0, status="ERROR")]
        result = suite._build_platform_result("duckdb", PlatformType.SQL, qrs)
        assert result.success_rate == 50.0

    def test_empty_query_results(self):
        suite = UnifiedBenchmarkSuite()
        result = suite._build_platform_result("duckdb", PlatformType.SQL, [])
        assert result.geometric_mean_ms == 0.0
        assert result.success_rate == 0.0

    def test_zero_mean_times_excluded_from_geomean(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 0.0)]
        result = suite._build_platform_result("duckdb", PlatformType.SQL, qrs)
        assert result.geometric_mean_ms == 0.0


class TestGetSummary:
    def test_raises_on_empty_results(self):
        suite = UnifiedBenchmarkSuite()
        with pytest.raises(ValueError, match="No results"):
            suite.get_summary([])

    def test_identifies_fastest_slowest(self):
        suite = UnifiedBenchmarkSuite()
        results = [_pr("duckdb", geomean=100.0), _pr("sqlite", geomean=500.0)]
        summary = suite.get_summary(results)
        assert summary.fastest_platform == "duckdb"
        assert summary.slowest_platform == "sqlite"
        assert abs(summary.speedup_ratio - 5.0) < 0.01

    def test_handles_no_geomeans(self):
        suite = UnifiedBenchmarkSuite()
        results = [_pr("duckdb", geomean=0.0), _pr("sqlite", geomean=0.0)]
        summary = suite.get_summary(results)
        assert summary.speedup_ratio is None
        assert summary.fastest_platform is None
        assert summary.slowest_platform is None
        assert summary.is_comparable is False
        assert summary.total_queries == 0

    def test_finds_query_winners(self):
        suite = UnifiedBenchmarkSuite()
        qr1 = _qr("Q1", "duckdb", 100.0)
        qr2 = _qr("Q1", "sqlite", 300.0)
        pr1 = UnifiedPlatformResult("duckdb", PlatformType.SQL, [qr1], geometric_mean_ms=100.0)
        pr2 = UnifiedPlatformResult("sqlite", PlatformType.SQL, [qr2], geometric_mean_ms=300.0)
        summary = suite.get_summary([pr1, pr2])
        assert summary.query_winners.get("Q1") == "duckdb"

    def test_total_queries_count(self):
        suite = UnifiedBenchmarkSuite()
        qrs1 = [_qr(f"Q{i}", "duckdb", float(i * 10)) for i in range(1, 4)]
        qrs2 = [_qr(f"Q{i}", "sqlite", float(i * 20)) for i in range(1, 4)]
        pr1 = UnifiedPlatformResult("duckdb", PlatformType.SQL, qrs1, geometric_mean_ms=20.0)
        pr2 = UnifiedPlatformResult("sqlite", PlatformType.SQL, qrs2, geometric_mean_ms=40.0)
        summary = suite.get_summary([pr1, pr2])
        assert summary.total_queries == 3


class TestExportResults:
    def _make_results(self):
        qrs = [_qr("Q1", "duckdb", 100.0)]
        return [UnifiedPlatformResult("duckdb", PlatformType.SQL, qrs, geometric_mean_ms=100.0)]

    def test_exports_json_format(self, tmp_path):
        suite = UnifiedBenchmarkSuite()
        results = self._make_results()
        out = suite.export_results(results, tmp_path / "results.json", format="json")
        assert out.exists()
        data = json.loads(out.read_text())
        assert "results" in data
        assert data["benchmark_suite"] == "unified_comparison"

    def test_exports_markdown_format(self, tmp_path):
        suite = UnifiedBenchmarkSuite()
        results = self._make_results()
        out = suite.export_results(results, tmp_path / "report.md", format="markdown")
        assert out.exists()
        content = out.read_text()
        assert "# Platform Comparison Report" in content

    def test_exports_text_format(self, tmp_path):
        suite = UnifiedBenchmarkSuite()
        results = self._make_results()
        out = suite.export_results(results, tmp_path / "report.txt", format="text")
        assert out.exists()
        content = out.read_text()
        assert "PLATFORM COMPARISON RESULTS" in content

    def test_raises_on_unsupported_format(self, tmp_path):
        suite = UnifiedBenchmarkSuite()
        results = self._make_results()
        with pytest.raises(ValueError, match="Unsupported export format"):
            suite.export_results(results, tmp_path / "out.xyz", format="xyz")

    def test_creates_parent_directories(self, tmp_path):
        suite = UnifiedBenchmarkSuite()
        results = self._make_results()
        nested = tmp_path / "a" / "b" / "c" / "out.json"
        suite.export_results(results, nested, format="json")
        assert nested.exists()


class TestGenerateMarkdownReport:
    def test_includes_platform_table(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 50.0), _qr("Q1", "sqlite", 200.0)]
        pr1 = UnifiedPlatformResult("duckdb", PlatformType.SQL, [qrs[0]], geometric_mean_ms=50.0)
        pr2 = UnifiedPlatformResult("sqlite", PlatformType.SQL, [qrs[1]], geometric_mean_ms=200.0)
        report = suite._generate_markdown_report([pr1, pr2])
        assert "Platform" in report
        assert "duckdb" in report
        assert "sqlite" in report

    def test_includes_query_winners_section(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 50.0)]
        pr = UnifiedPlatformResult("duckdb", PlatformType.SQL, qrs, geometric_mean_ms=50.0)
        report = suite._generate_markdown_report([pr])
        assert "Query Winners" in report


class TestGenerateTextReport:
    def test_includes_headers(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 100.0)]
        pr = UnifiedPlatformResult("duckdb", PlatformType.SQL, qrs, geometric_mean_ms=100.0)
        report = suite._generate_text_report([pr])
        assert "PLATFORM COMPARISON RESULTS" in report
        assert "duckdb" in report
        assert "Fastest" in report


class TestRunDataframeComparison:
    def test_delegates_to_dataframe_suite(self):
        suite = UnifiedBenchmarkSuite()

        fake_qr = SimpleNamespace(
            query_id="Q1",
            platform="polars-df",
            iterations=3,
            execution_times_ms=[100.0, 110.0, 90.0],
            mean_time_ms=100.0,
            std_time_ms=10.0,
            min_time_ms=90.0,
            max_time_ms=110.0,
            memory_peak_mb=0.0,
            rows_returned=100,
            status="SUCCESS",
            error_message=None,
        )
        fake_result = SimpleNamespace(
            platform="polars-df",
            query_results=[fake_qr],
            total_time_ms=100.0,
            geometric_mean_ms=100.0,
            success_rate=100.0,
        )

        mock_df_suite = MagicMock()
        mock_df_suite.run_comparison.return_value = [fake_result]

        with patch(
            "benchbox.core.dataframe.benchmark_suite.DataFrameBenchmarkSuite",
            return_value=mock_df_suite,
        ):
            results = suite._run_dataframe_comparison(["polars-df"], data_dir="/tmp/data")

        assert len(results) == 1
        assert results[0].platform == "polars-df"
        assert results[0].platform_type == PlatformType.DATAFRAME

    @pytest.mark.parametrize("completed", [0, 1, 2])
    def test_a_query_that_fails_in_a_later_iteration_reports_no_summary_timing(self, tmp_path, completed):
        from benchbox.core.dataframe.benchmark_suite import DataFrameBenchmarkSuite

        outcomes = [[1], *[[1]] * completed, RuntimeError("out of memory")]
        query = MagicMock(execute=MagicMock(side_effect=outcomes))
        config = UnifiedBenchmarkConfig(query_ids=["Q1"], warmup_iterations=1, benchmark_iterations=3)

        with (
            patch.object(DataFrameBenchmarkSuite, "_create_context", return_value=MagicMock()),
            patch("benchbox.core.dataframe.benchmark_suite.QueryRegistry.get", return_value=query),
        ):
            (platform,) = UnifiedBenchmarkSuite(config)._run_dataframe_comparison(["pandas-df"], data_dir=tmp_path)

        reported = platform.query_results[0].to_dict()
        assert reported["status"] == "ERROR"
        assert len(reported["execution_times_ms"]) == completed
        assert [reported[f"{name}_time_ms"] for name in ("mean", "std", "min", "max")] == [0.0] * 4
        progress = f"failed after {completed} of 3 measured iterations: " if completed else ""
        assert reported["error_message"] == f"{progress}out of memory"
        assert not platform.completed_every_query

    def test_auto_constructs_data_dir_when_none(self):
        suite = UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig(scale_factor=0.01))
        fake_result = SimpleNamespace(
            platform="polars-df",
            query_results=[],
            total_time_ms=0.0,
            geometric_mean_ms=0.0,
            success_rate=0.0,
        )
        mock_df_suite = MagicMock()
        mock_df_suite.run_comparison.return_value = [fake_result]

        with patch("benchbox.core.dataframe.benchmark_suite.DataFrameBenchmarkSuite", return_value=mock_df_suite):
            suite._run_dataframe_comparison(["polars-df"], data_dir=None)

        call_kwargs = mock_df_suite.run_comparison.call_args[1]
        assert "sf001" in str(call_kwargs.get("data_dir", ""))

    def test_requested_benchmark_selects_the_dataframe_queries_and_data_dir(self):
        suite = UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig(benchmark="tpcds", scale_factor=1.0))
        with patch("benchbox.core.dataframe.benchmark_suite.DataFrameBenchmarkSuite") as df_suite:
            df_suite.return_value.run_comparison.return_value = []
            suite._run_dataframe_comparison(["polars-df"], data_dir=None)

        assert df_suite.call_args.kwargs["config"].benchmark == "tpcds"
        assert df_suite.return_value.run_comparison.call_args.kwargs["data_dir"] == get_benchmark_runs_datagen_path(
            "tpcds", 1.0
        )

    @pytest.mark.parametrize(
        ("existing", "expected"),
        [
            (["ssb_sf001__backend_native"], "ssb_sf001__backend_native"),
            (["ssb_sf001", "ssb_sf001__backend_native"], "ssb_sf001"),
            (["ssb_sf001__format_parquet"], "ssb_sf001__format_parquet"),
            (["ssb_sf001", "ssb_sf001__format_parquet"], "ssb_sf001__format_parquet"),
            (["ssb_sf001", "ssb_sf001__backend_native__format_parquet"], "ssb_sf001__backend_native__format_parquet"),
            ([], "ssb_sf001"),
        ],
    )
    def test_default_data_dir_finds_what_a_run_generated(self, tmp_path, monkeypatch, existing, expected):
        monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
        for name in existing:
            (tmp_path / "datagen" / name).mkdir(parents=True)
            (tmp_path / "datagen" / name / "_datagen_manifest.json").write_text('{"version": 2}')
        (tmp_path / "datagen" / "ssb_sf001" / "parquet").mkdir(parents=True, exist_ok=True)
        suite = UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig(benchmark="ssb", scale_factor=0.01))
        assert suite._default_data_dir() == tmp_path / "datagen" / expected


class TestBenchmarkSqlPlatform:
    def test_delegates_to_the_canonical_run_path(self):
        config = UnifiedBenchmarkConfig(query_ids=["Q1"], benchmark="tpch", scale_factor=0.01)
        suite = UnifiedBenchmarkSuite(config=config)

        run_results = SimpleNamespace(
            query_results=[
                {
                    "query_id": "Q1",
                    "status": "SUCCESS",
                    "execution_time_seconds": 0.05,
                    "rows_returned": 4,
                    "run_type": "measurement",
                }
            ]
        )
        with patch.object(suite, "_execute_platform_run", return_value=run_results) as run:
            result = suite._benchmark_sql_platform("duckdb")

        run.assert_called_once_with("duckdb", None)
        assert result.platform == "duckdb"
        assert result.success_rate == 100.0
        assert [q.query_id for q in result.query_results] == ["Q1"]
        assert result.query_results[0].mean_time_ms == pytest.approx(50.0)

    def test_run_failure_propagates_so_the_caller_records_a_failure(self):
        suite = UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig(query_ids=["Q1"]))
        with (
            patch.object(suite, "_execute_platform_run", side_effect=RuntimeError("no driver")),
            pytest.raises(RuntimeError, match="no driver"),
        ):
            suite._benchmark_sql_platform("snowflake")

    def test_warmup_iterations_are_excluded(self):
        suite = UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig())
        run_results = SimpleNamespace(
            query_results=[
                {"query_id": "Q1", "status": "SUCCESS", "execution_time_seconds": 9.0, "run_type": "warmup"},
                {"query_id": "Q1", "status": "SUCCESS", "execution_time_seconds": 0.1, "run_type": "measurement"},
                {"query_id": "Q1", "status": "SUCCESS", "execution_time_seconds": 0.3, "run_type": "measurement"},
            ]
        )
        results = suite._to_unified_query_results(run_results, "duckdb")
        assert len(results) == 1
        assert results[0].iterations == 2
        assert results[0].mean_time_ms == pytest.approx(200.0)

    def test_a_query_whose_iterations_all_failed_stays_in_the_denominator(self):
        suite = UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig())
        run_results = SimpleNamespace(
            query_results=[
                {"query_id": "Q1", "status": "SUCCESS", "execution_time_seconds": 0.1, "run_type": "measurement"},
                {"query_id": "Q2", "status": "ERROR", "error": "syntax", "run_type": "measurement"},
            ]
        )
        results = suite._to_unified_query_results(run_results, "duckdb")
        assert [(q.query_id, q.status) for q in results] == [("Q1", "SUCCESS"), ("Q2", "ERROR")]
        built = suite._build_platform_result("duckdb", PlatformType.SQL, results)
        assert built.success_rate == pytest.approx(50.0)

    @pytest.mark.parametrize("failed_iteration", [0, 1, 2])
    def test_a_query_with_any_failed_iteration_is_reported_failed(self, failed_iteration):
        rows = [
            {"query_id": "Q1", "status": "SUCCESS", "execution_time_seconds": 0.1, "run_type": "measurement"}
            for _ in range(3)
        ]
        rows[failed_iteration] = {"query_id": "Q1", "status": "FAILED", "error": "timeout", "run_type": "measurement"}
        suite = UnifiedBenchmarkSuite()

        (query,) = suite._to_unified_query_results(SimpleNamespace(query_results=rows), "duckdb")

        assert query.status == "ERROR"
        assert query.error_message == "1 of 3 measured iterations failed: timeout"
        assert query.execution_times_ms == [100.0, 100.0]
        assert query.mean_time_ms == 0.0
        built = suite._build_platform_result("duckdb", PlatformType.SQL, [query])
        assert built.success_rate == 0.0
        assert built.geometric_mean_ms == 0.0

    def test_a_failed_warmup_does_not_fail_the_query(self):
        rows = [
            {"query_id": "Q1", "status": "FAILED", "error": "cold", "run_type": "warmup"},
            {"query_id": "Q1", "status": "SUCCESS", "execution_time_seconds": 0.1, "run_type": "measurement"},
        ]
        (query,) = UnifiedBenchmarkSuite()._to_unified_query_results(SimpleNamespace(query_results=rows), "duckdb")
        assert query.status == "SUCCESS"

    @pytest.mark.parametrize(
        ("benchmark_id", "query_ids"), [("clickbench", ["Q1", "Q43"]), ("ssb", ["Q1.1", " Q4.3"]), ("h2odb", ["Q10"])]
    )
    def test_runner_receives_canonical_query_ids_and_warmups(self, benchmark_id, query_ids):
        runner = MagicMock(return_value=SimpleNamespace(query_results=[]))
        config = UnifiedBenchmarkConfig(benchmark=benchmark_id, query_ids=query_ids, warmup_iterations=4)
        UnifiedBenchmarkSuite(config=config, platform_runner=runner)._benchmark_sql_platform("duckdb")

        assert runner.call_args.kwargs["query_ids"] == [query_id.strip() for query_id in query_ids]
        assert runner.call_args.kwargs["warmup_iterations"] == 4

    def test_no_query_ids_means_every_query(self):
        assert UnifiedBenchmarkSuite(config=UnifiedBenchmarkConfig())._requested_query_ids() is None


class TestPartialFailuresAreNotRanked:
    def _partial(self, platform: str) -> UnifiedPlatformResult:
        queries = [_qr("Q1", platform, 1.0), _qr("Q2", platform, 0.0, status="ERROR")]
        return UnifiedBenchmarkSuite()._build_platform_result(platform, PlatformType.SQL, queries)

    def test_a_platform_with_failed_queries_cannot_be_fastest(self):
        results = [self._partial("sqlite"), _pr_with_queries("duckdb", {"Q1": 10.0, "Q2": 10.0})]
        summary = UnifiedBenchmarkSuite().get_summary(results)
        assert summary.fastest_platform == "duckdb"
        assert summary.slowest_platform is None
        assert summary.speedup_ratio is None
        assert summary.total_queries == 2

    def test_reports_say_why_nothing_was_ranked(self):
        results = [self._partial("sqlite"), self._partial("duckdb")]
        suite = UnifiedBenchmarkSuite()
        assert suite.get_summary(results).is_comparable is False
        assert "no platform completed every query" in suite._generate_text_report(results)
        assert "no platform completed every query" in suite._generate_markdown_report(results)

    def test_outputs_give_no_overall_timing_for_a_platform_with_failed_queries(self):
        partial = self._partial("sqlite")
        complete = _pr("duckdb", 31.62, total=110.0)
        suite = UnifiedBenchmarkSuite()

        rows = [line for line in suite._generate_markdown_report([partial, complete]).splitlines() if "%" in line]
        assert rows == ["| duckdb | 31.62 | 110.00 | 100.0% |", "| sqlite | N/A | N/A | 50.0% |"]
        text_rows = [line.split() for line in suite._generate_text_report([partial, complete]).splitlines()]
        assert ["sqlite", "N/A", "N/A", "50%"] in text_rows
        assert partial.to_dict()["geometric_mean_ms"] is None
        assert partial.to_dict()["total_time_ms"] is None
        assert complete.to_dict()["geometric_mean_ms"] == 31.62

    def test_charts_leave_out_platforms_with_failed_queries(self, tmp_path):
        results = [self._partial("sqlite"), _pr_with_queries("duckdb", {"Q1": 10.0, "Q2": 10.0})]
        with patch("benchbox.core.visualization.chart_generator.generate_comparison_charts") as generate:
            UnifiedComparisonPlotter(results).generate_charts(tmp_path)
        assert [r.platform for r in generate.call_args.args[0]] == ["duckdb"]


class TestGenerateMarkdownReportBranches:
    def test_no_query_winners_when_all_errors(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 0.0, status="ERROR")]
        pr = UnifiedPlatformResult("duckdb", PlatformType.SQL, qrs, geometric_mean_ms=0.0)
        report = suite._generate_markdown_report([pr])
        assert "Query Winners" not in report


class TestGetSummaryBranches:
    def test_query_with_only_errors_has_no_winner(self):
        suite = UnifiedBenchmarkSuite()
        qrs = [_qr("Q1", "duckdb", 0.0, status="ERROR")]
        pr = UnifiedPlatformResult("duckdb", PlatformType.SQL, qrs, geometric_mean_ms=0.0)
        summary = suite.get_summary([pr])
        assert "Q1" not in summary.query_winners


class TestRunUnifiedComparison:
    def test_delegates_to_suite(self):
        mock_results = [_pr("duckdb", geomean=100.0)]
        with patch.object(UnifiedBenchmarkSuite, "run_comparison", return_value=mock_results) as mock_run:
            results = run_unified_comparison(["duckdb"], platform_type=PlatformType.SQL)
            mock_run.assert_called_once_with(platforms=["duckdb"], data_dir=None)
        assert results is mock_results
