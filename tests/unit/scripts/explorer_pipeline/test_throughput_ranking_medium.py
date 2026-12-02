from __future__ import annotations

import json
import shutil
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.pipeline import (
    ExplorerPipeline,
)
from _project.scripts.results_explorer_snapshot_invariants import check_snapshot
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle, throughput_bundle

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _write(directory: Path, name: str, payload: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def throughput_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("throughput_pipeline")
    bundles_dir = base / "data" / "bundles"
    power = scored_minimal_bundle()
    power["benchmark"]["scale_factor"] = 1.0
    power_other = scored_minimal_bundle(900.0)
    power_other["platform"] = {"name": "sqlite", "version": "3.0"}
    bundles = {
        "power-duckdb": power,
        "power-sqlite": power_other,
        "spark3": throughput_bundle("spark", streams=3, throughput_at_size=3741.0),
        "duckdb3": throughput_bundle("duckdb", streams=3, throughput_at_size=1500.0),
        "doris3": throughput_bundle("doris", streams=3, throughput_at_size=2200.0),
        "duckdb2": throughput_bundle("duckdb", streams=2, throughput_at_size=1400.0),
        "spark2": throughput_bundle("spark", streams=2, throughput_at_size=3500.0),
        "broken3": throughput_bundle("sqlite", streams=3, throughput_at_size=None),
    }
    for name, payload in bundles.items():
        _write(bundles_dir, f"{name}.json", payload)
    output_dir = base / "out"
    ExplorerPipeline().run(base / "data", output_dir, bundle_url_prefix="/results/data/bundles")
    return output_dir / "results.duckdb"


def _rows(db: Path, sql: str, params: list | None = None) -> list[tuple]:
    with duckdb.connect(str(db), read_only=True) as con:
        return con.execute(sql, params or []).fetchall()


def test_results_table_carries_throughput_score_and_stream_count(throughput_db: Path) -> None:
    rows = _rows(
        throughput_db,
        "SELECT platform_id, test_type, throughput_at_size, stream_count, power_score FROM results"
        " WHERE test_type = 'throughput' ORDER BY platform_id, stream_count",
    )

    by_key = {(row[0], row[3]): row[2] for row in rows}
    assert by_key[("sqlite", 3)] is None
    assert by_key[("spark", 3)] == pytest.approx(3741.0)
    assert by_key[("duckdb", 2)] == pytest.approx(1400.0)
    assert all(row[4] is None for row in rows)
    power_rows = _rows(throughput_db, "SELECT DISTINCT stream_count FROM results WHERE test_type = 'power'")
    assert power_rows == [(None,)]


def test_benchmark_rankings_split_throughput_by_stream_count(throughput_db: Path) -> None:
    rows = _rows(
        throughput_db,
        "SELECT stream_count, platform_id, rank, primary_metric, primary_order, throughput_at_size,"
        " cohort_ranked_count, ranking_exclusion_reason FROM benchmark_rankings"
        " WHERE phase = 'throughput' ORDER BY stream_count, rank NULLS LAST, platform_id",
    )

    three = [row for row in rows if row[0] == 3]
    two = [row for row in rows if row[0] == 2]
    assert [(row[1], row[2]) for row in three] == [("spark", 1), ("doris", 2), ("duckdb", 3), ("sqlite", None)]
    assert [(row[1], row[2]) for row in two] == [("spark", 1), ("duckdb", 2)]
    assert {row[3] for row in rows} == {"throughput_at_size"}
    assert {row[4] for row in rows} == {"desc"}
    assert three[0][5] == pytest.approx(3741.0)
    assert {row[6] for row in three} == {3}
    assert {row[6] for row in two} == {2}
    assert three[-1][7] == "missing_primary_metric"


def test_power_rankings_are_unchanged_and_have_no_stream_split(throughput_db: Path) -> None:
    rows = _rows(
        throughput_db,
        "SELECT platform_id, rank, primary_metric, stream_count FROM benchmark_rankings"
        " WHERE phase = 'power' ORDER BY rank",
    )

    assert rows == [("duckdb", 1, "power_score", None), ("sqlite", 2, "power_score", None)]


def test_matrix_cells_and_cohort_metadata_carry_the_stream_split(throughput_db: Path) -> None:
    cells = _rows(
        throughput_db,
        "SELECT DISTINCT stream_count FROM benchmark_matrix_cells WHERE phase = 'throughput' ORDER BY 1",
    )
    cohorts = _rows(
        throughput_db,
        "SELECT cohort_key, stream_count, primary_metric, cohort_label, cohort_href FROM cohort_metadata"
        " WHERE phase = 'throughput' GROUP BY ALL ORDER BY cohort_key",
    )

    assert cells == [(2,), (3,)]
    assert cohorts == [
        (
            "tpch-sf1-throughput-2streams",
            2,
            "throughput_at_size",
            "TPC-H SF1 Throughput (2 streams)",
            "/results/tpch/?sf=1.0&phase=throughput&streams=2",
        ),
        (
            "tpch-sf1-throughput-3streams",
            3,
            "throughput_at_size",
            "TPC-H SF1 Throughput (3 streams)",
            "/results/tpch/?sf=1.0&phase=throughput&streams=3",
        ),
    ]


def test_snapshot_invariants_accept_a_throughput_snapshot(throughput_db: Path) -> None:
    assert check_snapshot(throughput_db) == []


def test_snapshot_invariants_reject_a_ranked_throughput_row_without_a_throughput_score(
    throughput_db: Path, tmp_path: Path
) -> None:
    corrupted = tmp_path / "results.duckdb"
    shutil.copy2(throughput_db, corrupted)
    with duckdb.connect(str(corrupted)) as con:
        con.execute("UPDATE benchmark_rankings SET throughput_at_size = NULL WHERE rank = 1 AND phase = 'throughput'")

    errors = check_snapshot(corrupted)

    assert any("ranked rows must have a valid primary metric" in error for error in errors)
