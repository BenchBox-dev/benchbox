import pytest

from benchbox.core.qualification.receipt import (
    ERROR,
    FAILED,
    PASSED,
    QualificationReceipt,
    StatementResult,
    statement_verdict,
)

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
