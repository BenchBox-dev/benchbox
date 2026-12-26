from __future__ import annotations

import json
from pathlib import Path

import pytest

from _project.scripts.explorer_pipeline.transformer import BundleTransformer
from benchbox.core.execution_variant import platform_name_without_sql_mode, resolve_variant_platform_id
from scripts import generate_corpus_inventory, verify_seed_intake as verifier

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BUNDLE = (
    Path(__file__).resolve().parents[2] / "fixtures" / "results" / "tpcdi_sf3_pyspark_sql_20261226_170020_3d283291.json"
)


def _payload() -> dict:
    return json.loads(BUNDLE.read_text(encoding="utf-8"))


def test_a_published_pyspark_sql_bundle_resolves_to_pyspark() -> None:
    payload = _payload()

    assert payload["platform"]["name"] == "PySpark SQL"
    assert resolve_variant_platform_id(("PySpark SQL",), payload["config"]["mode"]) == "pyspark"


def test_the_explorer_lists_the_bundle_under_pyspark_in_sql_mode() -> None:
    entry = BundleTransformer().to_manifest_entry(BUNDLE)

    assert (entry.platform, entry.platform_id, entry.variant_id) == ("PySpark", "pyspark", "pyspark-sql")
    assert entry.variant_label == "PySpark (SQL)"


def test_corpus_identity_and_inventory_name_the_sql_mode_once() -> None:
    validator = verifier.load_repo_module("results-data/validate_corpus.py")
    identity = validator._variant_aware_identity(_payload(), "PySpark SQL", BUNDLE)

    assert identity == "pyspark-sql"
    assert generate_corpus_inventory._cohort_member(BUNDLE, "PySpark SQL") == "PySpark (SQL)"


def test_seed_intake_accepts_the_bundle_for_the_pyspark_cell() -> None:
    suffix = "tpcdi--pyspark--sf3"
    cell = verifier.Cell(
        suffix, {BUNDLE.name: BUNDLE.read_bytes()}, {f"{suffix}.txt": b"tpcdi / pyspark / sf3\teligible\n"}
    )

    verifier.check_primary(cell, BUNDLE.name, _payload(), verifier.load_repo_module("results-data/validate_corpus.py"))


@pytest.mark.parametrize("name", ["Databricks SQL", "Microsoft Fabric Lakehouse SQL", "DataFusion", "PostgreSQL"])
def test_platforms_whose_own_name_ends_in_sql_keep_their_name(name: str) -> None:
    assert platform_name_without_sql_mode(name) == name
