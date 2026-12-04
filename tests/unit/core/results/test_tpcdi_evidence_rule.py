from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.publishing.admission import publish_admission
from benchbox.core.results import corpus_rule
from benchbox.core.results.database import ResultDatabase
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.result_outcome import facts_from_json, facts_to_json
from benchbox.validation.bundle import validate_bundles
from tests.fixtures.tpcdi_result import close_tpcdi_status, complete_payload, open_rule_data, open_tpcdi_status

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def _block(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["benchmark"]["tpcdi"]


def _drop_block(payload: dict[str, Any]) -> None:
    del payload["benchmark"]["tpcdi"]


def _fail_audit(payload: dict[str, Any]) -> None:
    audit = _block(payload)["audit"]
    audit.update(tests_ok=0, failed=["DimTrade row count"], status="FAILED")


def _exclude_a_test(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["excluded"] = ["Audit table sources"]


def _no_tests(payload: dict[str, Any]) -> None:
    _block(payload)["audit"].update(tests_total=0, tests_ok=0)


def _alter_audit_status(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["status"] = "FAILED"


def _claim_ok_over_failures(payload: dict[str, Any]) -> None:
    _block(payload)["audit"].update(tests_ok=0, failed=["DimTrade row count"])


def _missing_visibility(payload: dict[str, Any]) -> None:
    _block(payload)["visibility"]["missing"] = ["no Visibility_2 ran before the end of the second incremental update"]


def _late_visibility(payload: dict[str, Any]) -> None:
    visibility = _block(payload)["visibility"]
    gap = {"from": "a", "to": "b", "seconds": 99.0, "late": True}
    visibility["late"] = [gap]
    visibility["gaps"].append(gap)


def _unflagged_late_gap(payload: dict[str, Any]) -> None:
    _block(payload)["visibility"]["gaps"].append({"from": "a", "to": "b", "seconds": 66.0, "late": False})


def _failed_visibility_query(payload: dict[str, Any]) -> None:
    _block(payload)["visibility"]["executions"][0]["error"] = "boom"


def _no_audit_visibility(payload: dict[str, Any]) -> None:
    executions = _block(payload)["visibility"]["executions"]
    executions[:] = [execution for execution in executions if execution["trigger"] != "audit"]


def _slow_first_update(payload: dict[str, Any]) -> None:
    _block(payload)["timing"]["reported_seconds"]["ei1"] = 3601


def _slow_second_update(payload: dict[str, Any]) -> None:
    _block(payload)["timing"]["reported_seconds"]["ei2"] = 3600.5


def _flagged_update(payload: dict[str, Any]) -> None:
    _block(payload)["validity"]["incremental_updates"][0]["over_limit"] = True


def _changed_staging(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["staging_unchanged"] = False


def _no_generation_hash(payload: dict[str, Any]) -> None:
    del payload["benchmark"]["data_generation_hash"]


def _invalid_run(payload: dict[str, Any]) -> None:
    _block(payload)["validity"].update(valid=False, reasons=["a reason"])


def _no_metric(payload: dict[str, Any]) -> None:
    del payload["summary"]["tpc_metrics"]["tpc_di_rps"]


def _zero_throughput(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["th"] = 0


def _float_rps(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["tpc_di_rps"] = 2501.5


def _inflated_rps(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["tpc_di_rps"] += 1


def _inflated_throughput(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["ti2"] *= 2


def _shortened_reported_time(payload: dict[str, Any]) -> None:
    _block(payload)["timing"]["reported_seconds"]["eh"] -= 1


def _inflated_row_count(payload: dict[str, Any]) -> None:
    _block(payload)["row_counts"]["rh"] *= 4


def _missing_timed_row(payload: dict[str, Any]) -> None:
    payload["queries"] = [row for row in payload["queries"] if row["id"] != "TDI_INCREMENTAL_2"]


def _altered_label(payload: dict[str, Any]) -> None:
    _block(payload)["label"] = "Derived from TPC-DI."


def _old_schema(payload: dict[str, Any]) -> None:
    payload["version"] = payload["result_schema_version"] = "2.6"


BROKEN: dict[str, tuple[Callable[[dict[str, Any]], None], str]] = {
    "missing block": (_drop_block, corpus_rule.TPCDI_RESULT_BLOCK_MISSING),
    "failed audit": (_fail_audit, "The audit passed 0 of 1 tests."),
    "failed test names": (_fail_audit, "The audit has failed tests: DimTrade row count."),
    "excluded test": (_exclude_a_test, "The audit excluded tests: Audit table sources."),
    "no tests": (_no_tests, "The audit ran no tests."),
    "altered audit status": (_alter_audit_status, "The audit status 'FAILED' disagrees with the recorded test counts."),
    "claimed ok over failures": (
        _claim_ok_over_failures,
        "The audit status 'OK' disagrees with the recorded test counts.",
    ),
    "missing visibility": (_missing_visibility, "Visibility evidence has 1 missing entries."),
    "late visibility": (_late_visibility, "Visibility evidence has 1 late entries."),
    "unflagged late gap": (_unflagged_late_gap, "The visibility gap from a to b is over 65 s."),
    "failed visibility query": (_failed_visibility_query, "A visibility query failed."),
    "no audit visibility": (_no_audit_visibility, "No visibility query ran in the audit phase."),
    "slow first update": (_slow_first_update, "The first incremental update took 3601 s, over the 3600 s limit."),
    "slow second update": (_slow_second_update, "The second incremental update took 3600.5 s, over the 3600 s limit."),
    "flagged update": (_flagged_update, "The incremental update for BatchID 2 is over the 3600 s limit."),
    "changed staging": (_changed_staging, "The DIGen staging files were not shown unchanged after loading."),
    "no generation hash": (_no_generation_hash, "The data generation hash is missing."),
    "invalid run": (_invalid_run, "The run is not valid: a reason"),
    "no metric": (_no_metric, "The metric tpc_di_rps is missing or not a positive integer."),
    "float metric": (_float_rps, "The metric tpc_di_rps is missing or not a positive integer."),
    "zero throughput": (_zero_throughput, "The metric th is missing or not positive."),
    "inflated metric": (_inflated_rps, "The metric tpc_di_rps does not follow from the row counts and reported times."),
    "inflated throughput": (
        _inflated_throughput,
        "The metric ti2 does not follow from the row counts and reported times.",
    ),
    "shortened reported time": (
        _shortened_reported_time,
        "The reported time eh is not its measured time rounded up to 0.1 s.",
    ),
    "inflated row count": (
        _inflated_row_count,
        "The metric tpc_di_rps does not follow from the row counts and reported times.",
    ),
    "missing timed row": (_missing_timed_row, "The timed query rows are missing: TDI_INCREMENTAL_2."),
    "altered label": (_altered_label, "The result label is not the TPC-DI derived-result label."),
    "old schema": (_old_schema, "The benchmark.tpcdi block requires result schema version 2.10 or later."),
}


def _write(tmp_path: Path, payload: dict[str, Any], name: str = "result.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _load(tmp_path: Path, payload: dict[str, Any]) -> Any:
    return load_result_file(_write(tmp_path, payload))[0]


def test_a_complete_bundle_has_no_problems() -> None:
    assert corpus_rule.tpcdi_evidence_problems(complete_payload()) == ()


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_every_gap_in_the_evidence_is_a_problem(name: str) -> None:
    breakage, expected = BROKEN[name]
    payload = complete_payload()
    breakage(payload)

    assert expected in corpus_rule.tpcdi_evidence_problems(payload)


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_the_validator_refuses_every_broken_bundle_with_one_error_per_problem(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    breakage, expected = BROKEN[name]
    payload = complete_payload()
    breakage(payload)

    (result,) = validate_bundles([_write(tmp_path, payload)])

    assert not result.ok
    assert expected in result.errors
    for problem in corpus_rule.tpcdi_evidence_problems(payload):
        assert problem in result.errors


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_a_broken_result_never_reads_passed_and_is_not_admitted(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    breakage, expected = BROKEN[name]
    payload = complete_payload()
    breakage(payload)
    if name == "old schema":
        payload["benchmark"]["tpcdi"] = copy.deepcopy(payload["benchmark"]["tpcdi"])

    try:
        result = _load(tmp_path, payload)
    except Exception as error:
        assert "requires schema version 2.10" in str(error)
        return

    assert result.validation_status == "NOT_VALIDATED"
    decision = publish_admission(result, "community")
    assert not decision.allowed
    assert decision.reason is not None


@pytest.mark.parametrize("scale", [0.01, 0.1, 1])
def test_a_complete_subscale_bundle_has_no_problems(scale: float) -> None:
    assert corpus_rule.tpcdi_evidence_problems(complete_payload(scale)) == ()


def test_a_complete_scale_three_bundle_is_accepted_only_with_an_open_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_tpcdi_status(monkeypatch)
    path = _write(tmp_path, complete_payload())

    (closed,) = validate_bundles([path])
    refused = publish_admission(load_result_file(path)[0], "community")

    assert closed.errors == ["TPC-DI bundles are not accepted while BenchBox reworks TPC-DI."]
    assert refused.allowed is False
    assert refused.reason == corpus_rule.TPCDI_CLOSED_REFUSAL

    open_tpcdi_status(monkeypatch)
    (opened,) = validate_bundles([path])
    result = load_result_file(path)[0]

    assert opened.ok, opened.errors
    assert result.validation_status.upper() == "PASSED"
    assert publish_admission(result, "community").allowed


def test_the_closed_data_keeps_tpcdi_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    close_tpcdi_status(monkeypatch)
    assert corpus_rule.load_data()["support_status"]["tpcdi"] == "document_only"
    assert corpus_rule.tpcdi_open() is False
    assert corpus_rule.tpcdi_open(open_rule_data()) is True


def test_scale_three_gets_the_own_lane_without_a_compliance_class() -> None:
    facts = corpus_rule.facts_from_result(complete_payload())
    data = open_rule_data()

    outcome = corpus_rule.derive_outcome(facts, data=data)

    assert (outcome.class_name, outcome.public_admission, outcome.maintainer_admission) == (
        corpus_rule.CLASS_NONE,
        True,
        True,
    )
    assert outcome.lanes == (corpus_rule.LANE_OWN,)
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL,)
    assert corpus_rule.public_refusal_for_facts(facts, data) is None


@pytest.mark.parametrize("scale", [4, 7])
def test_a_nonstandard_scale_is_admitted_unranked_and_labelled_nonstandard(
    scale: float, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = complete_payload(scale)
    facts = corpus_rule.facts_from_result(payload)
    data = open_rule_data()

    outcome = corpus_rule.derive_outcome(facts, data=data)

    assert outcome.public_admission and outcome.maintainer_admission
    assert outcome.lanes == ()
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL, corpus_rule.NONSTANDARD_SCALE_LABEL)
    assert not outcome.ranked

    open_tpcdi_status(monkeypatch)
    path = _write(tmp_path, payload)
    (validated,) = validate_bundles([path])
    assert validated.ok, validated.errors
    assert any("nonstandard-scale" in warning for warning in validated.warnings)
    assert publish_admission(load_result_file(path)[0], "community").allowed


def test_closed_data_refuses_every_outcome_even_for_a_complete_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    close_tpcdi_status(monkeypatch)
    facts = corpus_rule.facts_from_result(complete_payload())

    outcome = corpus_rule.derive_outcome(facts)

    assert not outcome.public_admission and not outcome.maintainer_admission
    assert outcome.lanes == ()
    assert corpus_rule.public_refusal_for_facts(facts) == corpus_rule.TPCDI_CLOSED_REFUSAL


def test_facts_carry_the_problems_through_the_stored_json() -> None:
    payload = complete_payload()
    _changed_staging(payload)
    facts = corpus_rule.facts_from_result(payload)
    restored = facts_from_json(facts_to_json(facts))
    changed = "The DIGen staging files were not shown unchanged after loading."

    assert facts.tpcdi_problems == (changed,)
    assert restored is not None and restored.tpcdi_problems == facts.tpcdi_problems
    assert corpus_rule.public_refusal_for_facts(restored) == changed


def test_an_old_stored_row_without_the_problems_reads_as_block_missing() -> None:
    old = json.loads(facts_to_json(corpus_rule.facts_from_result(complete_payload())))
    del old["tpcdi_problems"]

    restored = facts_from_json(json.dumps(old))

    assert restored is not None
    assert restored.tpcdi_problems == (corpus_rule.TPCDI_RESULT_BLOCK_MISSING,)
    other = dict(old, benchmark="tpch")
    assert facts_from_json(json.dumps(other)).tpcdi_problems is None


def test_the_legacy_withdrawn_check_stays_ahead_of_the_evidence_rule() -> None:
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    result = make_benchmark_results(benchmark_id="tpcdi", benchmark_name="TPC-DI", validation_status="PASSED")
    result.execution_metadata = {**(result.execution_metadata or {}), "legacy_result_note": "legacy"}

    assert publish_admission(result, "community").code == "legacy_tpcdi"


def test_the_database_stores_a_tpcdi_row_never_ranks_it_and_never_trusts_a_stale_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    path = _write(tmp_path, complete_payload())
    result, payload = load_result_file(path)
    database = ResultDatabase(tmp_path / "results.db")

    database.store_result(result, data=payload)
    stored = database.get_result(result.execution_id)

    assert stored is not None
    assert stored.validation_status == "PASSED"
    assert stored.outcome.public_admission
    for include_unofficial in (False, True):
        assert database.calculate_rankings("tpcdi", 3.0, include_unofficial=include_unofficial) == []
        assert database.calculate_rankings("TPC-DI", 3, include_unofficial=include_unofficial) == []

    close_tpcdi_status(monkeypatch)
    reopened = database.get_result(result.execution_id)

    assert reopened is not None
    assert reopened.validation_status == "NOT_VALIDATED"
    assert database.count_results(benchmark="TPC-DI") == 1


def test_a_stored_row_without_problems_reads_not_validated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    result, payload = load_result_file(_write(tmp_path, complete_payload()))
    database = ResultDatabase(tmp_path / "results.db")
    database.store_result(result, data=payload)
    old = json.loads(facts_to_json(corpus_rule.facts_from_result(payload)))
    del old["tpcdi_problems"]
    with database._connection() as connection:
        connection.execute("UPDATE results SET facts_json = ?", (json.dumps(old),))
        connection.commit()

    stored = database.get_result(result.execution_id)

    assert stored is not None
    assert stored.validation_status == "NOT_VALIDATED"


@pytest.mark.parametrize("spelling", ["tpcdi", "TPC-DI", "tpc_di", " TPCDI "])
def test_the_rankings_command_says_why_nothing_is_ranked(spelling: str, tmp_path: Path) -> None:
    runner = CliRunner()

    output = runner.invoke(
        cli, ["report", "rankings", "-b", spelling, "-s", "3", "--db-path", str(tmp_path / "results.db")]
    ).output

    flat = " ".join(output.split())
    assert "never ranked in the local results database" in flat
    assert "TPC_DI_RPS" in flat
    assert "https://benchbox.dev/results/" in flat


@pytest.mark.parametrize("ranked", ["TPC-H", "TPC-DS"])
def test_the_rankings_command_names_stored_tpcdi_rows_whatever_benchmark_it_ranks(
    ranked: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    result, payload = load_result_file(_write(tmp_path, complete_payload()))
    db_path = tmp_path / "results.db"
    ResultDatabase(db_path).store_result(result, data=payload)

    output = CliRunner().invoke(cli, ["report", "rankings", "-b", ranked, "-s", "1", "--db-path", str(db_path)]).output

    flat = " ".join(output.split())
    assert "never ranked in the local results database" in flat
    assert "https://benchbox.dev/results/" in flat
