from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import corpus_compliance_snapshot as snapshot_script
import duckdb
import pytest

from _project.scripts.explorer_pipeline import ranking as ranking_module
from _project.scripts.explorer_pipeline.contract import (
    EXPLORER_MONEY_READ_MODEL_VERSION,
    EXPLORER_PRODUCER_READ_MODEL_VERSION,
)
from _project.scripts.explorer_pipeline.medians import cohort_key_text
from _project.scripts.explorer_pipeline.models import CohortKey
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline, _cohort_href, summary_key
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle

pytestmark = [pytest.mark.unit, pytest.mark.medium]

TABLE_MODE_READ_MODEL = 27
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
TWO_PLATFORM_MIXED_RUNS = {
    **NATIVE_RUNS,
    **THREE_RUNS,
    "parquet-peer": ("DataFusion", 100.0, PARQUET_CONFIG),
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


def test_each_cohort_is_ranked_once_per_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rankings_built: list[str] = []
    ranked_cohort = ranking_module.RankedCohort

    def counting(**fields: Any) -> ranking_module.RankedCohort:
        rankings_built.append(fields["primary_metric"])
        return ranked_cohort(**fields)

    monkeypatch.setattr(ranking_module, "RankedCohort", counting)
    db = _build(tmp_path, THREE_RUNS, TABLE_MODE_READ_MODEL)

    ((cohorts,),) = _rows(db, "SELECT count(DISTINCT (phase, table_mode)) FROM benchmark_rankings")
    assert len(rankings_built) == cohorts == 2


def test_external_runs_have_their_own_cohort_and_medians(tmp_path: Path) -> None:
    db = _build(tmp_path, TWO_PLATFORM_MIXED_RUNS, TABLE_MODE_READ_MODEL)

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
        ("external", external_key, "datafusion!external-parquet", 3),
        ("native", native_key, "duckdb", 1),
        ("native", native_key, "datafusion", 2),
    ]
    assert [row[4] for row in rankings] == [3, 3, 3, 2, 2]
    assert medians == [
        (native_key, "duckdb", 1, 1, 2),
        (native_key, "datafusion", 1, 2, 2),
        (external_key, "duckdb!external-parquet", 1, 1, 3),
        (external_key, "duckdb!external-iceberg", 1, 2, 3),
        (external_key, "datafusion!external-parquet", 1, 3, 3),
    ]


def test_queried_file_layout_does_not_split_a_cohort_or_ranking(tmp_path: Path) -> None:
    layouts = {"snappy": "snappy", "zstd": "zstd"}
    runs = {
        name: (
            "DuckDB",
            900.0,
            {"queried_file_layout": {"lineitem": {"format": "parquet", "codec": codec}}},
        )
        for name, codec in layouts.items()
    }

    db = _build(tmp_path, runs, TABLE_MODE_READ_MODEL)

    medians = _rows(db, "SELECT variant_id, run_count, total_in_cohort FROM identity_medians")
    assert medians == [("duckdb", 2, 1)]
    assert _rows(db, "SELECT count(DISTINCT cohort_key) FROM benchmark_rankings") == [(1,)]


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
    mixed = _build(tmp_path / "mixed", TWO_PLATFORM_MIXED_RUNS, TABLE_MODE_READ_MODEL)

    for table in COHORT_TABLES:
        native_rows = _rows(native_only, f"SELECT * FROM {table} ORDER BY ALL")
        assert native_rows
        assert _rows(mixed, f"SELECT * FROM {table} WHERE table_mode = 'native' ORDER BY ALL") == native_rows
        assert _rows(mixed, f"SELECT count(*) FROM {table} WHERE table_mode = 'external'") != [(0,)]
    medians = "SELECT * FROM identity_medians WHERE NOT ends_with(cohort_key, '/external') ORDER BY ALL"
    assert _rows(mixed, medians) == _rows(native_only, medians)


def test_leaderboard_cohorts_name_the_external_tables(tmp_path: Path) -> None:
    db = _build(tmp_path, TWO_PLATFORM_MIXED_RUNS, TABLE_MODE_READ_MODEL)

    external, native = _rows(
        db,
        "SELECT DISTINCT table_mode, cohort_key, cohort_label, cohort_href, platform_count FROM cohort_metadata "
        "ORDER BY table_mode",
    )

    assert external[0] == "external" and native[0] == "native"
    assert external[1:4] == (f"{native[1]}-external", f"{native[2]} (external tables)", f"{native[3]}&tables=external")
    assert (external[4], native[4]) == (3, 2)


def test_missing_costs_stay_unavailable_for_external_runs(tmp_path: Path) -> None:
    db = _build(tmp_path, THREE_RUNS, TABLE_MODE_READ_MODEL)

    costs = _rows(
        db,
        "SELECT DISTINCT cost_usd, normalized_cost_usd, estimated_cost_usd, cost_status FROM results "
        "WHERE table_mode = 'external'",
    )

    assert costs == [(None, None, None, "unavailable")]
    assert _rows(db, "SELECT DISTINCT cost_usd FROM benchmark_rankings WHERE table_mode = 'external'") == [(None,)]


@pytest.mark.parametrize("version", [EXPLORER_PRODUCER_READ_MODEL_VERSION, EXPLORER_MONEY_READ_MODEL_VERSION])
def test_read_models_without_table_mode_keep_one_cohort_for_both_modes(tmp_path: Path, version: int) -> None:
    db = _build(tmp_path, {**NATIVE_RUNS, **THREE_RUNS}, version)

    assert {row[0] for row in _rows(db, "SELECT total_in_cohort FROM benchmark_rankings")} == {4}
    assert not any(row[0].endswith("external") for row in _rows(db, "SELECT cohort_key FROM cohort_metadata"))
    assert all("table_mode" not in _columns(db, table) for table in ("results", *COHORT_TABLES))


def test_table_modes_stay_apart_within_each_money_type(tmp_path: Path) -> None:
    runs = {
        f"{money}-{mode}-{platform}": (platform, power, {**config, "money_type": money})
        for money in ("decimal", "float", "unknown")
        for mode, config in (("native", NATIVE_CONFIG), ("external", PARQUET_CONFIG))
        for platform, power in (("DuckDB", 900.0), ("DataFusion", 700.0))
    }

    db = _build(tmp_path, runs, TABLE_MODE_READ_MODEL)

    cohorts = _rows(
        db,
        "SELECT cohort_key, table_mode, money_arithmetic, count(*), max(total_in_cohort) FROM benchmark_rankings "
        "GROUP BY ALL ORDER BY cohort_key",
    )
    base = cohorts[0][0]
    assert cohorts == [
        (base, "native", "exact", 2, 2),
        (f"{base}/external", "external", "exact", 2, 2),
        (f"{base}/float-money", "native", "float", 2, 2),
        (f"{base}/float-money/external", "external", "float", 2, 2),
        (f"{base}/unknown-money", "native", "unknown", 2, 2),
        (f"{base}/unknown-money/external", "external", "unknown", 2, 2),
    ]
    links = _rows(db, "SELECT DISTINCT cohort_label, cohort_href FROM cohort_metadata WHERE table_mode = 'external'")
    assert len(links) == 3
    assert all(label.endswith("(external tables)") and href.endswith("&tables=external") for label, href in links)


@pytest.mark.parametrize(
    ("default_version", "cohorts"), [(EXPLORER_MONEY_READ_MODEL_VERSION, 1), (TABLE_MODE_READ_MODEL, 2)]
)
def test_compliance_snapshot_ranks_as_the_default_read_model_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_version: int, cohorts: int
) -> None:
    monkeypatch.setitem(summary_key.__kwdefaults__, "read_model_version", default_version)
    runs = {"native": THREE_RUNS["native"], "parquet": THREE_RUNS["parquet"]}
    db = _build(tmp_path, runs, default_version)

    medians = snapshot_script.compute_identity_medians(tmp_path / "data" / "bundles")["today"]

    fields = ("cohort_key", "variant_id", "run_count", "rank", "total_in_cohort")
    published = _rows(db, f"SELECT {', '.join(fields)} FROM identity_medians")
    assert sorted((tuple(row[field] for field in fields) for row in medians), key=repr) == sorted(published, key=repr)
    assert len({row["cohort_key"] for row in medians}) == cohorts


def test_cohort_key_text_appends_money_then_table_mode() -> None:
    native = CohortKey("tpch", 1.0, "power", money_arithmetic="float")
    external = native._replace(table_mode="external")

    assert (cohort_key_text(native), cohort_key_text(external)) == (
        "tpch/sf1/power/float-money",
        "tpch/sf1/power/float-money/external",
    )


def test_external_cohort_links_carry_both_the_workload_tag_and_the_table_mode() -> None:
    tag = "q5-duckdb-hnsw+vector-count-scaled-1536"

    native, external = (
        _cohort_href(CohortKey("vector_search", 0.1, "power", workload_revision=tag, table_mode=mode))
        for mode in TABLE_MODES
    )

    assert parse_qs(urlsplit(native).query)["workload"] == [tag]
    assert parse_qs(urlsplit(external).query) == {**parse_qs(urlsplit(native).query), "tables": ["external"]}
