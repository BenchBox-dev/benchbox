from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import (
    EXPLORER_LAYOUT_READ_MODEL_VERSION,
    EXPLORER_WORKLOAD_READ_MODEL_VERSION,
)
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from benchbox.core.results.comparison_identity import data_layout
from benchbox.core.results.exporter import ResultExporter
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from scripts import corpus_compliance_snapshot as snapshot_script
from scripts.publication.check_explorer_compat import validate_database_queries
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle, verified_parquet_receipt

pytestmark = [pytest.mark.unit, pytest.mark.medium]

HISTORICAL_KEY = "tpch/sf1/power"


def _identity(row_group_size: int) -> str:
    return compute_datagen_identity_hash(
        "tpch",
        backend="benchbox-datagen",
        backend_version="0.3.0",
        parquet_writer="native-test-writer",
        parquet_row_group_size=row_group_size,
        scale_factor=1.0,
    )


def _run(
    bundles: Path, name: str, platform: str, score: float, *, stamp: str | None = None, proven: bool = True
) -> None:
    payload = scored_minimal_bundle(score)
    payload["run"]["id"] = name
    payload["platform"] = {"name": platform, "version": "1.2.3"}
    if stamp is not None:
        payload["benchmark"].update(data_generator_backend="benchbox-datagen", data_generation_hash=stamp)
        if proven:
            payload["benchmark"].update(
                data_generation_format="parquet", data_generation_layout=verified_parquet_receipt(stamp)
            )
        payload["config"] = {"table_format": "parquet"}
    (bundles / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_manifest_provenance_distinguishes_a_future_base_stamp_from_a_layout() -> None:
    base, physical = "a" * 64, "b" * 64
    benchmark = {
        "id": "tpch",
        "data_generator_backend": "benchbox-datagen",
        "data_generation_format": "parquet",
        "data_generation_hash": base,
        "data_generation_base_hash": base,
    }
    bundle = {"benchmark": benchmark, "config": {"table_format": "tbl"}}
    unknown = data_layout(bundle)
    assert unknown is not None and unknown.selector == "native-parquet-unverified"
    receipt = verified_parquet_receipt(base)
    benchmark["data_generation_layout"] = receipt
    layout = data_layout(bundle)
    assert layout is not None and layout.proven and layout.selector == f"native-parquet-v2-{receipt['digest']}"
    other = verified_parquet_receipt(base, "ZSTD")
    alternate = {"benchmark": {**benchmark, "data_generation_layout": other}}
    assert ResultExporter._check_generation_compatibility(bundle, alternate)["status"] == "incompatible"
    receipt["digest"] = physical
    complete = verified_parquet_receipt(base)
    partial_tables = {"nation": complete["tables"]["nation"]}
    from benchbox.core.results.comparison_identity import native_layout_digest

    partial = {**complete, "tables": partial_tables, "digest": native_layout_digest(base, partial_tables)}
    partial_layout = data_layout({"benchmark": {**benchmark, "data_generation_layout": partial}})
    assert partial_layout is not None and not partial_layout.proven
    damaged = data_layout(bundle)
    assert damaged is not None and not damaged.proven
    assert ResultExporter._check_generation_compatibility(bundle, alternate)["status"] == "unknown"
    benchmark["data_generation_version"] = 1
    alternate["benchmark"]["data_generation_version"] = 2
    assert ResultExporter._check_generation_compatibility(bundle, alternate)["status"] == "incompatible"
    cached = {
        "benchmark": {
            "id": "tpch",
            "data_generator_backend": "benchbox-datagen",
            "data_generation_hash": physical,
        }
    }
    assert data_layout(cached) is None
    assert ResultExporter._check_generation_compatibility(cached, cached)["status"] == "unknown"
    for recorded_format, expected in (("tbl", None), ("dat", None), ("parquet", f"native-parquet-{physical}")):
        cached["benchmark"]["data_generation_format"] = recorded_format
        layout = data_layout(cached)
        assert (layout.selector if layout is not None else None) == expected
    benchmark["data_generation_format"] = "tbl"
    bundle["config"]["table_format"] = "parquet"
    assert data_layout(bundle) is None


def test_native_layout_depth_does_not_change_historical_outcomes(tmp_path: Path) -> None:
    bundles = tmp_path / "data" / "bundles"
    bundles.mkdir(parents=True)
    _run(bundles, "nohash", "duckdb", 500.0)
    _run(
        bundles,
        "neutral",
        "datafusion",
        1000.0,
        stamp="a3d4867993df7a580ced7a429356856daff442d282b1d36b1f5ad79e3245d703",
        proven=False,
    )
    baseline = snapshot_script.compute_snapshot(bundles)
    baseline_medians = snapshot_script.compute_identity_medians(bundles)
    assert len(baseline_medians["today"]) == 2
    assert all(row["cohort_key"] == HISTORICAL_KEY for row in baseline_medians["today"])

    stamp, distinct = _identity(128), _identity(256)
    _run(bundles, "pilot1", "datafusion", 2000.0, stamp=stamp)
    _run(bundles, "pilot2", "datafusion", 3000.0, stamp=stamp)
    _run(bundles, "otherlayout", "duckdb", 1500.0, stamp=distinct)
    cohort = f"{HISTORICAL_KEY}/native-parquet-v2-{verified_parquet_receipt(stamp)['digest']}"
    other_cohort = f"{HISTORICAL_KEY}/native-parquet-v2-{verified_parquet_receipt(distinct)['digest']}"
    mixed = snapshot_script.compute_snapshot(bundles)
    medians = snapshot_script.compute_identity_medians(bundles)
    assert {name: mixed[name] for name in baseline} == baseline
    for producer in ("today", "rule"):
        assert [row for row in medians[producer] if row["cohort_key"] == HISTORICAL_KEY] == baseline_medians[producer]
        for name, expected_cohort in (("pilot1", cohort), ("pilot2", cohort), ("otherlayout", other_cohort)):
            (record,) = mixed[f"{name}.json"][producer]["ranks"].values()
            assert (record["cohort"], record["rank"], record["total"], record["exclusion_reason"]) == (
                expected_cohort,
                None,
                0,
                "below_native_layout_minimum",
            )
        (median,) = [row for row in medians[producer] if row["cohort_key"] == cohort]
        assert (median["run_count"], median["rank"], median["comparison_version"]) == (2, None, "1.2.3")
        assert median["median_score"] > 0

    _run(bundles, "pilot3", "duckdb", 3500.0, stamp=stamp)
    two_settings = snapshot_script.compute_snapshot(bundles)
    for producer in ("today", "rule"):
        (record,) = two_settings["pilot3.json"][producer]["ranks"].values()
        assert record["rank"] is None
        assert record["exclusion_reason"] == "below_native_layout_minimum"
    _run(bundles, "pilot4", "postgresql", 4000.0, stamp=stamp)
    deep = snapshot_script.compute_snapshot(bundles)
    for producer in ("today", "rule"):
        (first,) = deep["pilot1.json"][producer]["ranks"].values()
        (second,) = deep["pilot2.json"][producer]["ranks"].values()
        assert (first["rank"], second["rank"], first["total"], second["total"]) == (4, 3, 4, 4)
        (other,) = deep["otherlayout.json"][producer]["ranks"].values()
        assert other["rank"] is None

    out = tmp_path / "deep"
    ExplorerPipeline().run(tmp_path / "data", out)
    with duckdb.connect(str(out / "results.duckdb"), read_only=True) as con:
        ranks = con.execute(
            "SELECT rank, total_in_cohort FROM identity_medians WHERE cohort_key = ? ORDER BY rank", [cohort]
        ).fetchall()
        assert ranks == [(1, 3), (2, 3), (3, 3)]
        assert con.execute("SELECT platform_id, n_cohorts FROM meta_leaderboard ORDER BY platform_id").fetchall() == [
            ("datafusion", 1),
            ("duckdb", 1),
        ]


def test_native_layout_artifact_keeps_historical_links_and_exposes_shallow_cohort(tmp_path: Path) -> None:
    source = tmp_path / "data"
    bundles = source / "bundles"
    bundles.mkdir(parents=True)
    _run(bundles, "duckdb", "duckdb", 500.0)
    _run(bundles, "datafusion", "datafusion", 1000.0)
    stamp = _identity(128)
    layout = f"native-parquet-v2-{verified_parquet_receipt(stamp)['digest']}"
    _run(bundles, "pilot", "datafusion", 2000.0, stamp=stamp)
    out = tmp_path / "out"
    ExplorerPipeline().run(source, out, read_model_version=EXPLORER_LAYOUT_READ_MODEL_VERSION)
    with duckdb.connect(str(out / "results.duckdb"), read_only=True) as con:
        rows = con.execute(
            "SELECT DISTINCT data_layout, cohort_key, cohort_href, cohort_ranked_count, "
            "cohort_ranking_exclusion_reason FROM cohort_metadata ORDER BY data_layout NULLS FIRST"
        ).fetchall()
        href = "/results/tpch/?sf=1.0&phase=power"
        assert rows == [
            (None, "tpch-sf1-power", href, 2, None),
            (layout, f"tpch-sf1-power-{layout}", f"{href}&layout={layout}", 0, "below_native_layout_minimum"),
        ]
        for relation in ("results", "result_detail_metrics", "benchmark_matrix_cells", "benchmark_rankings"):
            assert con.execute(
                f"SELECT count(DISTINCT result_id) FROM {relation} WHERE data_layout = ?", [layout]
            ).fetchone() == (1,)
        assert con.execute(
            "SELECT rank, speedup_vs_best, power_score FROM benchmark_rankings WHERE data_layout = ?", [layout]
        ).fetchone() == (None, None, pytest.approx(2000.0))
        assert con.execute(
            "SELECT br.rank, m.rank, m.run_count FROM benchmark_rankings br JOIN identity_medians m "
            "USING (cohort_key, lane, variant_id, tuning_mode, comparison_version) WHERE br.data_layout = ?",
            [layout],
        ).fetchone() == (None, None, 1)
        assert con.execute("SELECT DISTINCT n_cohorts FROM meta_leaderboard").fetchall() == [(1,)]
        native_id = con.execute("SELECT result_id FROM results WHERE data_layout = ?", [layout]).fetchone()[0]

    with duckdb.connect(str(out / "results.duckdb")) as con:
        con.execute(
            "CREATE OR REPLACE VIEW result_detail_metrics AS "
            "SELECT * REPLACE (NULL::VARCHAR AS data_layout) FROM results"
        )
        for relation in ("benchmark_rankings", "benchmark_matrix_cells", "cohort_metadata"):
            con.execute(f"UPDATE {relation} SET data_layout = NULL WHERE result_id = ?", [native_id])
        errors = validate_database_queries(con, 24)
        for relation in ("result_detail_metrics", "benchmark_rankings", "benchmark_matrix_cells", "cohort_metadata"):
            assert f"{relation} data_layout differs from results" in errors

    older = tmp_path / "older"
    ExplorerPipeline().run(source, older, read_model_version=EXPLORER_WORKLOAD_READ_MODEL_VERSION)
    with duckdb.connect(str(older / "results.duckdb"), read_only=True) as con:
        assert con.execute("SELECT DISTINCT cohort_key, total_in_cohort FROM benchmark_rankings").fetchall() == [
            (HISTORICAL_KEY, 2)
        ]
        assert con.execute("SELECT is_ranking_eligible FROM results WHERE result_id = ?", [native_id]).fetchone() == (
            False,
        )
        assert con.execute("SELECT count(*) FROM short_ids WHERE result_id = ?", [native_id]).fetchone() == (1,)
    for historical in ("duckdb", "datafusion"):
        (bundles / f"{historical}.json").unlink()
    archive = tmp_path / "archive"
    ExplorerPipeline().run(source, archive, read_model_version=EXPLORER_WORKLOAD_READ_MODEL_VERSION)
    from _project.scripts.results_explorer_snapshot_invariants import check_snapshot

    assert check_snapshot(archive / "results.duckdb") == []
    with duckdb.connect(str(archive / "results.duckdb")) as con:
        con.execute("UPDATE metadata SET read_model_version = 24")
    assert check_snapshot(archive / "results.duckdb") == [
        "required browser scan benchmark_rankings must be non-empty: 0 row(s)",
        "required browser scan benchmark_matrix_cells must be non-empty: 0 row(s)",
    ]
    assert (older / "bundles" / f"{native_id}.json").is_file()


def test_legacy_native_layout_does_not_rank_even_with_three_settings(tmp_path: Path) -> None:
    source = tmp_path / "data"
    bundles = source / "bundles"
    bundles.mkdir(parents=True)
    stamp = _identity(128)
    for engine in ("duckdb", "datafusion", "postgresql"):
        _run(bundles, engine, engine, 1000.0, stamp=stamp, proven=False)
    _run(bundles, "duckdb-repeat", "duckdb", 3000.0, stamp=stamp, proven=False)
    out = tmp_path / "out"
    ExplorerPipeline().run(source, out)
    reason = "native_layout_provenance_incomplete"
    with duckdb.connect(str(out / "results.duckdb"), read_only=True) as con:
        for relation in ("results", "benchmark_rankings"):
            assert con.execute(
                f"SELECT DISTINCT is_ranking_eligible, ranking_exclusion_reason FROM {relation}"
            ).fetchall() == [(False, reason)]
        assert con.execute(
            "SELECT variant_id, rank, median_score, ranking_exclusion_reason FROM identity_medians ORDER BY variant_id"
        ).fetchall() == [
            ("datafusion", None, pytest.approx(1000.0), reason),
            ("postgresql", None, pytest.approx(1000.0), reason),
        ]
        assert con.execute(
            "SELECT DISTINCT rank, cohort_ranked_count, cohort_ranking_exclusion_reason FROM cohort_metadata"
        ).fetchall() == [(None, 0, reason)]
    for rows in snapshot_script.compute_identity_medians(bundles).values():
        assert [(row["variant_id"], row["rank"], row["ranking_exclusion_reason"]) for row in rows] == [
            ("datafusion", None, reason),
            ("postgresql", None, reason),
        ]


def test_explicit_native_parquet_without_fingerprint_keeps_runs_without_pooling(tmp_path: Path) -> None:
    fixtures = tmp_path / "bundles"
    fixtures.mkdir()
    for name, score in (("first", 1000.0), ("second", 2000.0)):
        payload = scored_minimal_bundle(score)
        payload["run"]["id"] = name
        payload["benchmark"].update(data_generator_backend="benchbox-datagen", data_generation_format="parquet")
        (fixtures / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    snapshot, medians = snapshot_script._compute(fixtures)
    assert medians == {"today": [], "rule": []}
    for producer in ("today", "rule"):
        ranks = [next(iter(row[producer]["ranks"].values())) for row in snapshot.values()]
        assert [(r["rank"], r["score"], r["exclusion_reason"]) for r in ranks] == [
            (None, 1000.0, "native_layout_provenance_incomplete"),
            (None, 2000.0, "native_layout_provenance_incomplete"),
        ]


def test_unrecorded_native_input_stays_browseable_without_joining_a_cohort(tmp_path: Path) -> None:
    from _project.scripts.results_explorer_snapshot_invariants import check_snapshot

    bundles = tmp_path / "data" / "bundles"
    bundles.mkdir(parents=True)
    for name, score, stamp in (("first", 1000.0, "b" * 64), ("second", 2000.0, None)):
        payload = scored_minimal_bundle(score)
        payload["run"]["id"] = name
        payload["benchmark"].update(data_generator_backend="benchbox-datagen", data_generation_hash=stamp)
        (bundles / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    snapshot, medians = snapshot_script._compute(bundles)
    assert len(snapshot) == 2
    assert medians == {"today": [], "rule": []}
    assert all(row[mode]["ranks"] == {} for row in snapshot.values() for mode in ("today", "rule"))
    out = tmp_path / "out"
    ExplorerPipeline().run(bundles.parent, out)
    path = out / "results.duckdb"
    assert check_snapshot(path) == []
    with duckdb.connect(str(path), read_only=True) as con:
        for table in ("benchmark_rankings", "benchmark_matrix_cells", "cohort_metadata", "identity_medians"):
            assert con.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        rows = con.execute(
            "SELECT d.result_id, d.power_score, d.data_layout, d.comparison_exclusion_reason, d.ranking_exclusion_reason "
            "FROM result_detail_metrics d JOIN short_ids s USING (result_id) ORDER BY d.power_score"
        ).fetchall()
        reason = "data_generation_format_unrecorded"
        assert [row[1:] for row in rows] == [
            (pytest.approx(1000.0), None, reason, reason),
            (pytest.approx(2000.0), None, reason, reason),
        ]
        assert all((out / "bundles" / f"{row[0]}.json").is_file() for row in rows)
