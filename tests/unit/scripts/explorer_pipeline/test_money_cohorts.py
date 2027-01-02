from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_float_and_exact_money_results_are_ranked_in_separate_cohorts(tmp_path: Path) -> None:
    bundles = tmp_path / "data" / "bundles"
    bundles.mkdir(parents=True)
    for platform, version in (("duckdb", "0.6.0"), ("community", "0.6.1"), ("sqlite", "0.6.0"), ("polars", "0.6.1")):
        bundle = scored_minimal_bundle()
        if platform == "polars":
            bundle["config"]["money_type"] = "float"
        bundle["run"]["id"] = f"run-{platform}"
        bundle["platform"]["name"] = platform
        bundle["export"] = {"benchbox_version": version}
        if version == "0.6.0":
            del bundle["config"]["money_type"]
        (bundles / f"{platform}.json").write_text(json.dumps(bundle), encoding="utf-8")

    ExplorerPipeline().run(tmp_path / "data", tmp_path / "out", bundle_url_prefix="/results/data/bundles")
    with duckdb.connect(str(tmp_path / "out" / "results.duckdb"), read_only=True) as connection:
        rows = connection.execute(
            "SELECT platform_id, variant_id, variant_label, cohort_key, cohort_ranked_count FROM benchmark_rankings"
        ).fetchall()
        cohorts = connection.execute("SELECT platform_id, money_arithmetic FROM cohort_metadata").fetchall()

    by_platform = {row[0]: row[1:] for row in rows}
    assert by_platform["sqlite"][:2] == ("sqlite=float", "sqlite (float money)")
    assert by_platform["sqlite"][2].endswith("/float-money")
    assert by_platform["sqlite"][3] == 2
    assert by_platform["polars"][2] == by_platform["sqlite"][2]
    assert by_platform["duckdb"][2] == by_platform["community"][2] != by_platform["sqlite"][2]
    assert by_platform["duckdb"][3] == 2
    assert dict(cohorts) == {"duckdb": "exact", "community": "exact", "sqlite": "float", "polars": "float"}


def test_identical_results_are_grouped_by_stored_money_type_in_the_snapshot(tmp_path: Path) -> None:
    bundles = tmp_path / "data" / "bundles"
    bundles.mkdir(parents=True)
    for run, money_type in (("exact", "decimal"), ("float", "float"), ("unrecorded", None)):
        for platform in ("duckdb", "datafusion"):
            bundle = scored_minimal_bundle()
            bundle["run"]["id"] = f"run-{run}-{platform}"
            bundle["platform"]["name"] = platform
            bundle["export"] = {"benchbox_version": "0.6.1"}
            if money_type:
                bundle["config"]["money_type"] = money_type
            else:
                del bundle["config"]["money_type"]
            (bundles / f"{run}-{platform}.json").write_text(json.dumps(bundle), encoding="utf-8")

    ExplorerPipeline().run(tmp_path / "data", tmp_path / "out", bundle_url_prefix="/results/data/bundles")
    with duckdb.connect(str(tmp_path / "out" / "results.duckdb"), read_only=True) as connection:
        results = connection.execute("SELECT money_arithmetic, result_id FROM results").fetchall()
        rankings = connection.execute(
            "SELECT money_arithmetic, cohort_key, cohort_ranked_count, variant_label FROM benchmark_rankings"
        ).fetchall()

    one_per_platform = ["exact", "exact", "float", "float", "unknown", "unknown"]
    assert sorted(row[0] for row in results) == one_per_platform
    assert len({row[1] for row in rankings}) == 3
    assert [row[2] for row in rankings] == [2] * 6
    assert sorted(row[0] for row in rankings) == one_per_platform
    assert all("unknown money" in row[3] for row in rankings if row[0] == "unknown")
