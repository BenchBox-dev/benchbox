from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.compare import compare
from benchbox.cli.commands.report import report
from benchbox.cli.exit_codes import ExitCode
from benchbox.core.analysis.comparison import PlatformComparison
from benchbox.core.results.analytics import aggregate_results, detect_regressions, get_performance_trends
from benchbox.core.results.database import RankingConfig, ResultDatabase
from benchbox.core.results.models import BenchmarkResults, QueryExecution
from benchbox.core.results.schema import build_result_payload
from tests.unit.mcp.public_api import get_tool

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _native_execution_class(monkeypatch):
    native = {"execution_class": "native", "execution_class_source": "observed"}
    for module in ("benchbox.core.results.environment", "benchbox.core.system", "benchbox.utils.system_info"):
        monkeypatch.setattr(f"{module}.detect_execution_class", lambda: dict(native))


LEGACY_CLICKHOUSE_DEPLOYMENT = {
    "collection_status": "partial",
    "connection_mode": "server",
    "deployment_type": "self_hosted",
    "endpoint_class": "localhost_port",
    "metadata_source": "inferred",
}


def _write_bundle(
    path: Path,
    *,
    platform: str,
    run_id: str,
    deployment: dict | None = None,
    engine: str | None = None,
    gateway: str | None = None,
    table_mode: str | None = None,
    external_format: str | None = None,
    query_ms: float = 100.0,
    timestamp: datetime | None = None,
) -> Path:
    platform_info: dict = {}
    if engine:
        platform_info["execution_engine"] = {"requested": engine, "applied": engine, "resolution": "explicit"}
    if gateway:
        platform_info["gateway"] = {"name": gateway, "routed": True}
    result = BenchmarkResults(
        benchmark_name="TPC-H",
        platform=platform,
        scale_factor=1.0,
        execution_id=run_id,
        timestamp=timestamp or datetime.now(timezone.utc),
        duration_seconds=1.0,
        total_queries=2,
        successful_queries=2,
        failed_queries=0,
        platform_info=platform_info,
        platform_deployment=deployment,
        execution_metadata={"run_config": {"table_mode": table_mode, "external_format": external_format}},
        query_results=[
            QueryExecution(query_id="Q1", status="SUCCESS", execution_time_ms=query_ms),
            QueryExecution(query_id="Q2", status="SUCCESS", execution_time_ms=query_ms * 2),
        ],
    )
    path.write_text(json.dumps(build_result_payload(result), default=str), encoding="utf-8")
    return path


def _clickhouse(tmp_path: Path, name: str, selected: str | None) -> Path:
    deployment = dict(LEGACY_CLICKHOUSE_DEPLOYMENT)
    if selected:
        deployment["selected"] = selected
    return _write_bundle(tmp_path / f"{name}.json", platform="ClickHouse Server", run_id=name, deployment=deployment)


@pytest.fixture
def bundles(tmp_path: Path) -> dict[str, Path]:
    return {
        "clickhouse_legacy": _clickhouse(tmp_path, "clickhouse_legacy", None),
        "clickhouse_self_hosted": _clickhouse(tmp_path, "clickhouse_self_hosted", "self-hosted"),
        "clickhouse_cloud": _clickhouse(tmp_path, "clickhouse_cloud", "cloud"),
        "polars_default": _write_bundle(tmp_path / "polars_default.json", platform="Polars", run_id="pd"),
        "polars_streaming": _write_bundle(
            tmp_path / "polars_streaming.json", platform="Polars", run_id="ps", engine="streaming"
        ),
        "snowflake_native": _write_bundle(tmp_path / "snowflake_native.json", platform="Snowflake", run_id="sn"),
        "snowflake_greybeam": _write_bundle(
            tmp_path / "snowflake_greybeam.json", platform="Snowflake", run_id="sg", gateway="greybeam"
        ),
        "duckdb_native": _write_bundle(tmp_path / "duckdb_native.json", platform="DuckDB", run_id="dn"),
        "duckdb_parquet": _write_bundle(
            tmp_path / "duckdb_parquet.json",
            platform="DuckDB",
            run_id="dp",
            table_mode="external",
            external_format="parquet",
        ),
        "duckdb_delta": _write_bundle(
            tmp_path / "duckdb_delta.json",
            platform="DuckDB",
            run_id="dd",
            table_mode="external",
            external_format="delta",
        ),
    }


INCOMPARABLE_PAIRS = [
    ("clickhouse_self_hosted", "clickhouse_cloud", "deployment differs (self-hosted vs cloud)"),
    ("clickhouse_legacy", "clickhouse_cloud", "deployment differs (self-hosted vs cloud)"),
    ("polars_default", "polars_streaming", "execution engine differs (default vs streaming)"),
    ("snowflake_native", "snowflake_greybeam", "gateway differs (native vs greybeam)"),
    ("duckdb_native", "duckdb_parquet", "table mode differs (native vs external Parquet)"),
    ("duckdb_parquet", "duckdb_delta", "table mode differs (external Parquet vs external Delta Lake)"),
]


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize(("baseline", "current", "difference"), INCOMPARABLE_PAIRS)
def test_cli_compare_refuses_bundles_of_different_variants(
    bundles: dict[str, Path], baseline: str, current: str, difference: str
) -> None:
    result = CliRunner().invoke(compare, [str(bundles[baseline]), str(bundles[current])])

    assert result.exit_code == ExitCode.NOT_COMPARABLE
    assert difference in _flat(result.output)

    allowed = CliRunner().invoke(
        compare, [str(bundles[baseline]), str(bundles[current]), "--allow-heterogeneous-comparison"]
    )
    assert allowed.exit_code == 0, allowed.output


def test_cli_compare_accepts_legacy_bundle_against_default_deployment(bundles: dict[str, Path]) -> None:
    result = CliRunner().invoke(compare, [str(bundles["clickhouse_legacy"]), str(bundles["clickhouse_self_hosted"])])

    assert result.exit_code == 0, result.output
    assert "Total queries compared: 2" in result.output


def _analyze_results(results_dir: Path):
    from mcp.server.mcpserver import MCPServer

    from benchbox.mcp.tools.analytics import register_analytics_tools

    server = MCPServer("test", version="test")
    register_analytics_tools(server, results_dir=results_dir)
    return get_tool(server, "analyze_results")


@pytest.mark.parametrize(("baseline", "current", "difference"), INCOMPARABLE_PAIRS)
def test_mcp_compare_results_refuses_bundles_of_different_variants(
    bundles: dict[str, Path], baseline: str, current: str, difference: str
) -> None:
    tool = _analyze_results(bundles[baseline].parent)

    response = tool.fn(analysis="compare", file1=bundles[baseline].name, file2=bundles[current].name)

    assert response["error"] is True
    assert response["error_code"] == "VALIDATION_ERROR"
    assert difference in response["message"]
    assert difference in response["details"]["differences"]


def test_mcp_compare_results_accepts_legacy_bundle_against_default_deployment(bundles: dict[str, Path]) -> None:
    tool = _analyze_results(bundles["clickhouse_legacy"].parent)

    response = tool.fn(
        analysis="compare", file1=bundles["clickhouse_legacy"].name, file2=bundles["clickhouse_self_hosted"].name
    )

    assert response["summary"]["total_queries_compared"] == 2


def _import_and_report(results: Path, db_path: Path) -> str:
    runner = CliRunner()
    imported = runner.invoke(report, ["import", str(results), "--db-path", str(db_path)])
    assert imported.exit_code == 0, imported.output
    regressions = runner.invoke(report, ["regressions", "--db-path", str(db_path)])
    assert regressions.exit_code == 0, regressions.output
    return _flat(regressions.output)


def test_report_regressions_never_blends_execution_engines(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    results = tmp_path / "results"
    results.mkdir()
    _write_bundle(
        results / "old.json", platform="Polars", run_id="old", query_ms=100.0, timestamp=now - timedelta(days=40)
    )
    _write_bundle(
        results / "new.json", platform="Polars", run_id="new", query_ms=102.0, timestamp=now - timedelta(days=5)
    )
    _write_bundle(
        results / "streaming.json",
        platform="Polars",
        run_id="streaming",
        engine="streaming",
        query_ms=300.0,
        timestamp=now - timedelta(days=5),
    )

    output = _import_and_report(results, tmp_path / "results.db")

    assert "No performance regressions detected!" in output


def test_report_regressions_compares_each_variant_with_itself(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    results = tmp_path / "results"
    results.mkdir()
    _write_bundle(
        results / "old.json", platform="Polars", run_id="old", query_ms=300.0, timestamp=now - timedelta(days=40)
    )
    _write_bundle(
        results / "streaming_old.json",
        platform="Polars",
        run_id="streaming_old",
        engine="streaming",
        query_ms=100.0,
        timestamp=now - timedelta(days=40),
    )
    _write_bundle(
        results / "streaming_new.json",
        platform="Polars",
        run_id="streaming_new",
        engine="streaming",
        query_ms=150.0,
        timestamp=now - timedelta(days=5),
    )

    db_path = tmp_path / "results.db"
    output = _import_and_report(results, db_path)

    assert "Found 1 regression(s)" in output
    assert "Variant" in output
    regressions = ResultDatabase(db_path).detect_regressions(threshold_pct=10.0, lookback_days=30)
    assert [(r.variant, round(r.change_pct or 0)) for r in regressions] == [
        ("deployment=default, execution engine=streaming, gateway=native", 50)
    ]


@pytest.fixture
def table_mode_history(tmp_path: Path) -> Path:
    now = datetime.now(timezone.utc)
    results = tmp_path / "results"
    results.mkdir()
    for name, table_mode, query_ms, days in (
        ("native_old", None, 100.0, 40),
        ("external_old", "external", 400.0, 39),
        ("native_new", None, 101.0, 6),
        ("external_new", "external", 404.0, 5),
    ):
        path = _write_bundle(
            results / f"{name}.json",
            platform="DuckDB",
            run_id=name,
            table_mode=table_mode,
            external_format="parquet" if table_mode else None,
            query_ms=query_ms,
            timestamp=now - timedelta(days=days),
        )
        _record_power_phase(path)
    return results


def _record_power_phase(path: Path) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["phases"] = {"power_test": {"status": "COMPLETED"}}
    path.write_text(json.dumps(payload), encoding="utf-8")


def _table_mode_rankings(db: ResultDatabase) -> list[tuple[int, str, str, int]]:
    rankings = db.calculate_rankings("TPC-H", 1.0, RankingConfig(), include_unofficial=True)
    return [(row.rank, row.lane, row.variant, row.sample_count) for row in rankings]


def test_external_results_get_their_own_local_ranking(table_mode_history: Path, tmp_path: Path) -> None:
    db = ResultDatabase(tmp_path / "results.db")
    assert db.import_results_from_directory(table_mode_history, include_unofficial=True)[0] == 4

    native, external = _table_mode_rankings(db)

    assert (native[0], native[2], native[3]) == (1, "default", 2)
    assert external == (1, f"{native[1]}/external", "default, tables=external Parquet", 2)


def test_local_trends_and_regression_baselines_keep_table_modes_apart(table_mode_history: Path, tmp_path: Path) -> None:
    db = ResultDatabase(tmp_path / "results.db")
    db.import_results_from_directory(table_mode_history, include_unofficial=True)

    trends = db.get_performance_trends("DuckDB", "TPC-H", 1.0, periods=2, period_days=30)

    assert [trend.sample_count for trend in trends] == [1, 1]
    assert trends[0].change_pct == pytest.approx(1.0, abs=0.1)
    assert (trends[0].variant or "").endswith("table mode=external Parquet")
    assert db.detect_regressions(threshold_pct=10.0, lookback_days=30) == []


def test_native_run_is_not_the_regression_baseline_of_an_external_run(table_mode_history: Path, tmp_path: Path) -> None:
    for name in ("external_old", "native_new"):
        (table_mode_history / f"{name}.json").unlink()

    output = _import_and_report(table_mode_history, tmp_path / "results.db")

    assert "No performance regressions detected!" in output


def test_result_file_analytics_keep_table_modes_apart(table_mode_history: Path) -> None:
    for age, name in enumerate(("external_new", "native_new", "external_old", "native_old")):
        os.utime(table_mode_history / f"{name}.json", (1_700_000_000 - age, 1_700_000_000 - age))

    regressions = detect_regressions(table_mode_history)
    trends = get_performance_trends(table_mode_history)
    aggregates = aggregate_results(table_mode_history)["aggregates"]

    assert regressions["comparison"]["baseline"]["file"] == "external_old.json"
    assert regressions["excluded_other_variant_runs"] == ["native_new.json", "native_old.json"]
    assert [point["file"] for point in trends["data_points"]] == ["external_old.json", "external_new.json"]
    assert (trends["table_mode"], trends["excluded_other_table_mode_runs"]) == ("external Parquet", 2)
    assert {key: group["run_count"] for key, group in aggregates.items()} == {
        "DuckDB": 2,
        "DuckDB/external-parquet": 2,
    }


def test_platform_comparison_refuses_to_rank_table_modes_together(bundles: dict[str, Path]) -> None:
    mixed = PlatformComparison.from_files([bundles["duckdb_native"], bundles["duckdb_parquet"]])
    external = PlatformComparison.from_files([bundles["duckdb_delta"], bundles["duckdb_parquet"]])

    assert any("ranked separately" in error for error in mixed.validate().errors)
    assert external.validate().is_valid


def _forget_table_mode(db: ResultDatabase, raw_config: dict | None = None) -> None:
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(
            "UPDATE results SET metadata_json = json_set(json_remove(metadata_json, "
            "'$.execution_variant.table_mode', '$.execution_variant.external_format'), "
            "'$.platform', json(?))",
            (json.dumps({"raw_config": raw_config or {}}),),
        )


def test_rows_stored_without_a_table_mode_are_native_until_imported_again(
    table_mode_history: Path, tmp_path: Path
) -> None:
    db = ResultDatabase(tmp_path / "results.db")
    db.import_results_from_directory(table_mode_history, include_unofficial=True)
    separated = _table_mode_rankings(db)
    _forget_table_mode(db)

    assert [(variant, samples) for _, _, variant, samples in _table_mode_rankings(db)] == [("default", 4)]
    assert db.import_results_from_directory(table_mode_history, include_unofficial=True) == (2, 2, 0)
    assert _table_mode_rankings(db) == separated
    assert db.import_results_from_directory(table_mode_history, include_unofficial=True) == (0, 4, 0)


def test_earlier_row_whose_adapter_settings_say_external_is_not_native(
    bundles: dict[str, Path], tmp_path: Path
) -> None:
    _record_power_phase(bundles["duckdb_parquet"])
    db = ResultDatabase(tmp_path / "results.db")
    db.import_results_from_directory(tmp_path, pattern="duckdb_parquet.json", include_unofficial=True)
    _forget_table_mode(db, {"table_mode": "external"})

    (row,) = _table_mode_rankings(db)

    assert row[1].endswith("/external")
    assert row[2] == "default, tables=external"


def test_report_trends_follow_the_latest_runs_variant(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    results = tmp_path / "results"
    results.mkdir()
    _write_bundle(
        results / "old.json", platform="Polars", run_id="old", query_ms=100.0, timestamp=now - timedelta(days=40)
    )
    _write_bundle(
        results / "streaming.json",
        platform="Polars",
        run_id="streaming",
        engine="streaming",
        query_ms=300.0,
        timestamp=now - timedelta(days=5),
    )
    db_path = tmp_path / "results.db"
    _import_and_report(results, db_path)

    trends = ResultDatabase(db_path).get_performance_trends("Polars", "TPC-H", 1.0, periods=2, period_days=30)

    assert [(t.sample_count, t.variant) for t in trends] == [
        (1, "deployment=default, execution engine=streaming, gateway=native")
    ]
