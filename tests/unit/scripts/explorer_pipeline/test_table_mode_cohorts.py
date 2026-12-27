from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import corpus_compliance_snapshot as snapshot_script
import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import EXPLORER_PRODUCER_READ_MODEL_VERSION
from _project.scripts.explorer_pipeline.medians import cohort_key_text
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline, _cohort_href
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle

pytestmark = [pytest.mark.unit, pytest.mark.medium]

TABLE_MODE_READ_MODEL = 26
TABLE_MODES = ("native", "external")
NATIVE_CONFIG: dict[str, str] = {}
PARQUET_CONFIG = {"table_mode": "external", "external_format": "parquet"}
ICEBERG_CONFIG = {"table_mode": "external", "external_format": "iceberg"}
THREE_RUNS = {
    "native": ("DuckDB", 900.0, NATIVE_CONFIG),
    "parquet": ("DuckDB", 600.0, PARQUET_CONFIG),
    "iceberg": ("DuckDB", 300.0, ICEBERG_CONFIG),
}
NATIVE_RUNS = {
    "native": ("DuckDB", 900.0, NATIVE_CONFIG),
    "native-peer": ("DataFusion", 700.0, NATIVE_CONFIG),
}
COHORT_TABLES = ("benchmark_rankings", "benchmark_matrix_cells", "cohort_metadata", "meta_leaderboard")


def _build(tmp_path: Path, runs: dict[str, tuple[str, float, dict[str, str]]], version: int) -> Path:
    bundles = tmp_path / "data" / "bundles"
    bundles.mkdir(parents=True)
    for name, (platform, power, config) in runs.items():
        payload = scored_minimal_bundle(power)
        payload["run"]["id"] = name
        payload["platform"] = {"name": platform, "version": "1.2.0"}
        payload["config"] = {**payload.get("config", {}), **config}
        (bundles / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    ExplorerPipeline().run(tmp_path / "data", tmp_path / "out", read_model_version=version)
    return tmp_path / "out" / "results.duckdb"


def _rows(db: Path, sql: str) -> list[tuple[Any, ...]]:
    with duckdb.connect(str(db), read_only=True) as con:
        return con.execute(sql).fetchall()


def _columns(db: Path, table: str) -> set[str]:
    return {row[0] for row in _rows(db, f"DESCRIBE {table}")}


def test_external_runs_have_their_own_cohort_and_medians(tmp_path: Path) -> None:
    db = _build(tmp_path, THREE_RUNS, TABLE_MODE_READ_MODEL)

    rankings = _rows(
        db,
        "SELECT table_mode, cohort_key, variant_id, rank, total_in_cohort FROM benchmark_rankings "
        "ORDER BY table_mode, rank",
    )
    medians = _rows(
        db,
        "SELECT cohort_key, variant_id, run_count, rank, total_in_cohort FROM identity_medians "
        "ORDER BY cohort_key, median_score DESC",
    )

    native_key = next(row[1] for row in rankings if row[0] == "native")
    external_key = f"{native_key}/external"
    assert [row[:4] for row in rankings] == [
        ("external", external_key, "duckdb!external-parquet", 1),
        ("external", external_key, "duckdb!external-iceberg", 2),
        ("native", native_key, "duckdb", rankings[2][3]),
    ]
    assert [row[4] for row in rankings] == [2, 2, 1]
    assert medians == [
        (native_key, "duckdb", 1, None, 1),
        (external_key, "duckdb!external-parquet", 1, 1, 2),
        (external_key, "duckdb!external-iceberg", 1, 2, 2),
    ]


def test_results_record_mode_format_and_label(tmp_path: Path) -> None:
    db = _build(tmp_path, THREE_RUNS, TABLE_MODE_READ_MODEL)

    for relation in ("results", "result_detail_metrics"):
        assert set(_rows(db, f"SELECT table_mode, external_format, variant_label FROM {relation}")) == {
            ("native", None, "DuckDB"),
            ("external", "parquet", "DuckDB (external Parquet)"),
            ("external", "iceberg", "DuckDB (external Iceberg)"),
        }


def test_adding_external_runs_changes_no_native_ranking(tmp_path: Path) -> None:
    native_only = _build(tmp_path / "native", NATIVE_RUNS, TABLE_MODE_READ_MODEL)
    mixed = _build(tmp_path / "mixed", {**NATIVE_RUNS, **THREE_RUNS}, TABLE_MODE_READ_MODEL)

    for table in COHORT_TABLES:
        native_rows = _rows(native_only, f"SELECT * FROM {table} ORDER BY ALL")
        assert native_rows
        assert _rows(mixed, f"SELECT * FROM {table} WHERE table_mode = 'native' ORDER BY ALL") == native_rows
        assert _rows(mixed, f"SELECT count(*) FROM {table} WHERE table_mode = 'external'") != [(0,)]
    medians = "SELECT * FROM identity_medians WHERE NOT ends_with(cohort_key, '/external') ORDER BY ALL"
    assert _rows(mixed, medians) == _rows(native_only, medians)


def test_leaderboard_cohorts_name_the_external_tables(tmp_path: Path) -> None:
    db = _build(tmp_path, {**NATIVE_RUNS, **THREE_RUNS}, TABLE_MODE_READ_MODEL)

    external, native = _rows(
        db,
        "SELECT DISTINCT table_mode, cohort_key, cohort_label, cohort_href, platform_count FROM cohort_metadata "
        "ORDER BY table_mode",
    )

    assert external[0] == "external" and native[0] == "native"
    assert external[1:4] == (f"{native[1]}-external", f"{native[2]} (external tables)", f"{native[3]}&tables=external")
    assert (external[4], native[4]) == (2, 2)


def test_missing_costs_stay_unavailable_for_external_runs(tmp_path: Path) -> None:
    db = _build(tmp_path, THREE_RUNS, TABLE_MODE_READ_MODEL)

    costs = _rows(
        db,
        "SELECT DISTINCT cost_usd, normalized_cost_usd, estimated_cost_usd, cost_status FROM results "
        "WHERE table_mode = 'external'",
    )

    assert costs == [(None, None, None, "unavailable")]
    assert _rows(db, "SELECT DISTINCT cost_usd FROM benchmark_rankings WHERE table_mode = 'external'") == [(None,)]


def test_read_models_without_table_mode_leave_external_runs_out(tmp_path: Path) -> None:
    db = _build(tmp_path, {**NATIVE_RUNS, **THREE_RUNS}, EXPLORER_PRODUCER_READ_MODEL_VERSION)

    assert {row[0] for row in _rows(db, "SELECT variant_id FROM results")} == {"duckdb", "datafusion"}
    assert {row[0] for row in _rows(db, "SELECT total_in_cohort FROM benchmark_rankings")} == {2}
    assert all("table_mode" not in _columns(db, table) for table in ("results", *COHORT_TABLES))


def test_cohort_keys_match_between_pipeline_and_compliance_snapshot() -> None:
    native = ("tpch", 1.0, "power", None, None, None, "native")
    external = ("tpch", 1.0, "power", None, None, None, "external")

    assert (cohort_key_text(native), cohort_key_text(external)) == ("tpch/sf1/power", "tpch/sf1/power/external")
    assert [snapshot_script.cohort_label(key) for key in (native, external)] == [
        cohort_key_text(key) for key in (native, external)
    ]


def test_external_cohort_links_carry_both_the_workload_tag_and_the_table_mode() -> None:
    tag = "q5-duckdb-hnsw+vector-count-scaled-1536"

    native, external = (_cohort_href("vector_search", 0.1, "power", None, None, tag, mode) for mode in TABLE_MODES)

    assert parse_qs(urlsplit(native).query)["workload"] == [tag]
    assert parse_qs(urlsplit(external).query) == {**parse_qs(urlsplit(native).query), "tables": ["external"]}
