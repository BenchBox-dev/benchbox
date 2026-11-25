import pytest

from benchbox.core.tpcds.qualification import library
from benchbox.core.tpcds.qualification.classification import gate, parity_verdict, printed_verdict

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcds]

ANSWER = {
    "file": "1.ans",
    "sha256": "x",
    "null_tokens": [],
    "columns": ("a",),
    "rows": (("1",),),
    "null_order": "unspecified",
}


def test_printed_answer_verdict_needs_no_dataframe_side():
    result = library.evaluate_statement("1", "select 1", [("a", "BIGINT")], [(1,)], [ANSWER])
    assert result["status"] == "match"
    assert result["parity"] is None
    assert result["classification"] == {"state": "strict"}
    assert printed_verdict("1", result["status"], result["classification"], result["nonempty"]) == []


def test_wrong_answer_is_unclassified_mismatch():
    result = library.evaluate_statement("1", "select 2", [("a", "BIGINT")], [(2,)], [ANSWER])
    assert result["status"] == "mismatch"
    assert printed_verdict("1", result["status"], result["classification"], result["nonempty"]) == [
        "unclassified_printed_mismatch"
    ]


def test_dataframe_side_adds_the_parity_comparison():
    result = library.evaluate_statement("1", "select 1", [("a", "BIGINT")], [(1,)], [ANSWER], [(2,)])
    assert result["parity"]["status"] == "mismatch"
    assert result["status"] == "mismatch"


def test_gate_is_the_union_of_both_verdicts():
    classification = {"state": "unclassified"}
    parity = {"status": "mismatch"}
    verdict = gate("1", "mismatch", parity, classification, True)
    assert verdict["failures"] == [*parity_verdict(parity), *printed_verdict("1", "mismatch", classification, True)]
    assert gate("1", "match", {"status": "match"}, {"state": "strict"}, True) == {"status": "pass", "failures": []}
