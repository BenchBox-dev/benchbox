from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.results.database import ResultDatabase
from tests.fixtures.result_dict_fixtures import make_benchmark_results, make_power_only_phases, make_v2_result_dict
from tests.utilities.cli_help import listed_commands

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def create_test_result(
    execution_id: str = "test-exec-001",
    platform: str = "DuckDB",
    benchmark: str = "TPC-H",
    scale_factor: float = 1.0,
    timestamp: datetime | None = None,
    geometric_mean_ms: float = 100.0,
):
    return make_benchmark_results(
        benchmark_id=benchmark.lower().replace("-", ""),
        benchmark_name=benchmark,
        platform=platform,
        scale_factor=scale_factor,
        execution_id=execution_id,
        timestamp=timestamp,
        execution_phases=make_power_only_phases(timestamp),
        duration_seconds=10.0,
        total_queries=22,
        successful_queries=22,
        validation_status="PASSED",
        geometric_mean_execution_time=geometric_mean_ms / 1000.0,
        platform_info={"platform_version": "1.0.0"},
    )


def store_run(db, execution_id, platform, mode=None, deployment=None, geometric_mean_ms=100.0, days_ago=0):
    result = create_test_result(
        execution_id=execution_id,
        platform=platform,
        timestamp=datetime.now(timezone.utc) - timedelta(days=days_ago, minutes=1),
        geometric_mean_ms=geometric_mean_ms,
    )
    if mode:
        result.platform_info = {**result.platform_info, "execution_mode": mode}
    if deployment:
        result.platform_deployment = {"selected": deployment}
    db.store_result(result)


class TestReportsSelectByRecordedValues:
    def test_list_and_count_select_by_recorded_mode_and_deployment(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        store_run(db, "sql", "DataFusion", mode="sql")
        store_run(db, "df", "DataFusion", mode="dataframe")
        store_run(db, "unknown", "DataFusion")
        store_run(db, "md", "pg_duckdb", deployment="motherduck")
        store_run(db, "sh", "pg_duckdb", deployment="self-hosted")

        for selector, expected in (
            ("datafusion-df", {"df"}),
            ("datafusion-sql", {"sql"}),
            ("datafusion", {"sql", "unknown"}),
            ("pg-duckdb:motherduck", {"md"}),
            ("pg-duckdb", {"sh"}),
        ):
            assert {r.execution_id for r in db.query_results(platform=selector)} == expected, selector
            assert db.count_results(platform=selector) == len(expected), selector
        assert len(db.query_results(platform="datafusion", limit=1, offset=1)) == 1
        output = CliRunner().invoke(cli, ["report", "list", "-p", "datafusion-df", "--db-path", str(db_path)]).output
        assert "left out" in output

    def test_trends_select_by_recorded_deployment(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        store_run(db, "md", "pg_duckdb", deployment="motherduck", geometric_mean_ms=900.0)
        store_run(db, "sh", "pg_duckdb", deployment="self-hosted", geometric_mean_ms=100.0)
        store_run(db, "unknown", "pg_duckdb", geometric_mean_ms=500.0)
        args = ["report", "trends", "--benchmark", "TPC-H", "--scale-factor", "1", "--db-path", str(db_path)]

        for selector, shown, hidden in (
            ("pg-duckdb:motherduck", ("900.0", "left out"), ("100.0", "500.0")),
            ("pg-duckdb", ("100.0", "500.0", "deployment not"), ("900.0",)),
        ):
            output = CliRunner().invoke(cli, [*args, "--platform", selector]).output
            assert all(text in output for text in shown), (selector, output)
            assert not any(text in output for text in hidden), (selector, output)

    def test_regressions_and_rankings_do_not_average_modes_together(self, tmp_path):
        db = ResultDatabase(tmp_path / "test.db")
        store_run(db, "sql-old", "DataFusion", mode="sql", days_ago=40)
        store_run(db, "sql-new", "DataFusion", mode="sql")
        store_run(db, "df-new", "DataFusion", mode="dataframe", geometric_mean_ms=900.0)

        assert db.detect_regressions() == []
        rankings = db.calculate_rankings("TPC-H", 1.0, include_unofficial=True)
        assert {r.platform_label: r.score for r in rankings} == {
            "DataFusion (sql)": 100.0,
            "DataFusion (dataframe)": 900.0,
        }


class TestReportStats:
    def test_stats_empty_database(self, tmp_path):
        runner = CliRunner()
        db_path = tmp_path / "test.db"

        result = runner.invoke(cli, ["report", "stats", "--db-path", str(db_path)])

        assert result.exit_code == 0
        assert "Total Results" in result.output
        assert "0" in result.output

    def test_stats_with_data(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        db.store_result(create_test_result(execution_id="stat-1"))
        db.store_result(create_test_result(execution_id="stat-2", platform="Snowflake"))

        runner = CliRunner()
        result = runner.invoke(cli, ["report", "stats", "--db-path", str(db_path)])

        assert result.exit_code == 0
        assert "2" in result.output


class TestReportList:
    def test_list_empty_database(self, tmp_path):
        runner = CliRunner()
        db_path = tmp_path / "test.db"

        result = runner.invoke(cli, ["report", "list", "--db-path", str(db_path)])

        assert result.exit_code == 0
        assert "No results found" in result.output

    def test_list_with_results(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        db.store_result(create_test_result(execution_id="list-1", platform="DuckDB"))

        runner = CliRunner()
        result = runner.invoke(cli, ["report", "list", "--db-path", str(db_path)])

        assert result.exit_code == 0
        assert "DuckDB" in result.output
        assert "TPC-H" in result.output

    def test_list_with_platform_filter(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        db.store_result(create_test_result(execution_id="f1", platform="DuckDB"))
        db.store_result(create_test_result(execution_id="f2", platform="Snowflake"))

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["report", "list", "--platform", "DuckDB", "--db-path", str(db_path)],
        )

        assert result.exit_code == 0
        assert "DuckDB" in result.output
        assert "snowflake" not in result.output.casefold()
        assert "f2" not in result.output


class TestReportRankings:
    def test_rankings_no_data(self, tmp_path):
        runner = CliRunner()
        db_path = tmp_path / "test.db"

        result = runner.invoke(
            cli,
            [
                "report",
                "rankings",
                "--benchmark",
                "TPC-H",
                "--scale-factor",
                "1",
                "--db-path",
                str(db_path),
            ],
        )

        assert result.exit_code == 0
        assert "No results found" in result.output

    def test_rankings_with_data(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        now = datetime.now(timezone.utc)

        db.store_result(
            create_test_result(
                execution_id="r1",
                platform="DuckDB",
                benchmark="TPC-H",
                scale_factor=1.0,
                geometric_mean_ms=100.0,
                timestamp=now,
            )
        )
        db.store_result(
            create_test_result(
                execution_id="r2",
                platform="Snowflake",
                benchmark="TPC-H",
                scale_factor=1.0,
                geometric_mean_ms=200.0,
                timestamp=now,
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "report",
                "rankings",
                "--benchmark",
                "TPC-H",
                "--scale-factor",
                "1",
                "--db-path",
                str(db_path),
            ],
        )

        assert result.exit_code == 0
        assert "Platform Rankings" in result.output
        assert "DuckDB" in result.output
        assert "Snowflake" in result.output


class TestReportRankingsAfterImport:
    def test_rankings_list_runs_imported_from_exported_bundles(self, tmp_path):
        from benchbox.core.results.exporter import ResultExporter

        bundles_dir = tmp_path / "bundles"
        now = datetime.now(timezone.utc)
        exporter = ResultExporter(output_dir=bundles_dir)
        for execution_id, platform, geometric_mean_ms in (
            ("bundle-duckdb", "DuckDB", 100.0),
            ("bundle-snowflake", "Snowflake", 200.0),
        ):
            exporter.export_result(
                make_benchmark_results(
                    benchmark_id="tpch",
                    benchmark_name="TPC-H",
                    execution_phases=make_power_only_phases(now),
                    platform=platform,
                    scale_factor=1.0,
                    execution_id=execution_id,
                    timestamp=now,
                    duration_seconds=10.0,
                    total_queries=2,
                    successful_queries=2,
                    validation_status="PASSED",
                    query_results=[
                        {
                            "query_id": str(query_number),
                            "execution_time_ms": geometric_mean_ms,
                            "status": "SUCCESS",
                            "iteration": 1,
                            "stream_id": 0,
                        }
                        for query_number in (1, 2)
                    ],
                ),
                formats=["json"],
            )
        assert len(list(bundles_dir.glob("*.json"))) == 2

        db_path = tmp_path / "imported.db"
        runner = CliRunner()
        imported = runner.invoke(cli, ["report", "import", str(bundles_dir), "--db-path", str(db_path)])
        assert imported.exit_code == 0, imported.output
        assert "Imported: 2" in imported.output

        ranked = runner.invoke(
            cli,
            ["report", "rankings", "--benchmark", "TPC-H", "--scale-factor", "1", "--db-path", str(db_path)],
        )

        assert ranked.exit_code == 0, ranked.output
        assert "No results found" not in ranked.output
        assert "DuckDB" in ranked.output
        assert "Snowflake" in ranked.output

        listed = runner.invoke(cli, ["report", "list", "--db-path", str(db_path)])
        assert listed.exit_code == 0, listed.output
        assert "PASSED" in listed.output


class TestReportTrends:
    def test_trends_no_data(self, tmp_path):
        runner = CliRunner()
        db_path = tmp_path / "test.db"

        result = runner.invoke(
            cli,
            [
                "report",
                "trends",
                "--platform",
                "DuckDB",
                "--benchmark",
                "TPC-H",
                "--scale-factor",
                "1",
                "--db-path",
                str(db_path),
            ],
        )

        assert result.exit_code == 0
        assert "No trend data found" in result.output

    def test_trends_accepts_platform_id_for_stored_display_name(self, tmp_path):
        db_path = tmp_path / "test.db"
        ResultDatabase(db_path).store_result(
            create_test_result(execution_id="r1", platform="DuckDB", timestamp=datetime.now(timezone.utc))
        )
        args = ["report", "trends", "--benchmark", "TPC-H", "--scale-factor", "1", "--db-path", str(db_path)]

        for selector in ("duckdb", "DUCKDB"):
            result = CliRunner().invoke(cli, [*args, "--platform", selector])
            assert result.exit_code == 0, result.output
            assert "Performance Trends: DuckDB" in result.output

    def test_trends_keeps_sql_and_dataframe_runs_apart(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        for run_id, mode, geometric_mean_ms in (("s", "sql", 100.0), ("d", "dataframe", 900.0), ("u", None, 500.0)):
            result = create_test_result(
                execution_id=run_id,
                platform="DataFusion",
                timestamp=datetime.now(timezone.utc),
                geometric_mean_ms=geometric_mean_ms,
            )
            if mode:
                result.platform_info = {**result.platform_info, "execution_mode": mode}
            db.store_result(result)
        args = ["report", "trends", "--benchmark", "TPC-H", "--scale-factor", "1", "--db-path", str(db_path)]

        for selector, shown, hidden in (
            ("datafusion-df", ("900.0", "left out"), ("100.0", "500.0")),
            ("datafusion-sql", ("100.0", "left out"), ("900.0", "500.0")),
            ("datafusion", ("100.0", "500.0", "mode not recorded"), ("900.0",)),
        ):
            output = CliRunner().invoke(cli, [*args, "--platform", selector]).output
            assert all(text in output for text in shown), (selector, output)
            assert not any(text in output for text in hidden), (selector, output)

    def test_list_and_count_accept_platform_id(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = ResultDatabase(db_path)
        db.store_result(create_test_result(execution_id="r1", platform="pg_duckdb"))
        db.store_result(create_test_result(execution_id="r2", platform="DuckDB"))

        for selector in ("pg-duckdb", "PG_DUCKDB"):
            assert db.count_results(platform=selector) == 1, selector
            assert [r.platform for r in db.query_results(platform=selector)] == ["pg_duckdb"], selector
        assert db.count_results(platform="nothing") == 0


class TestReportRegressions:
    def test_regressions_no_data(self, tmp_path):
        runner = CliRunner()
        db_path = tmp_path / "test.db"

        result = runner.invoke(
            cli,
            ["report", "regressions", "--db-path", str(db_path)],
        )

        assert result.exit_code == 0
        assert "No performance regressions detected" in result.output


class TestReportImport:
    def test_import_directory(self, tmp_path):
        db_path = tmp_path / "test.db"
        results_dir = tmp_path / "results"
        results_dir.mkdir()

        result_data = make_v2_result_dict(
            version="2.0",
            benchmark_id="tpc_h",
            benchmark_name="TPC-H",
            platform="DuckDB",
            platform_version="1.0.0",
            execution_id="import-test",
            timestamp="2025-01-01T10:00:00",
            scale_factor=1.0,
        )

        with open(results_dir / "result.json", "w", encoding="utf-8") as f:
            json.dump(result_data, f)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["report", "import", str(results_dir), "--db-path", str(db_path)],
        )

        assert result.exit_code == 0
        assert "Imported: 1" in result.output

    def test_import_nonexistent_directory(self, tmp_path):
        runner = CliRunner()
        db_path = tmp_path / "test.db"

        result = runner.invoke(
            cli,
            ["report", "import", "/nonexistent/path", "--db-path", str(db_path)],
        )

        assert result.exit_code != 0


class TestReportHelp:
    def test_report_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["report", "--help"])

        assert result.exit_code == 0
        assert {"rankings", "trends", "regressions", "import", "stats"} <= listed_commands(result.output)

    def test_rankings_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["report", "rankings", "--help"])

        assert result.exit_code == 0
        assert "--benchmark" in result.output
        assert "--scale-factor" in result.output
        assert "--metric" in result.output


class TestReportIncludeUnofficial:
    def _db_with(self, tmp_path, scale_factor):
        db_path = tmp_path / "rules.db"
        ResultDatabase(db_path).store_result(
            create_test_result(
                execution_id="r1", platform="DuckDB", scale_factor=scale_factor, timestamp=datetime.now(timezone.utc)
            )
        )
        return db_path

    @pytest.mark.parametrize(
        ("scale_factor", "default_ranks", "unofficial_ranks"),
        [(1.0, True, True), (0.1, False, True), (2.0, False, True)],
        ids=["standard_scale_power_only", "subscale", "nonstandard_scale"],
    )
    def test_rankings_include_unofficial_follows_the_rule_table(
        self, tmp_path, scale_factor, default_ranks, unofficial_ranks
    ):
        db_path = self._db_with(tmp_path, scale_factor)
        runner = CliRunner()
        base = ["report", "rankings", "--benchmark", "TPC-H", "--scale-factor", str(scale_factor)]
        base += ["--db-path", str(db_path)]

        default = runner.invoke(cli, base)
        unofficial = runner.invoke(cli, [*base, "--include-unofficial"])

        assert default.exit_code == 0, default.output
        assert unofficial.exit_code == 0, unofficial.output
        assert ("Platform Rankings" in default.output) is default_ranks
        assert ("Platform Rankings" in unofficial.output) is unofficial_ranks

    def test_import_excludes_subscale_unless_asked(self, tmp_path):
        from benchbox.core.results.exporter import ResultExporter

        bundles_dir = tmp_path / "bundles"
        exporter = ResultExporter(output_dir=bundles_dir)
        exporter.export_result(
            create_test_result(execution_id="sub", scale_factor=0.1, timestamp=datetime.now(timezone.utc)),
            formats=["json"],
        )
        runner = CliRunner()

        default = runner.invoke(cli, ["report", "import", str(bundles_dir), "--db-path", str(tmp_path / "a.db")])
        included = runner.invoke(
            cli, ["report", "import", str(bundles_dir), "--db-path", str(tmp_path / "b.db"), "--include-unofficial"]
        )

        assert "Imported: 0" in default.output
        assert "Excluded (below the TPC minimum scale): 1" in default.output
        assert "Imported: 1" in included.output

    def test_rows_without_facts_are_reported_undetermined_and_reimport_restores_them(self, tmp_path):
        import sqlite3

        from benchbox.core.results.exporter import ResultExporter

        bundles_dir = tmp_path / "bundles"
        ResultExporter(output_dir=bundles_dir).export_result(
            create_test_result(execution_id="old", timestamp=datetime.now(timezone.utc)), formats=["json"]
        )
        db_path = tmp_path / "legacy.db"
        runner = CliRunner()
        runner.invoke(cli, ["report", "import", str(bundles_dir), "--db-path", str(db_path)])
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE results SET facts_json = NULL")
            conn.commit()

        listed = runner.invoke(cli, ["report", "list", "--db-path", str(db_path)])
        ranked = runner.invoke(
            cli, ["report", "rankings", "--benchmark", "TPC-H", "--scale-factor", "1", "--db-path", str(db_path)]
        )
        stats = runner.invoke(cli, ["report", "stats", "--db-path", str(db_path)])

        assert "undetermined" in listed.output
        assert "1 stored result(s) are undetermined" in listed.output
        assert "1 stored result(s) are undetermined" in ranked.output
        assert "No results found" in ranked.output
        assert "Undetermined Results" in stats.output

        reimported = runner.invoke(cli, ["report", "import", str(bundles_dir), "--db-path", str(db_path)])
        listed_again = runner.invoke(cli, ["report", "list", "--db-path", str(db_path)])
        restored = ResultDatabase(db_path).get_result("old")

        assert "Imported: 1" in reimported.output
        assert restored is not None
        assert restored.outcome.class_name == "power_only"
        assert "undetermined" not in listed_again.output
