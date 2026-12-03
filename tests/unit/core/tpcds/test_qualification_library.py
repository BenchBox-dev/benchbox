import sys
from decimal import Decimal

import pytest

from benchbox.core.expected_results.loader import _find_tpcds_answers_dir, parse_tpcds_answer_values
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


def test_backtick_quoted_order_key_cannot_pass_with_reversed_rows():
    answer = {**ANSWER, "rows": (("1",), ("2",))}
    sql = "SELECT `a` FROM `t` ORDER BY `a`"
    columns = [("a", "INT")]
    assert library.evaluate_statement("1", sql, columns, [(1,), (2,)], [answer], dialect="mysql")["status"] == "match"
    assert (
        library.evaluate_statement("1", sql, columns, [(2,), (1,)], [answer], dialect="mysql")["status"] == "mismatch"
    )


@pytest.mark.parametrize("declared", ["NUMERIC(18,2)", "1700"])
def test_native_numeric_names_and_opaque_types_convert_exact_answers(declared):
    answer = {**ANSWER, "rows": (("12.34",),)}
    columns = [("a", declared)]
    sql = "SELECT a FROM t"
    match = library.evaluate_statement("1", sql, columns, [(Decimal("12.34"),)], [answer], dialect="postgres")
    wrong = library.evaluate_statement("1", sql, columns, [(Decimal("12.35"),)], [answer], dialect="postgres")
    assert match["status"] == "match"
    assert wrong["status"] == "mismatch"


def test_unordered_native_rows_do_not_need_duckdb(monkeypatch):
    monkeypatch.setitem(sys.modules, "duckdb", None)
    answer = {**ANSWER, "rows": (("left",), ("right",))}
    columns = [("a", "VARCHAR(30)")]
    rows = [("right",), ("left",)]
    sql = "SELECT a FROM t"
    assert library.evaluate_statement("1", sql, columns, rows, [answer], dialect="postgres")["status"] == "match"
    with pytest.raises(RuntimeError, match=r"benchbox\[duckdb\]"):
        library.evaluate_statement("1", f"{sql} ORDER BY lower(a)", columns, rows, [answer], dialect="postgres")


def test_q17_checks_every_value_in_the_wrapped_official_answer():
    source = _find_tpcds_answers_dir() / "17.ans"
    (block,) = parse_tpcds_answer_values(source)
    pinned = {
        **ANSWER,
        "file": source.name,
        "sha256": library.sha256(source),
        "columns": block.columns,
        "rows": block.rows,
    }
    answer = library._unwrap_q17_answer(pinned)
    expected = ("AAAAAAAAKPFEAAAA", "Recently right", "TN", 1, 99, None, None, 1, 66, None, None, 1, 32, None, None)
    types = ["VARCHAR"] * 3 + ["BIGINT", "DOUBLE", "DOUBLE", "DOUBLE"] * 3
    columns = list(zip(answer["columns"], types, strict=True))
    uncorrected = library.evaluate_statement("17", "SELECT 1", columns, [expected], [pinned])
    assert printed_verdict("17", uncorrected["status"], uncorrected["classification"], True) == [
        "unclassified_printed_error"
    ]
    matrix = library.evaluate_statement("17", "SELECT 1", columns, [expected], [pinned], [expected])
    assert gate("17", matrix["status"], matrix["parity"], matrix["classification"], True)["status"] == "pass"
    mismatch = library.evaluate_statement("17", "SELECT 1", columns, [expected], [pinned], [])
    assert gate("17", mismatch["status"], mismatch["parity"], mismatch["classification"], True)["status"] == "fail"
    for rows, verdict in [
        ([expected], "match"),
        ([], "mismatch"),
        ([(*expected[:12], 33, *expected[13:])], "mismatch"),
        ([(*expected[:9], 2.0, *expected[10:])], "mismatch"),
    ]:
        result = library.evaluate_statement("17", "SELECT 1", columns, rows, [answer])
        assert result["status"] == verdict


def test_gate_is_the_union_of_both_verdicts():
    classification = {"state": "unclassified"}
    parity = {"status": "mismatch"}
    verdict = gate("1", "mismatch", parity, classification, True)
    assert verdict["failures"] == [*parity_verdict(parity), *printed_verdict("1", "mismatch", classification, True)]
    assert gate("1", "match", {"status": "match"}, {"state": "strict"}, True) == {"status": "pass", "failures": []}


def test_receipt_generator_records_native_backend_and_version_without_c_hashes():
    identity = {
        "backend": "benchbox-datagen",
        "version": "1.2.3",
        "binaries": {"dsqgen": {"path": "/x/_native.so", "sha256": "ab"}},
    }
    assert library.receipt_generator(identity) == {"backend": "benchbox-datagen", "version": "1.2.3"}


def test_receipt_generator_records_legacy_c_binary_hashes():
    identity = {
        "backend": "legacy",
        "version": None,
        "binaries": {
            "dsqgen": {"path": "/x/dsqgen", "sha256": "aa"},
            "dsdgen": {"path": "/x/dsdgen", "sha256": "bb"},
        },
    }
    assert library.receipt_generator(identity) == {"backend": "legacy", "dsqgen": "aa", "dsdgen": "bb"}


def test_prepared_inputs_follow_the_resolved_default_backend():
    from benchbox.core.expected_results.loader import _find_tpcds_answers_dir
    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, resolve_effective_backend

    prepared = library.prepare_inputs(_find_tpcds_answers_dir(), "duckdb")
    expected = NATIVE_BACKEND_NAME if resolve_effective_backend(None, "tpcds") == "native" else "legacy"
    assert prepared["generator"]["backend"] == expected
    assert "binaries" not in prepared
    assert library.receipt_generator(prepared["generator"])["backend"] == expected


@pytest.mark.parametrize("backend", ["native", "legacy"])
def test_prepared_inputs_use_the_backend_of_the_qualified_run(backend):
    from benchbox.core.expected_results.loader import _find_tpcds_answers_dir

    prepared = library.prepare_inputs(_find_tpcds_answers_dir(), "duckdb", backend)
    expected = "benchbox-datagen" if backend == "native" else "legacy"
    assert prepared["generator"]["backend"] == expected
    assert ("dsdgen" in prepared["generator"]["binaries"]) == (backend == "legacy")
