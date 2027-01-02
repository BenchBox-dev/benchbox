from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.results.corpus_rule import (
    LANE_OWN,
    derive_outcome,
    facts_from_result,
    load_data,
    public_refusal_for_facts,
    replaced_tpcdi_methods,
    tpcdi_evidence_problems,
)
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.result_outcome import facts_from_json, facts_to_json, outcome_for_result
from benchbox.core.tpcdi.platform_profile import profile_for
from tests.fixtures.tpcdi_result import as_polars_dataframe, complete_payload

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def _defect(batch: int, attribute: str, clause: str) -> dict[str, Any]:
    return {
        "data_set": "DimCustomer",
        "batch": batch,
        "attribute": attribute,
        "clause": clause,
        "digen_value": 4,
        "recount_value": 2,
    }


def test_approved_applied_corrections_match_recounted_defects_regardless_of_order() -> None:
    payload = complete_payload()
    defects = [_defect(1, "C_TIER_INV", "4.5.4.4"), _defect(3, "C_DOB_TY", "4.6.4.5")]
    payload["benchmark"]["tpcdi"]["answer_key"] = {
        "defects": defects,
        "corrections": [dict(row, applied=True) for row in reversed(defects)],
    }
    assert tpcdi_evidence_problems(payload) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [("data_set", "DimTrade"), ("batch", 0), ("attribute", "C_UNKNOWN"), ("clause", "4.6.4.4"), ("recount_value", 4)],
)
def test_matching_rows_cannot_change_an_unapproved_target_or_report_a_noop(field: str, value: Any) -> None:
    payload = complete_payload()
    row = _defect(1, "C_TIER_INV", "4.5.4.4")
    row[field] = value
    payload["benchmark"]["tpcdi"]["answer_key"] = {"defects": [row], "corrections": [dict(row, applied=True)]}
    assert any("answer-key" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize("change", ["add", "omit", "duplicate", "mismatch", "unapplied"])
def test_corrections_must_match_each_defect_exactly_once(change: str) -> None:
    payload = complete_payload()
    defect = _defect(1, "C_TIER_INV", "4.5.4.4")
    correction = dict(defect, applied=True)
    defects, corrections = [defect], [correction]
    if change == "add":
        defects.clear()
    elif change == "omit":
        corrections.clear()
    elif change == "duplicate":
        defects.append(dict(defect))
        corrections.append(dict(correction))
    elif change == "mismatch":
        correction["digen_value"] += 1
    else:
        correction["applied"] = False
    payload["benchmark"]["tpcdi"]["answer_key"] = {"defects": defects, "corrections": corrections}
    assert any("answer-key" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize(
    ("field", "value"),
    [("base", "other-etl@1234567"), ("canonical_dialect", "sqlite"), ("sql_sha256", "f" * 64), ("departures_kept", [])],
)
def test_etl_profile_rejects_plausible_but_foreign_provenance(field: str, value: Any) -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["etl"][field] = value
    assert any("ETL provenance" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize("strategy", ["ingest", "xml", "apply", "boolean"])
def test_etl_profile_rejects_a_substituted_strategy(strategy: str) -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["etl"]["strategies"][strategy] = "alternate"
    assert any("ETL provenance" in problem for problem in tpcdi_evidence_problems(payload))


def _payload(*, name: str | None, platform: str | None, strategies: dict[str, str] | None = None) -> dict[str, Any]:
    payload = complete_payload()
    etl = payload["benchmark"]["tpcdi"]["etl"]
    if platform is None:
        etl.pop("platform", None)
    else:
        etl["platform"] = platform
    if strategies is not None:
        etl["strategies"] = strategies
    if name is None:
        payload["platform"].pop("name", None)
    else:
        payload["platform"]["name"] = name
    return payload


def _provenance_refused(payload: dict[str, Any]) -> bool:
    return any("ETL provenance" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize("platform", ["duckdb", "datafusion", "clickhouse-local"])
def test_only_duckdb_accepts_the_original_trade_alert_sql(platform: str) -> None:
    profile = profile_for(platform, "sql")
    assert profile is not None
    payload = _payload(name=platform, platform=platform, strategies=profile.strategy_labels())
    payload["benchmark"]["tpcdi"]["etl"]["sql_sha256"] = (
        "7ddf0e04e38138a70a391be38cbb585b10374f837d56ba7481b30153e18f71d9"
    )
    assert _provenance_refused(payload) == (platform != "duckdb")
    payload["version"] = payload["result_schema_version"] = "2.12"
    del payload["benchmark"]["tpcdi"]["audit"]["executed_sql_sha256"]
    assert _provenance_refused(payload) == (platform != "duckdb")


def test_earlier_accepted_values_keep_validating_and_unaccepted_ones_fail() -> None:
    profile = profile_for("datafusion", "sql")
    assert profile is not None
    payload = _payload(name="DataFusion", platform="datafusion", strategies=profile.strategy_labels())
    tpcdi = payload["benchmark"]["tpcdi"]
    earlier_sequence = ["flag_comparisons_to_boolean"]
    tpcdi["etl"]["sql_sha256"] = "1" * 64
    tpcdi["audit"]["executed_sql_sha256"] = "2" * 64
    tpcdi["audit"]["approved_modifications"] = earlier_sequence
    rule = copy.deepcopy(load_data())
    assert len(tpcdi_evidence_problems(payload, rule)) == 3

    rule["tpcdi_etl"]["accepted_sql_sha256"]["datafusion:sql"].insert(0, "1" * 64)
    rule["tpcdi_audit"]["accepted_audit_receipts"]["datafusion:sql"].insert(
        0, {"sql_sha256": "2" * 64, "modifications": earlier_sequence}
    )
    assert tpcdi_evidence_problems(payload, rule) == ()


@pytest.mark.parametrize("entry", [["flag_comparisons_to_boolean"], {"id": "flag_comparisons_to_boolean"}])
def test_a_malformed_modification_entry_is_refused_not_raised(entry: Any) -> None:
    profile = profile_for("datafusion", "sql")
    assert profile is not None
    payload = _payload(name="DataFusion", platform="datafusion", strategies=profile.strategy_labels())
    payload["benchmark"]["tpcdi"]["audit"]["approved_modifications"] = [entry]
    assert any("approved registry" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize(
    ("digest", "modifications", "problem"),
    [
        ("2" * 64, ["flag_comparisons_to_boolean"], None),
        ("2" * 64, ["cast_message_data_to_bigint"], None),
        ("3" * 64, ["flag_comparisons_to_boolean"], "do not belong to the executed audit SQL receipt"),
    ],
)
def test_each_accepted_sequence_is_bound_to_its_audit_sql(
    digest: str, modifications: list[str], problem: str | None
) -> None:
    profile = profile_for("datafusion", "sql")
    assert profile is not None
    payload = _payload(name="DataFusion", platform="datafusion", strategies=profile.strategy_labels())
    audit = payload["benchmark"]["tpcdi"]["audit"]
    audit["executed_sql_sha256"] = digest
    audit["approved_modifications"] = modifications
    rule = copy.deepcopy(load_data())
    rule["tpcdi_audit"]["accepted_audit_receipts"]["datafusion:sql"].extend(
        {"sql_sha256": sql, "modifications": [label]}
        for sql, label in (
            ("2" * 64, "flag_comparisons_to_boolean"),
            ("2" * 64, "cast_message_data_to_bigint"),
            ("3" * 64, "cast_message_data_to_bigint"),
        )
    )

    problems = tpcdi_evidence_problems(payload, rule)

    assert problems == () if problem is None else any(problem in found for found in problems)


def test_a_result_is_checked_against_the_strategies_of_its_own_platform() -> None:
    own = profile_for("datafusion", "sql").strategy_labels()
    assert not _provenance_refused(_payload(name="DataFusion", platform="datafusion", strategies=own))


def test_audit_requires_the_platforms_own_rewrites_in_order() -> None:
    profile = profile_for("datafusion", "sql")
    assert profile is not None
    payload = _payload(name="DataFusion", platform="datafusion", strategies=profile.strategy_labels())
    audit = payload["benchmark"]["tpcdi"]["audit"]
    audit["approved_modifications"] = list(profile.approved_modifications)
    audit["executed_sql_sha256"] = load_data()["tpcdi_audit"]["accepted_audit_receipts"]["datafusion:sql"][-1][
        "sql_sha256"
    ]
    assert not tpcdi_evidence_problems(payload)
    audit["approved_modifications"].reverse()
    assert any("approved sequence" in problem for problem in tpcdi_evidence_problems(payload))
    audit["approved_modifications"] = ["lowercase_identifiers"]
    assert any("approved registry" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize(("platform", "name"), [("datafusion", "DataFusion"), ("clickhouse-local", "ClickHouse Local")])
def test_platform_audit_receipt_must_match_its_pinned_statements(platform: str, name: str) -> None:
    profile = profile_for(platform, "sql")
    assert profile is not None
    payload = _payload(name=name, platform=platform, strategies=profile.strategy_labels())
    audit = payload["benchmark"]["tpcdi"]["audit"]
    pins = load_data()["tpcdi_audit"]["accepted_audit_receipts"]
    audit["approved_modifications"] = list(profile.approved_modifications)
    audit["executed_sql_sha256"] = pins[f"{platform}:sql"][-1]["sql_sha256"]
    assert not tpcdi_evidence_problems(payload)

    problem = "The executed audit SQL receipt is missing or does not match the shipped TPC-DI profile."
    audit["executed_sql_sha256"] = pins["duckdb:sql"][-1]["sql_sha256"]
    assert problem in tpcdi_evidence_problems(payload)
    del audit["executed_sql_sha256"]
    assert problem in tpcdi_evidence_problems(payload)
    payload["version"] = payload["result_schema_version"] = "2.12"
    assert problem in tpcdi_evidence_problems(payload)


@pytest.mark.parametrize("platform", ["postgresql", "databend"])
def test_guarded_audits_cannot_claim_the_previous_statement_receipt(platform: str) -> None:
    profile = profile_for(platform)
    assert profile is not None
    payload = _payload(name=platform, platform=platform, strategies=profile.strategy_labels())
    audit = payload["benchmark"]["tpcdi"]["audit"]
    receipts = load_data()["tpcdi_audit"]["accepted_audit_receipts"][f"{platform}:sql"]
    previous = next(row for row in receipts if "decorrelate_aggregate_scalar_subqueries" in row["modifications"])
    audit["executed_sql_sha256"] = previous["sql_sha256"]
    audit["approved_modifications"] = previous["modifications"]
    assert not tpcdi_evidence_problems(payload)
    audit["approved_modifications"] = list(profile.approved_modifications)
    assert any("do not belong to the executed audit SQL receipt" in error for error in tpcdi_evidence_problems(payload))


def test_a_result_claiming_another_platforms_strategies_is_rejected() -> None:
    claimed = profile_for("duckdb", "sql").strategy_labels()
    assert _provenance_refused(_payload(name="DataFusion", platform="datafusion", strategies=claimed))


def test_a_recorded_platform_that_disagrees_with_the_result_platform_is_rejected() -> None:
    claimed = profile_for("duckdb", "sql").strategy_labels()
    assert _provenance_refused(_payload(name="DataFusion", platform="duckdb", strategies=claimed))


def test_a_bundle_recorded_before_the_platform_was_named_falls_back_to_the_result_platform() -> None:
    assert complete_payload()["benchmark"]["tpcdi"]["etl"]["platform"] == "duckdb"
    assert not _provenance_refused(_payload(name="DuckDB", platform=None))


def test_a_result_that_names_no_platform_anywhere_is_rejected() -> None:
    assert _provenance_refused(_payload(name=None, platform=None))


def test_a_platform_without_shipped_strategies_is_rejected() -> None:
    assert _provenance_refused(_payload(name="SomeOtherEngine", platform="someotherengine"))


@pytest.mark.parametrize(
    ("result", "strategy", "published"),
    [
        (lambda: complete_payload(), "xml", "webbed"),
        (lambda: as_polars_dataframe(complete_payload()), "ingest", "polars_csv"),
    ],
    ids=["duckdb-xml", "polars-ingest"],
)
def test_a_published_strategy_label_that_changed_keeps_validating(result, strategy: str, published: str) -> None:
    payload = result()
    strategies = payload["benchmark"]["tpcdi"]["etl"]["strategies"]
    assert strategies[strategy] != published
    assert not _provenance_refused(payload)

    strategies[strategy] = published

    assert not _provenance_refused(payload)


@pytest.mark.parametrize(
    ("platform", "strategy", "recorded", "replaced"),
    [
        ("duckdb", "xml", "webbed", ("webbed",)),
        ("starrocks", "apply", "shadow_swap", ("shadow_swap",)),
        ("doris", "apply", "shadow_swap", ("shadow_swap",)),
        ("datafusion", "apply", "shadow_swap", ()),
        ("duckdb", "xml", "client_python", ()),
    ],
)
def test_a_method_counts_as_replaced_only_where_the_platform_no_longer_uses_it(
    platform: str, strategy: str, recorded: str, replaced: tuple[str, ...]
) -> None:
    labels = {**profile_for(platform).strategy_labels(), strategy: recorded}

    assert replaced_tpcdi_methods(_payload(name=platform, platform=platform, strategies=labels)) == replaced


@pytest.mark.parametrize("known_defects", [["superseded-measurement-method"], None])
def test_a_loaded_result_keeps_the_defect_its_manifest_records(tmp_path: Path, known_defects: list[str] | None) -> None:
    bundle = tmp_path / "result.json"
    bundle.write_text(json.dumps(complete_payload()), encoding="utf-8")
    bundle.with_suffix(".manifest.json").write_text(json.dumps({"known_defects": known_defects}), encoding="utf-8")

    result, _ = load_result_file(bundle)

    assert outcome_for_result(result).held_reason == ("known_defect" if known_defects else None)


def test_the_last_accepted_strategies_are_the_ones_each_platform_ships() -> None:
    for key, accepted in load_data()["tpcdi_etl"]["accepted_strategies"].items():
        platform, mode = key.split(":")
        assert accepted[-1] == profile_for(platform, mode).strategy_labels(), key


def test_a_replaced_measurement_method_is_accepted_and_unranked_by_its_manifest() -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["etl"]["strategies"]["xml"] = "webbed"
    facts = facts_from_result(payload, known_defects=["superseded-measurement-method"])
    outcome = derive_outcome(facts_from_json(facts_to_json(facts)))

    assert tpcdi_evidence_problems(payload) == ()
    assert public_refusal_for_facts(facts) is None
    assert (outcome.lanes, outcome.held_reason, outcome.score_source) == ((), "known_defect", None)
    assert (outcome.public_admission, outcome.maintainer_admission) == (True, True)


@pytest.mark.parametrize("payload", [complete_payload(), as_polars_dataframe(complete_payload())])
def test_a_complete_result_without_a_recorded_defect_is_ranked(payload: dict) -> None:
    assert derive_outcome(facts_from_result(payload)).lanes == (LANE_OWN,)
