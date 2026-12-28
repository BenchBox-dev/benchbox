from __future__ import annotations

import json
from pathlib import Path

import pytest

from _project.scripts.explorer_pipeline.transformer import BundleTransformer
from benchbox.core.execution_variant import platform_name_without_sql_mode, resolve_variant_platform_id
from benchbox.core.results import corpus_rule
from benchbox.core.tpcdi.platform_profile import profile_for
from scripts import generate_corpus_inventory, verify_seed_intake as verifier
from tests.fixtures.tpcdi_result import complete_payload

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _pyspark_sql_payload() -> dict:
    payload = complete_payload()
    payload["platform"].update(name="PySpark SQL", version="4.2.0")
    payload["export"] = {"anonymized": True}
    for section in ("execution", "config"):
        payload.setdefault(section, {})["mode"] = "sql"
    profile = profile_for("pyspark", "sql")
    rule = corpus_rule.load_data()
    block, key = payload["benchmark"]["tpcdi"], "pyspark:sql"
    block["etl"].update(
        platform="pyspark",
        strategies=profile.strategy_labels(),
        sql_sha256=rule["tpcdi_etl"]["accepted_sql_sha256"][key][-1],
    )
    block["audit"].update(
        approved_modifications=list(profile.approved_modifications),
        executed_sql_sha256=rule["tpcdi_audit"]["accepted_audit_receipts"][key][-1]["sql_sha256"],
    )
    return payload


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    payload = _pyspark_sql_payload()
    path = tmp_path / f"tpcdi_sf3_pyspark_sql_{payload['run']['id']}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _read(bundle: Path) -> dict:
    return json.loads(bundle.read_text(encoding="utf-8"))


def test_a_pyspark_sql_result_resolves_to_pyspark() -> None:
    payload = _pyspark_sql_payload()

    assert payload["platform"]["name"] == "PySpark SQL"
    assert resolve_variant_platform_id(("PySpark SQL",), payload["config"]["mode"]) == "pyspark"


def test_the_explorer_lists_the_bundle_under_pyspark_in_sql_mode(bundle: Path) -> None:
    entry = BundleTransformer().to_manifest_entry(bundle)

    assert (entry.platform, entry.platform_id, entry.variant_id) == ("PySpark", "pyspark", "pyspark-sql")
    assert entry.variant_label == "PySpark (SQL)"


def test_corpus_identity_and_inventory_name_the_sql_mode_once(bundle: Path) -> None:
    validator = verifier.load_repo_module("results-data/validate_corpus.py")
    identity = validator._variant_aware_identity(_read(bundle), "PySpark SQL", bundle)

    assert identity == "pyspark-sql"
    assert generate_corpus_inventory._cohort_member(bundle, "PySpark SQL") == "PySpark (SQL)"


def test_seed_intake_accepts_the_bundle_for_the_pyspark_cell(bundle: Path) -> None:
    suffix = "tpcdi--pyspark--sf3"
    cell = verifier.Cell(
        suffix, {bundle.name: bundle.read_bytes()}, {f"{suffix}.txt": b"tpcdi / pyspark / sf3\teligible\n"}
    )

    verifier.check_primary(
        cell, bundle.name, _read(bundle), verifier.load_repo_module("results-data/validate_corpus.py")
    )


@pytest.mark.parametrize("name", ["Databricks SQL", "Microsoft Fabric Lakehouse SQL", "DataFusion", "PostgreSQL"])
def test_platforms_whose_own_name_ends_in_sql_keep_their_name(name: str) -> None:
    assert platform_name_without_sql_mode(name) == name
