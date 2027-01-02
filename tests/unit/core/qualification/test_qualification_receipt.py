import time
from datetime import timedelta, timezone

import pytest

from benchbox.core.qualification.receipt import (
    QualificationReceipt,
    StatementResult,
    statement_verdict,
)
from benchbox.core.results.query_status import (
    QUALIFICATION_ERROR_STATUS as ERROR,
    QUALIFICATION_FAILED_STATUS as FAILED,
    QUALIFICATION_PASSED_STATUS as PASSED,
    qualification_receipt_problems as receipt_problems,
)
from tests.fixtures.qualification_receipts import ENDED_AT, LOAD_STARTED_AT, RUN_TIMESTAMP, make_receipt

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _receipt(*verdicts: str, expected: tuple[str, ...] = ("1", "2")) -> QualificationReceipt:
    statements = tuple(
        StatementResult(str(index + 1), "h", 1, 1, verdict, 0.0) for index, verdict in enumerate(verdicts)
    )
    return QualificationReceipt("tpch", {}, {}, {}, {}, {}, {}, expected, statements, "a", "b")


def test_status_follows_verdicts():
    assert _receipt("match", "classified:display_precision").status == PASSED
    assert _receipt("match", "mismatch").status == FAILED
    assert _receipt("mismatch", "error").status == ERROR


def test_missing_statement_is_an_error():
    assert _receipt("match").status == ERROR


def test_totals_count_each_verdict_kind():
    totals = _receipt("match", "classified:tied_order").totals
    assert (totals["statements"], totals["match"], totals["classified"], totals["mismatch"]) == (2, 1, 1, 0)


def test_statement_verdict():
    strict = {"state": "strict"}
    assert statement_verdict("match", strict, []) == "match"
    assert statement_verdict("mismatch", {"state": "classified", "classes": ["a", "b"]}, []) == "classified:a+b"
    assert statement_verdict("mismatch", {"state": "unclassified"}, ["x"]) == "mismatch"
    assert statement_verdict("error", {"state": "unclassified"}, ["x"]) == "error"


def test_to_dict_carries_status_and_entries():
    payload = _receipt("match", "match").to_dict()
    assert payload["status"] == PASSED
    assert [entry["statement"] for entry in payload["statements"]] == ["1", "2"]
    assert payload["expected_statements"] == ["1", "2"]


def test_an_unknown_verdict_fails_the_receipt():
    assert _receipt("match", "surprise").status == FAILED


def _problems(receipt, **overrides):
    binding = {
        "benchmark_id": "tpch",
        "run_id": "run-1",
        "run_timestamp": RUN_TIMESTAMP.isoformat(),
        "platform": "PlatformA",
    }
    return receipt_problems(receipt, **{**binding, **overrides})


def test_a_receipt_recorded_by_this_run_has_no_problems():
    assert _problems(make_receipt()) == []
    assert _problems(make_receipt("tpcds"), benchmark_id="tpcds") == []


@pytest.mark.parametrize(
    "name", ["tpch_qualification", "tpch_qualification_sf1_notuning_noconstraints", "run_qualification"]
)
def test_a_database_name_that_carries_the_qualification_token_is_accepted(name):
    assert _problems(make_receipt(database_name=name)) == []


@pytest.mark.parametrize(
    "name", ["prequalification_prod", "tpchqualification_sf1_notuning_noconstraints", "_qualification", "tpch_sf1"]
)
def test_a_database_name_without_the_qualification_token_is_refused(name):
    assert any("database must be" in problem for problem in _problems(make_receipt(database_name=name)))


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda r: r.update(status="passed", statements=r["statements"][:-1]), "status does not follow"),
        (lambda r: r.update(status="failed"), "status does not follow"),
        (lambda r: r.update(database={"name": "tpch_sf1", "scale_factor": 1.0}), "database must be"),
        (lambda r: r.update(database={"name": "tpch_qualification", "scale_factor": 10.0}), "database must be"),
        (lambda r: r.update(started_at=r["ended_at"], ended_at="2025-01-01T00:00:00+00:00"), "ended before"),
        (lambda r: r.update(run={**r["run"], "id": "other"}), "not recorded by this run"),
        (lambda r: r.update(run={**r["run"], "timestamp": "2026-01-02T00:00:00"}), "not recorded by this run"),
        (lambda r: r.update(run={**r["run"], "lead_seconds": -1.0}), "not recorded by this run"),
        (lambda r: r.update(run={**r["run"], "lead_seconds": 99999.0}), "not recorded by this run"),
        (lambda r: r.update(run={**r["run"], "lead_seconds": 3.0}), "not recorded by this run"),
        (lambda r: r.update(run={**r["run"], "load_started_at": "2026-01-01T11:00:00+00:00"}), "not recorded"),
        (
            lambda r: r.update(run={**r["run"], "load_started_at": "2026-01-01T12:00:11+00:00", "lead_seconds": 11.0}),
            "not recorded by this run",
        ),
        (lambda r: r.update(ended_at="2026-01-01T10:00:00+00:00"), "not recorded by this run"),
        (lambda r: r["identity"].update(platform="Other"), "platform"),
        (lambda r: r.update(benchmark="tpcds"), "benchmark"),
        (lambda r: r.pop("run"), "must hold exactly"),
    ],
)
def test_a_receipt_that_does_not_belong_to_the_run_is_refused(mutate, fragment):
    receipt = make_receipt()
    mutate(receipt)
    assert any(fragment in problem for problem in _problems(receipt))


def test_a_receipt_copied_from_another_result_is_refused():
    copied = make_receipt(run_id="another-run")
    assert any("not recorded by this run" in problem for problem in _problems(copied))


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda r: r["statements"][0].update(verdict=None), id="null-verdict"),
        pytest.param(lambda r: r["statements"][0].update(verdict=["match"]), id="list-verdict"),
        pytest.param(lambda r: r.update(benchmark=["tpch"]), id="list-benchmark"),
        pytest.param(lambda r: r.update(expected_statements=[{}]), id="object-statement-name"),
        pytest.param(lambda r: r.update(statements={"1": "match"}), id="statements-not-a-list"),
    ],
)
def test_a_malformed_receipt_is_reported_instead_of_raising(mutate):
    receipt = make_receipt()
    mutate(receipt)
    assert any("must hold strings" in problem for problem in _problems(receipt))


def test_binding_measures_how_long_before_the_main_load_the_qualification_ended():
    assert make_receipt()["run"]["lead_seconds"] == 2.0
    assert make_receipt()["run"]["load_started_at"] == LOAD_STARTED_AT.isoformat()


def test_a_result_stamped_long_after_the_receipt_is_accepted_when_the_load_started_promptly():
    late = ENDED_AT + timedelta(seconds=3600 + 7200)
    receipt = make_receipt(run_timestamp=late)

    assert receipt["run"]["lead_seconds"] == 2.0
    assert _problems(receipt, run_timestamp=late.isoformat()) == []


def test_a_load_that_started_more_than_an_hour_after_the_receipt_is_refused():
    start = ENDED_AT + timedelta(seconds=3601)
    receipt = make_receipt(load_started_at=start, run_timestamp=start + timedelta(seconds=5))

    assert any("not recorded by this run" in problem for problem in _problems(receipt, run_timestamp=None))


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset to change the process time zone")
def test_a_zoneless_run_timestamp_is_read_in_the_zone_its_load_started_in(monkeypatch):
    producer = timezone(timedelta(hours=-8))
    stamped = RUN_TIMESTAMP.astimezone(producer).replace(tzinfo=None)
    receipt = make_receipt(load_started_at=LOAD_STARTED_AT.astimezone(producer), run_timestamp=stamped)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        assert _problems(receipt, run_timestamp=stamped.isoformat()) == []
    finally:
        monkeypatch.undo()
        time.tzset()


def test_submitted_hash_is_optional_and_does_not_replace_the_specification_hash():
    import jsonschema

    from benchbox.core.results.bundle_json_schema import _qualification_schema

    historical = make_receipt()
    assert all("submitted_sql_sha256" not in entry for entry in historical["statements"])
    recorded = {
        **historical,
        "statements": [{**entry, "submitted_sql_sha256": "1" * 64} for entry in historical["statements"]],
    }
    for receipt in (historical, recorded):
        assert _problems(receipt) == []
        jsonschema.validate(receipt, _qualification_schema())
        assert {entry["sql_sha256"] for entry in receipt["statements"]} == {"0" * 64}

    entry = StatementResult("1", "0" * 64, 1, 1, "match", 0.0, submitted_sql_sha256="1" * 64)
    payload = QualificationReceipt("tpch", {}, {}, {}, {}, {}, {}, ("1",), (entry,), "a", "b").to_dict()
    assert payload["statements"][0]["submitted_sql_sha256"] == "1" * 64
