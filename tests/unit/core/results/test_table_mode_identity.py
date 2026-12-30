from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from _project.scripts.explorer_pipeline.models import variant_label
from benchbox.cli.commands.compare import compare
from benchbox.cli.exit_codes import ExitCode
from benchbox.core.analysis.comparison import PlatformComparison
from benchbox.core.results.analytics import aggregate_results, detect_regressions, get_performance_trends
from benchbox.core.results.database import RankingConfig, ResultDatabase
from benchbox.core.results.execution_variant import published_variant_id
from tests.unit.core.results import test_variant_comparability_end_to_end as end_to_end
from tests.unit.core.results.test_database import _facts, create_test_result
from tests.unit.core.results.test_variant_comparability_end_to_end import (
    _analyze_results,
    _flat,
    _import_and_report,
    _write_bundle,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_native_execution_class = end_to_end._native_execution_class

INCOMPARABLE_PAIRS = [
    ("duckdb_native", "duckdb_parquet", "table mode differs (native vs external Parquet)"),
    ("duckdb_parquet", "duckdb_delta", "table mode differs (external Parquet vs external Delta Lake)"),
]


@pytest.fixture
def bundles(tmp_path: Path) -> dict[str, Path]:
    return {
        name: _write_bundle(
            tmp_path / f"{name}.json",
            platform="DuckDB",
            run_id=name,
            table_mode="external" if external_format else None,
            external_format=external_format,
        )
        for name, external_format in (("duckdb_native", None), ("duckdb_parquet", "parquet"), ("duckdb_delta", "delta"))
    }


@pytest.mark.parametrize(
    ("config", "environment", "expected_id", "expected_label"),
    [
        ({}, {}, "duckdb", "DuckDB"),
        ({"table_mode": "native", "external_format": "parquet"}, {}, "duckdb", "DuckDB"),
        (
            {"table_mode": "external", "external_format": "parquet"},
            {},
            "duckdb!external-parquet",
            "DuckDB (external Parquet)",
        ),
        ({"table_mode": "external", "external_format": "tbl"}, {}, "duckdb!external-tbl", "DuckDB (external TBL)"),
        (
            {"table_mode": "external", "external_format": "mixed"},
            {},
            "duckdb!external-mixed",
            "DuckDB (external mixed formats)",
        ),
        ({"table_mode": "external"}, {}, "duckdb!external", "DuckDB (external)"),
        (
            {"table_mode": "external", "external_format": "delta"},
            {"execution_class": "container"},
            "duckdb!external-delta^container",
            "DuckDB (external Delta Lake, container)",
        ),
        (
            {"table_mode": "external", "external_format": "parquet", "money_type": "float"},
            {"execution_class": "container"},
            "duckdb!external-parquet^container=float",
            "DuckDB (external Parquet, container, float money)",
        ),
    ],
)
def test_external_tables_have_their_own_id_and_label(
    config: dict, environment: dict, expected_id: str, expected_label: str
) -> None:
    bundle = {"platform": {"name": "DuckDB"}, "config": config, "environment": environment}

    variant_id = published_variant_id(bundle, "duckdb")

    assert variant_id == expected_id
    assert variant_label("DuckDB", variant_id=variant_id) == expected_label


def test_sql_and_external_table_qualifiers_are_both_preserved() -> None:
    bundle = {
        "platform": {"name": "PySpark SQL"},
        "config": {"mode": "sql", "table_mode": "external", "external_format": "parquet"},
    }
    variant_id = published_variant_id(bundle, "pyspark")
    assert variant_id == "pyspark-sql!external-parquet"
    assert variant_label("PySpark", variant_id=variant_id) == "PySpark (SQL, external Parquet)"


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


def _store_vector_history(db: ResultDatabase, runs: list[tuple[str, int, float, str | None, str]]) -> None:
    now = datetime.now(timezone.utc)
    for name, age, milliseconds, count_revision, table_mode in runs:
        db.store_result(
            create_test_result(
                execution_id=name,
                benchmark="vector_search",
                scale_factor=0.01,
                geometric_mean_ms=milliseconds,
                timestamp=now - timedelta(days=age),
            ),
            _facts("vector_search", 0.01, "power"),
        )
        with sqlite3.connect(db.db_path) as conn:
            conn.execute(
                "UPDATE results SET metadata_json = json_set(metadata_json, '$.vector_count_revision', ?, "
                "'$.execution_variant.table_mode', ?) WHERE execution_id = ?",
                (count_revision, table_mode, name),
            )


def test_external_vector_results_rank_by_width_apart_from_native_ones(tmp_path):
    db = ResultDatabase(tmp_path / "results.db")
    _store_vector_history(
        db,
        [
            ("native", 5, 10.0, "vector-count-scaled-1536", "native"),
            ("external", 4, 20.0, "vector-count-scaled-1536", "external"),
            ("external-narrow", 3, 30.0, "vector-count-scaled-384", "external"),
            ("external-unknown", 2, 40.0, "vector-count-scaled", "external"),
        ],
    )

    rankings = db.calculate_rankings("vector_search", 0.01, include_unofficial=True)

    assert {(ranking.lane.split("/", 1)[1], ranking.rank, ranking.sample_count) for ranking in rankings} == {
        ("vector-count-scaled-1536", 1, 1),
        ("vector-count-scaled-1536/external", 1, 1),
        ("vector-count-scaled-384/external", 1, 1),
    }


@pytest.mark.parametrize("external_revision", ["vector-count-scaled-1536", "vector-count-scaled"])
def test_newer_external_run_at_another_width_does_not_hide_a_native_regression(tmp_path, external_revision):
    db = ResultDatabase(tmp_path / "results.db")
    _store_vector_history(
        db,
        [
            ("native-old", 35, 10.0, None, "native"),
            ("native-new", 5, 30.0, None, "native"),
            ("external", 1, 90.0, external_revision, "external"),
        ],
    )

    regressions = db.detect_regressions(threshold_pct=10.0, lookback_days=30)

    assert [round(regression.change_pct) for regression in regressions] == [200]
