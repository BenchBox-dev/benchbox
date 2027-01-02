from __future__ import annotations

import datetime
import json
import math
import types
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.sql_execution_gate import augmentation, gate
from scripts.sql_execution_gate.engines import DatafusionEngine, Dataset, DuckdbEngine, PostgresEngine, SqliteEngine
from scripts.sql_execution_gate.rows import first_difference, is_vacuous, vacuity_detail

pytestmark = [pytest.mark.unit, pytest.mark.medium]

DDL = "CREATE TABLE lineitem (l_orderkey INTEGER, l_shipdate DATE); CREATE TABLE inv (inv_before INTEGER, inv_after INTEGER);"

DUCKDB_DATE_WINDOW = (
    "SELECT l_orderkey FROM lineitem WHERE l_shipdate BETWEEN CAST('1998-09-11' AS DATE) - INTERVAL '30' DAY "
    "AND CAST('1998-09-11' AS DATE) + INTERVAL '30' DAY"
)
SQLITE_DATE_WINDOW_DATETIME = (
    "SELECT l_orderkey FROM lineitem WHERE l_shipdate BETWEEN DATETIME(DATE('1998-09-11'), '-30 DAY') "
    "AND DATETIME(DATE('1998-09-11'), '30 DAY')"
)
SQLITE_DATE_WINDOW_DATE = (
    "SELECT l_orderkey FROM lineitem WHERE l_shipdate BETWEEN DATE(DATE('1998-09-11'), '-30 DAY') "
    "AND DATE(DATE('1998-09-11'), '30 DAY')"
)
DUCKDB_RATIO = "SELECT inv_before FROM inv WHERE inv_after / inv_before > 1.2"
SQLITE_RATIO_TRUNCATING = "SELECT inv_before FROM inv WHERE inv_after / inv_before > 1.2"
SQLITE_RATIO_EXACT = "SELECT inv_before FROM inv WHERE CAST(inv_after AS REAL) / inv_before > 1.2"


@pytest.fixture
def tiny(tmp_path: Path) -> dict[str, Dataset]:
    (tmp_path / "lineitem.tbl").write_text("1|1998-08-12|\n2|1998-09-11|\n3|1998-10-11|\n4|1998-12-24|\n")
    (tmp_path / "inv.tbl").write_text("3|4|\n2|3|\n5|1|\n")
    return {
        "tiny": Dataset("tiny", DDL, {"lineitem": tmp_path / "lineitem.tbl", "inv": tmp_path / "inv.tbl"}),
    }


def _side(ref: str, queries: dict[str, tuple[str, str]]) -> dict:
    return {
        "ref": ref,
        "runtime_pin": {},
        "queries": {"tiny": {name: {"sqlite": sqlite, "duckdb": duck} for name, (sqlite, duck) in queries.items()}},
    }


def _evaluate(tiny, tmp_path: Path, candidate: dict, baseline: dict | None = None, expected=()) -> gate.Report:
    sides = {"candidate": candidate, **({"baseline": baseline} if baseline else {})}
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], tiny, sides, 30.0, tmp_path)
    return gate.evaluate(results, sides, {}, list(expected), ["duckdb", "sqlite"])


OLD_AND_FIXED = {
    "date_window": (SQLITE_DATE_WINDOW_DATETIME, DUCKDB_DATE_WINDOW),
    "ratio": (SQLITE_RATIO_TRUNCATING, DUCKDB_RATIO),
}
FIXED = {
    "date_window": (SQLITE_DATE_WINDOW_DATE, DUCKDB_DATE_WINDOW),
    "ratio": (SQLITE_RATIO_EXACT, DUCKDB_RATIO),
}


def test_gate_catches_the_datetime_day_offset_regression(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("30.24.0.1", {"date_window": OLD_AND_FIXED["date_window"]}))
    assert not report.passed
    [finding] = report.unexplained
    assert (finding.engine, finding.query, finding.check) == ("sqlite", "date_window", "reference")
    assert "row count 2 != 3" in finding.detail


def test_gate_catches_the_integer_division_truncation(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("30.24.0.3", {"ratio": OLD_AND_FIXED["ratio"]}))
    assert not report.passed
    [finding] = report.unexplained
    assert (finding.engine, finding.query, finding.check) == ("sqlite", "ratio", "reference")
    assert "row count 0 != 2" in finding.detail


def test_fixed_translations_pass(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("fixed", FIXED))
    assert report.passed
    assert not report.findings


def test_regression_against_a_fixed_baseline_is_unexplained(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("regressed", OLD_AND_FIXED), _side("fixed", FIXED))
    assert not report.passed
    assert {(f.query, f.check) for f in report.unexplained} >= {("date_window", "reference"), ("ratio", "reference")}


def test_verified_improvement_over_an_old_baseline_is_reported_not_failed(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("fixed", FIXED), _side("old", OLD_AND_FIXED))
    assert report.passed
    assert {f.query for f in report.improvements} == {"date_window", "ratio"}


def test_duckdb_change_against_baseline_needs_an_entry(tiny, tmp_path):
    changed = {"date_window": (SQLITE_DATE_WINDOW_DATE, "SELECT l_orderkey FROM lineitem WHERE l_orderkey < 3")}
    report = _evaluate(
        tiny, tmp_path, _side("candidate", changed), _side("baseline", {"date_window": FIXED["date_window"]})
    )
    assert ("duckdb", "date_window", "baseline") in {(f.engine, f.query, f.check) for f in report.unexplained}


def test_expected_entry_explains_a_finding_and_a_vanished_entry_is_stale(tiny, tmp_path):
    entry = {
        "benchmark": "tiny",
        "query": "date_window",
        "engine": "sqlite",
        "check": "reference",
        "match": "row count 2 != 3",
        "justification": "documented",
    }
    old = _side("30.24.0.1", {"date_window": OLD_AND_FIXED["date_window"]})
    assert _evaluate(tiny, tmp_path, old, expected=[entry]).passed
    stale = _evaluate(tiny, tmp_path, _side("fixed", {"date_window": FIXED["date_window"]}), expected=[entry])
    assert not stale.passed
    assert stale.stale == [entry]
    assert not _evaluate(tiny, tmp_path, old, expected=[{**entry, "match": "something else"}]).passed


def test_optional_entry_is_never_stale(tiny, tmp_path):
    entry = {
        "benchmark": "tiny",
        "query": "ratio",
        "engine": "sqlite",
        "check": "error",
        "match": "timeout",
        "justification": "wall clock",
        "optional": True,
    }
    assert _evaluate(tiny, tmp_path, _side("fixed", {"ratio": FIXED["ratio"]}), expected=[entry]).passed


def test_row_comparison_semantics():
    assert first_difference([(Decimal("1.50"), datetime.date(2000, 1, 1))], [(1.5, "2000-01-01")], untyped=True) is None
    assert first_difference([("2000-01-01 00:00:00",)], [("2000-01-01",)], untyped=True) is None
    assert first_difference([(datetime.datetime(2000, 1, 1),)], [(datetime.date(2000, 1, 1),)]) is None
    assert first_difference([("2000-01-01 00:00:00",)], [("2000-01-01",)], strict=True)
    assert first_difference([(1,), (2,)], [(2,), (1,)]) is None
    assert first_difference([(1,)], [(1,), (1,)])
    assert first_difference([(2.0,)], [(2.32,)])


def test_a_boolean_is_not_a_number():
    for number in (1, 1.0, Decimal(1)):
        assert first_difference([(True,)], [(number,)])
    assert first_difference([(True,), (False,)], [(False,), (True,)]) is None
    assert first_difference([(True,)], [(1,)], untyped=True) is None
    assert first_difference([(True,)], [(0,)], untyped=True)


@pytest.mark.parametrize("strict", [False, True])
def test_integers_above_two_to_the_53_compare_exactly(strict):
    assert first_difference([(2**53,)], [(2**53 + 1,)], strict=strict)
    assert first_difference([(2**53,)], [(Decimal(2**53 + 1),)], strict=strict)
    assert first_difference([(2**53 + 1,)], [(Decimal(2**53 + 1),)], strict=strict) is None
    assert first_difference([(10_000_000,)], [(10_000_001,)], strict=strict)
    assert first_difference([(2**53,), (2**53 + 1,)], [(2**53 + 1,), (2**53,)], strict=strict) is None
    assert first_difference([(10**16 + 5000,)], [(1e16,)], strict=strict)
    assert first_difference([(1e16,)], [(10**16,)], strict=strict) is None


@pytest.mark.parametrize("text", ["1995-01-01T03:04:05.1", "1995-01-01 03:04:05.100000"])
def test_timestamp_text_compares_by_value_for_an_engine_without_a_timestamp_type(text):
    moment = datetime.datetime(1995, 1, 1, 3, 4, 5, 100_000)
    assert first_difference([(moment,)], [(text,)], untyped=True) is None
    assert first_difference([(moment.replace(second=6),)], [(text,)], untyped=True)
    assert first_difference([("1995-13-01",)], [("1995-13-02",)], untyped=True)


@pytest.mark.parametrize("strict", [False, True])
def test_a_date_is_not_its_text(strict):
    assert first_difference([(datetime.date(2000, 1, 1),)], [("2000-01-01",)], strict=strict)
    assert first_difference([(datetime.datetime(2000, 1, 1, 5),)], [("2000-01-01 05:00:00",)], strict=strict)
    assert first_difference([("2000-01-01 00:00:00",)], [("2000-01-01",)], strict=strict)


def test_rows_whose_sort_keys_round_apart_are_the_same_multiset():
    left = [(0.125 - 1e-9, "b"), (0.125 + 1e-9, "a")]
    right = [(0.125 + 1e-9, "b"), (0.125 - 1e-9, "a")]
    assert first_difference(left, right) is None
    assert first_difference(left, [(0.125, "b"), (0.125, "b")])


def test_pairing_reassigns_a_row_that_another_row_needs():
    step = 0.9e-6
    assert first_difference([(0.0,), (step,)], [(step,), (2 * step,)]) is None
    assert first_difference([(0.0,), (step,)], [(2 * step,), (3 * step,)])


@pytest.mark.parametrize("amount", [Decimal("2.00"), Decimal("48123.45"), Decimal("532348211.65")])
@pytest.mark.parametrize("number", [float, Decimal])
def test_a_one_cent_difference_is_reported(amount, number):
    assert first_difference([(amount,)], [(number(amount + Decimal("0.01")),)])
    assert first_difference([(float(amount),)], [(number(amount + Decimal("0.01")),)], strict=True)
    assert first_difference([(amount,)], [(number(amount),)]) is None


def test_decimals_differ_only_beyond_the_absolute_tolerance():
    noisy = Decimal("114355.800199999995904")
    assert first_difference([(noisy,)], [(Decimal("114355.80020"),)]) is None
    assert first_difference([(noisy,)], [(Decimal("114355.80021"),)])


def test_ordered_rows_must_arrive_in_key_order():
    left = [(3, "x"), (2, "b"), (2, "a")]
    assert first_difference(left, [(3, "x"), (2, "a"), (2, "b")], order_by=(0,)) is None
    detail = first_difference(left, [(2, "a"), (3, "x"), (2, "b")], order_by=(0,))
    assert detail == "ordered row 0: ORDER BY key (3,) != (2,)"


def test_mixed_infinite_nan_and_finite_values_compare():
    values = [math.inf, 1.0, math.nan, -math.inf, None]
    rows = [(value,) for value in values]
    assert first_difference(rows, rows[::-1]) is None
    assert first_difference([(Decimal("NaN"),), (Decimal("Infinity"),)], [(math.inf,), (math.nan,)]) is None
    for wrong in (1.0, math.nan, -math.inf):
        assert first_difference([(math.inf,), (2.0,)], [(wrong,), (2.0,)])


UNSORTED = "SELECT l_orderkey, l_shipdate FROM lineitem WHERE l_orderkey < 4"


def test_gate_catches_a_translation_that_drops_the_order(tiny, tmp_path):
    queries = {"sorted": (UNSORTED, f"{UNSORTED} ORDER BY l_shipdate DESC")}
    [finding] = _evaluate(tiny, tmp_path, _side("dropped", queries)).unexplained
    assert (finding.engine, finding.check) == ("sqlite", "reference")
    assert (
        "ordered row 0: ORDER BY key (datetime.date(1998, 8, 12),) != (datetime.date(1998, 10, 11),)" in finding.detail
    )
    kept = {"sorted": (f"{UNSORTED} ORDER BY l_shipdate DESC", queries["sorted"][1])}
    assert _evaluate(tiny, tmp_path, _side("kept", kept)).passed


def test_gate_catches_an_order_dropped_on_every_engine(tiny, tmp_path):
    ordered = f"{UNSORTED} ORDER BY l_shipdate DESC"
    candidate = _side("dropped", {"sorted": (UNSORTED, UNSORTED)})
    baseline = _side("kept", {"sorted": (ordered, ordered)})
    report = _evaluate(tiny, tmp_path, candidate, baseline)
    assert {(finding.engine, finding.check) for finding in report.unexplained} == {
        ("duckdb", "baseline"),
        ("sqlite", "baseline"),
    }
    assert _evaluate(tiny, tmp_path, baseline, baseline).passed


def test_gate_checks_the_order_of_a_star_projection(tiny, tmp_path):
    star = "SELECT * FROM lineitem WHERE l_orderkey < 4"
    report = _evaluate(tiny, tmp_path, _side("star", {"sorted": (star, f"{star} ORDER BY l_shipdate DESC")}))
    [finding] = report.unexplained
    assert "ORDER BY key" in finding.detail
    assert report.unchecked_order == []


@pytest.mark.parametrize(
    ("sql", "columns", "key"),
    [
        ("SELECT a FROM t", (), []),
        ("SELECT a, b FROM t ORDER BY b, a", (), [1, 0]),
        ("SELECT * FROM t ORDER BY b, a", ("a", "b"), [1, 0]),
        ("SELECT * FROM t ORDER BY b, a", (), None),
        ("SELECT a, b FROM t ORDER BY a, CASE WHEN a = 0 THEN b END, b", (), [0]),
        ("SELECT a, b FROM t ORDER BY a - b, a", (), None),
        ("SELECT a, b FROM t ORDER BY a, +b", (), None),
        ("SELECT a FROM FROM t ORDER BY (((", (), None),
    ],
)
def test_the_order_key_is_the_leading_terms_that_are_output_columns(sql, columns, key):
    assert gate.order_key(sql, columns) == key


def test_gate_reports_a_query_whose_order_it_cannot_check(tiny, tmp_path):
    sql = f"{UNSORTED} ORDER BY l_orderkey + 1"
    report = _evaluate(tiny, tmp_path, _side("hidden", {"hidden": (sql, sql)}))
    assert report.passed
    assert report.unchecked_order == ["tiny qhidden"]


@pytest.mark.parametrize(("engine", "reported"), [("sqlite", False), ("datafusion", True)])
def test_gate_accepts_text_dates_only_from_an_engine_without_a_date_type(engine, reported):
    sides = {"candidate": {"queries": {"tiny": {"dates": {"duckdb": "SELECT l_shipdate FROM lineitem"}}}}}
    results = {
        ("duckdb", "tiny", "dates", "candidate"): gate.Outcome(rows=[(datetime.date(1998, 9, 11),)]),
        (engine, "tiny", "dates", "candidate"): gate.Outcome(rows=[("1998-09-11",)]),
    }
    report = gate.evaluate(results, sides, {}, [], [engine])
    assert [finding.check for finding in report.unexplained] == (["reference"] if reported else [])


def _write(path: Path, differences: list[dict]) -> Path:
    path.write_text(json.dumps({"schema": 1, "differences": differences}), encoding="utf-8")
    return path


def test_expected_differences_require_justification_and_match(tmp_path):
    entry = {
        "benchmark": "tpcds",
        "queries": [1],
        "engine": "sqlite",
        "check": "error",
        "match": "timeout",
        "justification": "why",
    }
    assert gate.load_expected(_write(tmp_path / "ok.json", [entry]))[0]["query"] == "1"
    for broken in ({"justification": " "}, {"match": ""}, {"check": "nope"}, {"queries": []}):
        with pytest.raises(ValueError):
            gate.load_expected(_write(tmp_path / "bad.json", [{**entry, **broken}]))
    with pytest.raises(ValueError, match="duplicate"):
        gate.load_expected(_write(tmp_path / "dup.json", [entry, entry]))


def test_committed_expected_differences_are_valid_and_name_trackers_for_defects():
    entries = gate.load_expected()
    assert entries
    for entry in entries:
        assert entry["justification"].strip()
        if "defect" in entry["justification"]:
            assert entry.get("tracker")


@pytest.mark.parametrize(
    ("rows", "vacuous"),
    [
        ([], True),
        ([(0, None, None)], True),
        ([(0,)], True),
        ([(None,), (Decimal("0.00"),), (0.0,)], True),
        ([(0, None, Decimal("0.01"))], False),
        ([(0, "x")], False),
        ([(2, Decimal("6022.84"), Decimal("-3046.96"))], False),
        ([(0, None, None), (1, None, None)], False),
    ],
)
def test_vacuous_classifier(rows, vacuous):
    assert is_vacuous(rows) is vacuous


def test_vacuity_detail_names_the_shape():
    assert vacuity_detail([]) == "no rows"
    assert vacuity_detail([(0, None)]) == "1 rows, every cell NULL or 0"


VACUOUS_BOTH = {
    "empty": (
        "SELECT l_orderkey FROM lineitem WHERE l_orderkey > 99",
        "SELECT l_orderkey FROM lineitem WHERE l_orderkey > 99",
    )
}
ZERO_AGGREGATE = {
    "zero_sum": (
        "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 99",
        "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 99",
    )
}


def test_matching_vacuous_results_fail_closed(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("candidate", {**VACUOUS_BOTH, **ZERO_AGGREGATE}))
    assert not report.passed
    assert {(f.engine, f.query, f.check) for f in report.unexplained} == {
        (engine, query, "vacuous") for engine in ("duckdb", "sqlite") for query in ("empty", "zero_sum")
    }
    assert "no rows" in next(f.detail for f in report.unexplained if f.query == "empty")
    assert "every cell NULL or 0" in next(f.detail for f in report.unexplained if f.query == "zero_sum")


def test_vacuous_comparison_passes_only_with_a_reasoned_entry_that_goes_stale(tiny, tmp_path):
    entries = [
        {
            "benchmark": "tiny",
            "query": "empty",
            "engine": engine,
            "check": "vacuous",
            "match": "no rows",
            "justification": "no data at this scale can satisfy the predicate",
        }
        for engine in ("duckdb", "sqlite")
    ]
    report = _evaluate(tiny, tmp_path, _side("candidate", VACUOUS_BOTH), expected=entries)
    assert report.passed
    assert {f.engine for f in report.explained} == {"duckdb", "sqlite"}
    assert set(report.reasons.values()) == {"no data at this scale can satisfy the predicate"}
    informative = {"empty": ("SELECT l_orderkey FROM lineitem", "SELECT l_orderkey FROM lineitem")}
    stale = _evaluate(tiny, tmp_path, _side("candidate", informative), expected=entries)
    assert not stale.passed
    assert len(stale.stale) == 2


def test_informative_results_are_not_vacuous(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("fixed", FIXED))
    assert report.passed
    assert not report.proven


def test_vacuous_reference_difference_is_a_reference_finding_not_a_vacuous_one(tiny, tmp_path):
    mixed = {"mixed": ("SELECT l_orderkey FROM lineitem WHERE l_orderkey > 99", "SELECT l_orderkey FROM lineitem")}
    report = _evaluate(tiny, tmp_path, _side("candidate", mixed))
    assert {(f.engine, f.check) for f in report.unexplained if f.query == "mixed"} == {("sqlite", "reference")}


def test_expected_difference_entries_can_name_several_engines(tmp_path):
    entry = {
        "benchmark": "tpcds",
        "queries": [1, 2],
        "engine": ["sqlite", "duckdb"],
        "check": "vacuous",
        "match": "no rows",
        "justification": "why",
    }
    expanded = gate.load_expected(_write(tmp_path / "multi.json", [entry]))
    assert {(e["engine"], e["query"]) for e in expanded} == {
        ("sqlite", "1"),
        ("duckdb", "1"),
        ("sqlite", "2"),
        ("duckdb", "2"),
    }


def _augmented_side(per_query: dict[str, tuple[str, str]], base: dict[str, tuple[str, str]]) -> dict:
    return {
        "ref": "candidate",
        "runtime_pin": {},
        "queries": {
            "tiny": {n: {"sqlite": s, "duckdb": d} for n, (s, d) in base.items()},
            augmentation.AUGMENTED: {n: {"sqlite": s, "duckdb": d} for n, (s, d) in per_query.items()},
        },
    }


@pytest.fixture
def tiny_with_augmented(tiny, tmp_path, monkeypatch):
    monkeypatch.setattr(augmentation, "BASE", "tiny")
    directory = tmp_path / "augmented"
    directory.mkdir()
    (directory / "lineitem.tbl").write_text("1|1998-08-12|\n2|1998-09-11|\n99|1998-10-11|\n")
    (directory / "inv.tbl").write_text("3|4|\n")
    return {
        **tiny,
        augmentation.AUGMENTED: Dataset(
            augmentation.AUGMENTED,
            DDL,
            {"lineitem": directory / "lineitem.tbl", "inv": directory / "inv.tbl"},
        ),
    }


def _evaluate_augmented(datasets, tmp_path, side) -> gate.Report:
    sides = {"candidate": side}
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], datasets, sides, 30.0, tmp_path)
    return gate.evaluate(results, sides, {}, [], ["duckdb", "sqlite"])


def test_non_vacuous_augmented_data_proves_a_vacuous_base_query(tiny_with_augmented, tmp_path):
    probe = "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 98"
    report = _evaluate_augmented(
        tiny_with_augmented,
        tmp_path,
        _augmented_side({"zero.default": (probe, probe), "zero.1001": (probe, probe)}, {"zero": (probe, probe)}),
    )
    assert report.passed
    assert {(f.engine, f.query) for f in report.proven} == {("duckdb", "zero"), ("sqlite", "zero")}


def test_vacuous_augmented_data_does_not_prove_anything(tiny_with_augmented, tmp_path):
    probe = "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 99"
    report = _evaluate_augmented(
        tiny_with_augmented,
        tmp_path,
        _augmented_side({"zero.default": (probe, probe)}, {"zero": (probe, probe)}),
    )
    assert not report.passed
    assert not report.proven
    assert {f.benchmark for f in report.unexplained} == {"tiny", augmentation.AUGMENTED}


def test_augmented_translation_defect_leaves_the_base_query_unproven(tiny_with_augmented, tmp_path):
    base = "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 99"
    sqlite_wrong = "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 98 AND l_orderkey < 2"
    duck_right = "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 98"
    report = _evaluate_augmented(
        tiny_with_augmented,
        tmp_path,
        _augmented_side({"zero.default": (sqlite_wrong, duck_right)}, {"zero": (base, base)}),
    )
    assert not report.passed
    assert ("sqlite", "zero.default", "reference") in {(f.engine, f.query, f.check) for f in report.unexplained}
    assert {f.engine for f in report.proven} == {"duckdb"}


def test_emitted_query_without_a_result_is_a_blocking_finding(tiny, tmp_path):
    sides = {"candidate": _side("candidate", FIXED)}
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], tiny, sides, 30.0, tmp_path)
    del results[("sqlite", "tiny", "ratio", "candidate")]
    report = gate.evaluate(results, sides, {}, [], ["duckdb", "sqlite"])
    assert not report.passed
    assert [(f.engine, f.query, f.check) for f in report.unexplained] == [("sqlite", "ratio", "missing")]


def test_augmented_query_without_a_result_proves_nothing(tiny_with_augmented, tmp_path):
    probe = "SELECT COUNT(*), SUM(l_orderkey) FROM lineitem WHERE l_orderkey > 98"
    sides = {"candidate": _augmented_side({"zero.default": (probe, probe)}, {"zero": (probe, probe)})}
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], tiny_with_augmented, sides, 30.0, tmp_path)
    del results[("sqlite", augmentation.AUGMENTED, "zero.default", "candidate")]
    report = gate.evaluate(results, sides, {}, [], ["duckdb", "sqlite"])
    assert not report.passed
    assert {f.engine for f in report.proven} == {"duckdb"}
    assert ("sqlite", augmentation.AUGMENTED, "missing") in {
        (f.engine, f.benchmark, f.check) for f in report.unexplained
    }
    assert ("sqlite", "tiny", "vacuous") in {(f.engine, f.benchmark, f.check) for f in report.unexplained}


def test_render_lists_proven_and_not_proven_sections(tiny, tmp_path):
    report = _evaluate(tiny, tmp_path, _side("candidate", VACUOUS_BOTH))
    text = gate.render(
        report, {"duckdb": "1", "sqlite": "3"}, {}, {"candidate": _side("candidate", VACUOUS_BOTH)}, {}, 15.0
    )
    assert "NOT PROVEN, vacuous comparisons: 2" in text
    assert "tiny sqlite: 1 not proven" in text
    assert "NO ALLOWLIST ENTRY" in text
    assert "UNEXPLAINED VACUOUS COMPARISONS (fail closed): 2" in text
    assert text.endswith("RESULT: FAIL")


def test_augmentation_gives_a_second_warehouse_and_the_query_parameters(tmp_path):
    from benchbox.core.tpcds.schema import TABLES

    def row(table: str, **values: str) -> str:
        names = [c.name for c in next(t for t in TABLES if t.name == table).columns]
        return "|".join(values.get(name, "") for name in names) + "|"

    source = tmp_path / "source"
    source.mkdir()
    files = {
        "catalog_sales": [row("catalog_sales", cs_item_sk=str(i), cs_warehouse_sk="1") for i in (1, 2, 3, 4)],
        "web_sales": [row("web_sales", ws_item_sk=str(i), ws_warehouse_sk="1") for i in (1, 2, 3, 4)],
        "customer_address": [row("customer_address", ca_address_sk=str(i), ca_state="AZ") for i in (1, 2, 3, 4)],
        "web_site": [row("web_site", web_site_sk=str(i), web_company_name="cally") for i in (1, 2)],
        "warehouse": [row("warehouse", w_warehouse_sk="1", w_warehouse_id="AAAAAAAABAAAAAAA", w_state="TN")],
    }
    tables = {}
    for table, lines in files.items():
        tables[table] = source / f"{table}.dat"
        tables[table].write_text("\n".join(lines) + "\n", encoding="utf-8")
    queries = {
        "16.default": {"duckdb": "WHERE \"ca_state\" = 'IL' AND \"web_company_name\" = 'pri'"},
        "16.1001": {"duckdb": "WHERE \"ca_state\" = 'IA'"},
    }
    augmented = augmentation.augment(Dataset("tpcds", "", tables), queries, tmp_path)

    def column(table: str, name: str) -> list[str]:
        names = [c.name for c in next(t for t in TABLES if t.name == table).columns]
        index = names.index(name)
        return [line.split("|")[index] for line in augmented.tables[table].read_text(encoding="utf-8").splitlines()]

    assert augmented.benchmark == augmentation.AUGMENTED
    assert column("catalog_sales", "cs_warehouse_sk") == ["2", "1", "2", "1"]
    assert column("web_sales", "ws_warehouse_sk") == ["2", "1", "2", "1"]
    assert set(column("customer_address", "ca_state")) == {"IA", "IL"}
    assert column("web_site", "web_company_name") == ["pri", "pri"]
    assert column("warehouse", "w_warehouse_sk") == ["1", "2"]


def test_augmentation_refuses_queries_that_name_no_parameters(tmp_path):
    with pytest.raises(ValueError, match="state or web_site company"):
        augmentation.augment(Dataset("tpcds", "", {}), {"16.default": {"duckdb": "SELECT 1"}}, tmp_path)


def test_a_no_rows_entry_does_not_explain_rows_of_zeros(tiny, tmp_path):
    entry = {
        "benchmark": "tiny",
        "query": "zero_sum",
        "engine": "duckdb",
        "check": "vacuous",
        "match": "no rows",
        "justification": "empty at this scale",
    }
    report = _evaluate(tiny, tmp_path, _side("candidate", ZERO_AGGREGATE), expected=[entry])
    assert not report.passed
    assert {(f.engine, f.query) for f in report.unexplained if f.check == "vacuous"} >= {("duckdb", "zero_sum")}
    assert report.stale == [entry]
    ten_rows = {"ten": ("SELECT 0 FROM lineitem, lineitem AS b", "SELECT 0 FROM lineitem, lineitem AS b")}
    wide = _evaluate(tiny, tmp_path, _side("candidate", ten_rows), expected=[{**entry, "query": "ten"}])
    assert "16 rows, every cell NULL or 0" in {f.detail for f in wide.unexplained}
    assert not wide.passed


@pytest.fixture
def empty_tpch(tmp_path: Path) -> dict[str, Dataset]:
    from benchbox.core.tpch.schema import TABLES, get_create_all_tables_sql

    directory = tmp_path / "tpch-empty"
    directory.mkdir()
    for table in TABLES:
        (directory / f"{table.name}.tbl").write_text("|" * len(table.columns) + "\n")
    return {
        "tpch": Dataset(
            "tpch",
            get_create_all_tables_sql(enable_primary_keys=False, enable_foreign_keys=False).replace(" NOT NULL", ""),
            {table.name: directory / f"{table.name}.tbl" for table in TABLES},
        )
    }


def _havoc_1_v7_findings(empty_tpch, tmp_path: Path) -> set[tuple[str, str, str, str]]:
    from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark
    from scripts.sql_execution_gate import emit

    benchmark = TPCHavocBenchmark(scale_factor=0.01, output_dir=tmp_path / "havoc")
    emitted = emit._emit("tpchavoc", benchmark, ["1_v7"], None, ("sqlite", "duckdb"))
    side = {"ref": "candidate", "runtime_pin": {}, "queries": {"tpchavoc": emitted}}
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], empty_tpch, {"candidate": side}, 30.0, tmp_path)
    report = gate.evaluate(results, {"candidate": side}, {}, [], ["duckdb", "sqlite"])
    return {f.key for f in report.unexplained if f.check == "error"}


def test_untranslated_sqlite_sql_fails_the_gate(empty_tpch, tmp_path, monkeypatch):
    from benchbox.core.tpchavoc import benchmark

    assert _havoc_1_v7_findings(empty_tpch, tmp_path) == set()
    rewrite = benchmark.rewrite_dialect_variant
    monkeypatch.setattr(
        benchmark,
        "rewrite_dialect_variant",
        lambda query_id, query, target: (
            "SELECT LIST_SUM(LIST(l_tax)) FROM lineitem" if target == "sqlite" else rewrite(query_id, query, target)
        ),
    )
    assert _havoc_1_v7_findings(empty_tpch, tmp_path) == {("tpchavoc", "1_v7", "sqlite", "error")}


def test_havoc_variants_run_on_the_tpch_dataset():
    assert gate.DATASET_OF["tpchavoc"] == "tpch"


OBT_DDL = "CREATE TABLE obt (k INTEGER, v INTEGER)"


def _obt_datasets(tmp_path: Path) -> dict[str, Dataset]:
    (tmp_path / "base.tbl").write_text("1|10|\n2|20|\n")
    (tmp_path / "obt.tbl").write_text("1|10|\n2|21|\n")
    return {
        "tpcds": Dataset("tpcds", "CREATE TABLE base (k INTEGER, v INTEGER)", {"base": tmp_path / "base.tbl"}),
        "tpcds_obt": Dataset("tpcds_obt", OBT_DDL, {"obt": tmp_path / "obt.tbl"}),
    }


def _obt_side(base_sql: str, obt_sql: str, part: bool = False) -> dict:
    def cell(sql: str) -> dict[str, str]:
        return {"sqlite": sql, "duckdb": sql}

    return {
        "ref": "candidate",
        "runtime_pin": {},
        "queries": {
            gate.PARTS if part else "tpcds": {"14a" if part else "1": cell(base_sql)},
            "tpcds_obt": {"14a" if part else "1": cell(obt_sql)},
        },
    }


@pytest.mark.parametrize("part", [False, True])
def test_obt_result_is_compared_with_the_tpcds_result_on_every_engine(tmp_path, part):
    side = _obt_side("SELECT k, v FROM base", "SELECT k, v FROM obt", part)
    results, _, _ = gate.run_engines(
        [DuckdbEngine, SqliteEngine], _obt_datasets(tmp_path), {"candidate": side}, 30.0, tmp_path
    )
    report = gate.evaluate(results, {"candidate": side}, {}, [], ["duckdb", "sqlite"])
    assert {(f.engine, f.check) for f in report.unexplained if f.benchmark == "tpcds_obt"} == {
        ("duckdb", "base-equivalence"),
        ("sqlite", "base-equivalence"),
    }
    assert all(
        "differs from the TPC-DS result" in f.detail for f in report.unexplained if f.check == "base-equivalence"
    )


def test_obt_matching_the_tpcds_result_is_clean(tmp_path):
    side = _obt_side("SELECT k, v FROM base WHERE k = 1", "SELECT k, v FROM obt WHERE k = 1")
    results, _, _ = gate.run_engines(
        [DuckdbEngine, SqliteEngine], _obt_datasets(tmp_path), {"candidate": side}, 30.0, tmp_path
    )
    assert gate.evaluate(results, {"candidate": side}, {}, [], ["duckdb", "sqlite"]).passed


def test_obt_augmented_data_proves_a_vacuous_obt_query(tmp_path):
    directory = tmp_path / "aug"
    directory.mkdir()
    (directory / "base.tbl").write_text("99|1|\n")
    (directory / "obt.tbl").write_text("99|1|\n")
    datasets = {
        **_obt_datasets(tmp_path),
        "tpcds-augmented": Dataset(
            "tpcds-augmented", "CREATE TABLE base (k INTEGER, v INTEGER)", {"base": directory / "base.tbl"}
        ),
        "tpcds_obt-augmented": Dataset("tpcds_obt-augmented", OBT_DDL, {"obt": directory / "obt.tbl"}),
    }

    def cell(sql: str) -> dict[str, str]:
        return {"sqlite": sql, "duckdb": sql}

    vacuous = "SELECT COUNT(*), SUM(k) FROM {} WHERE k > 98"
    probe = vacuous.replace("> 98", "> 50")
    side = {
        "ref": "candidate",
        "runtime_pin": {},
        "queries": {
            "tpcds": {"16": cell(vacuous.format("base").replace("> 98", "> 500"))},
            "tpcds_obt": {"16": cell(vacuous.format("obt").replace("> 98", "> 500"))},
            "tpcds-augmented": {"16.default": cell(probe.format("base"))},
            "tpcds_obt-augmented": {"16.default": cell(probe.format("obt"))},
        },
    }
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], datasets, {"candidate": side}, 30.0, tmp_path)
    report = gate.evaluate(results, {"candidate": side}, {}, [], ["duckdb", "sqlite"])
    assert report.passed
    assert {(f.benchmark, f.engine, f.query) for f in report.proven} == {
        (benchmark, engine, "16") for benchmark in ("tpcds", "tpcds_obt") for engine in ("duckdb", "sqlite")
    }


def test_sqlite_engine_interrupts_a_runaway_query_at_the_budget(tmp_path):
    from scripts.sql_execution_gate.engines import QueryTimeout

    engine = SqliteEngine(0.5)
    engine.open(Dataset("t", "CREATE TABLE a (x INTEGER)", {}), tmp_path)
    with pytest.raises(QueryTimeout):
        engine.execute("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c")
    assert engine.execute("SELECT 1") == [(1,)]
    engine.close()


def test_sqlite_engine_indexes_the_leading_key_so_an_or_join_stays_cheap(tmp_path):
    parts, lines = 200, 2000
    (tmp_path / "part.tbl").write_text("".join(f"{k}|{'A' if k % 2 else 'B'}|\n" for k in range(1, parts + 1)))
    (tmp_path / "item.tbl").write_text("".join(f"{i}|{i % parts + 1}|{i % 7}|\n" for i in range(lines)))
    ddl = "CREATE TABLE part (p_key INTEGER, p_brand TEXT); CREATE TABLE item (i_id INTEGER, i_part INTEGER, i_qty INTEGER)"
    sql = (
        "SELECT SUM(i_qty) FROM item, part WHERE (p_key = i_part AND p_brand = 'A' AND i_qty < 3) "
        "OR (p_key = i_part AND p_brand = 'B' AND i_qty > 5)"
    )
    expected = sum(
        i % 7 for i in range(lines) if ((i % parts + 1) % 2 and i % 7 < 3) or (not (i % parts + 1) % 2 and i % 7 > 5)
    )
    engine = SqliteEngine(30.0)
    engine.open(Dataset("t", ddl, {"part": tmp_path / "part.tbl", "item": tmp_path / "item.tbl"}), tmp_path)
    ticks = [0]

    def tick() -> int:
        ticks[0] += 1
        return 0

    engine.connection.set_progress_handler(tick, 1000)
    assert engine.execute(sql) == [(expected,)]
    engine.close()
    assert ticks[0] < 1000


def test_index_columns_picks_the_leading_column_and_the_join_keys():
    from scripts.sql_execution_gate.engines import index_columns

    assert index_columns(["cs_sold_date_sk", "cs_order_number", "cs_warehouse_sk", "cs_quantity"]) == [
        "cs_sold_date_sk",
        "cs_order_number",
        "cs_warehouse_sk",
    ]
    assert index_columns(["ss_sold_date_sk", "ss_ticket_number", "ca_street_number"]) == [
        "ss_sold_date_sk",
        "ss_ticket_number",
    ]
    assert index_columns(["l_orderkey", "l_partkey", "l_quantity", "l_returnflag"]) == ["l_orderkey", "l_partkey"]
    assert index_columns(["ss_sold_date_sk", "ss_ticket_number"], index_keys=False) == ["ss_sold_date_sk"]


class _RecordingPostgres:
    def __init__(self, columns: list[str]) -> None:
        self.columns = columns
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        rows = [(name,) for name in self.columns] if "information_schema.columns" in sql else []
        return types.SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None)

    def cursor(self):
        return self

    @contextmanager
    def copy(self, statement):
        yield types.SimpleNamespace(write=lambda text: None)


def _open_postgres(monkeypatch, tmp_path, columns, index_keys):
    recorder = _RecordingPostgres(columns)
    monkeypatch.setattr(PostgresEngine, "_connect", staticmethod(lambda: recorder))
    data = tmp_path / "cs.tbl"
    data.write_text("1|2|3|\n")
    engine = PostgresEngine(15.0)
    engine.open(Dataset("t", "CREATE TABLE cs (x INT)", {"cs": data}, index_keys=index_keys), tmp_path)
    return recorder.statements


def test_postgres_engine_indexes_the_leading_key_and_join_keys_before_vacuum_analyze(monkeypatch, tmp_path):
    statements = _open_postgres(
        monkeypatch, tmp_path, ["cs_sold_date_sk", "cs_order_number", "cs_quantity"], index_keys=True
    )

    created = [statement for statement in statements if statement.startswith("CREATE INDEX")]
    assert created == [
        'CREATE INDEX "cs_cs_sold_date_sk_ix" ON cs ("cs_sold_date_sk")',
        'CREATE INDEX "cs_cs_order_number_ix" ON cs ("cs_order_number")',
    ]
    assert statements.index(created[-1]) < statements.index("VACUUM (ANALYZE) cs")


def test_postgres_engine_keeps_only_the_leading_index_when_keys_are_not_indexed(monkeypatch, tmp_path):
    statements = _open_postgres(
        monkeypatch, tmp_path, ["cs_sold_date_sk", "cs_order_number", "cs_quantity"], index_keys=False
    )

    assert [statement for statement in statements if statement.startswith("CREATE INDEX")] == [
        'CREATE INDEX "cs_cs_sold_date_sk_ix" ON cs ("cs_sold_date_sk")'
    ]


def test_postgres_engine_creates_the_dataset_indexes_whose_columns_exist(monkeypatch, tmp_path):
    recorder = _RecordingPostgres(["channel", "sale_id", "sold_date_d_date", "net_paid"])
    monkeypatch.setattr(PostgresEngine, "_connect", staticmethod(lambda: recorder))
    data = tmp_path / "obt.tbl"
    data.write_text("1|2|3|4|\n")
    indexes = (("sale_id",), ("sold_date_d_date", "channel"), ("absent_column",))
    PostgresEngine(15.0).open(Dataset("t", "CREATE TABLE obt (x INT)", {"obt": data}, False, indexes), tmp_path)

    assert [statement for statement in recorder.statements if statement.startswith("CREATE INDEX")] == [
        'CREATE INDEX "obt_channel_ix" ON obt ("channel")',
        'CREATE INDEX "obt_x0_ix" ON obt ("sale_id")',
        'CREATE INDEX "obt_x1_ix" ON obt ("sold_date_d_date", "channel")',
    ]
    assert recorder.statements.index("VACUUM (ANALYZE) obt") > recorder.statements.index(
        'CREATE INDEX "obt_x1_ix" ON obt ("sold_date_d_date", "channel")'
    )


def test_obt_dataset_indexes_cover_the_self_join_and_subquery_columns():
    from scripts.sql_execution_gate.obt import OBT_INDEXES

    assert ("sale_id",) in OBT_INDEXES
    assert ("item_i_item_id",) in OBT_INDEXES
    assert ("sold_date_d_date", "sold_date_d_week_seq", "channel") in OBT_INDEXES


def test_sqlite_engine_indexes_the_obt_self_join_column_so_q95_is_not_a_quadratic_scan(tmp_path):
    from scripts.sql_execution_gate.obt import OBT_INDEXES

    (tmp_path / "obt.tbl").write_text("".join(f"web|{i % 40}|{i % 3}|\n" for i in range(300)))
    ddl = "CREATE TABLE obt (channel TEXT, sale_id INTEGER, warehouse_sk INTEGER)"
    sql = (
        "SELECT COUNT(*) FROM obt a JOIN obt b ON a.sale_id = b.sale_id AND a.warehouse_sk <> b.warehouse_sk "
        "WHERE a.channel = 'web' AND b.channel = 'web'"
    )
    engine = SqliteEngine(30.0)
    engine.open(Dataset("t", ddl, {"obt": tmp_path / "obt.tbl"}, False, OBT_INDEXES), tmp_path)
    plan = " ".join(row[3] for row in engine.connection.execute(f"EXPLAIN QUERY PLAN {sql}"))
    engine.close()
    assert "obt_x0_ix (sale_id=?)" in plan
    assert "SCAN b" not in plan


def test_sqlite_engine_indexes_the_correlation_key_so_an_exists_subquery_is_never_a_scan(tmp_path):
    rows, orders = 600, 50
    (tmp_path / "cs.tbl").write_text(
        "".join(f"{i}|{i % orders}|{i % 3}|{i % 11}|\n" for i in range(rows)),
    )
    ddl = "CREATE TABLE cs (cs_sold_date_sk INTEGER, cs_order_number INTEGER, cs_warehouse_sk INTEGER, cs_qty INTEGER)"
    sql = (
        "SELECT COUNT(*) FROM cs AS cs1 WHERE EXISTS (SELECT * FROM cs AS cs2 "
        "WHERE cs1.cs_order_number = cs2.cs_order_number AND cs1.cs_warehouse_sk <> cs2.cs_warehouse_sk)"
    )
    expected = sum(1 for i in range(rows) if any(j % orders == i % orders and j % 3 != i % 3 for j in range(rows)))
    engine = SqliteEngine(30.0)
    engine.open(Dataset("t", ddl, {"cs": tmp_path / "cs.tbl"}), tmp_path)
    plan = " ".join(row[3] for row in engine.connection.execute(f"EXPLAIN QUERY PLAN {sql}"))
    assert engine.execute(sql) == [(expected,)]
    engine.close()
    assert "cs_cs_order_number_ix (cs_order_number=?)" in plan
    assert "SCAN cs2" not in plan


def test_run_engines_times_each_executed_query_and_not_cache_hits(tiny, tmp_path):
    side = _side("candidate", {"a": (SQLITE_RATIO_EXACT, DUCKDB_RATIO), "b": (SQLITE_RATIO_EXACT, DUCKDB_RATIO)})
    results, _, _ = gate.run_engines([DuckdbEngine, SqliteEngine], tiny, {"candidate": side}, 30.0, tmp_path)
    assert results[("sqlite", "tiny", "a", "candidate")].seconds > 0
    assert results[("sqlite", "tiny", "b", "candidate")].seconds == 0.0
    assert results[("sqlite", "tiny", "b", "candidate")].rows == results[("sqlite", "tiny", "a", "candidate")].rows


def test_slowest_ranks_candidate_executions_per_engine_and_render_prints_them():
    results = {
        ("sqlite", "tpcds", "16", "candidate"): gate.Outcome(rows=[], seconds=12.5),
        ("sqlite", "tpcds", "1", "candidate"): gate.Outcome(rows=[], seconds=0.2),
        ("sqlite", "tpcds", "13", "candidate"): gate.Outcome(error="timeout: exceeded 15s", seconds=15.0),
        ("sqlite", "tpcds", "16", "baseline"): gate.Outcome(rows=[], seconds=99.0),
    }
    table = gate.slowest(results, limit=2)
    assert table == {
        "sqlite": [
            {"benchmark": "tpcds", "query": "13", "seconds": 15.0, "timed_out": True},
            {"benchmark": "tpcds", "query": "16", "seconds": 12.5, "timed_out": False},
        ]
    }
    text = gate.render(gate.Report(), {"sqlite": "3"}, {}, {}, table, 15.0)
    assert "per-query budget 15s" in text
    assert "  sqlite tpcds q13 15.00s TIMED OUT" in text
    assert "  sqlite tpcds q16 12.50s" in text


def test_slowest_marks_a_postgres_statement_timeout_as_timed_out():
    results = {
        ("postgres", "tpch", "20", "candidate"): gate.Outcome(
            error="QueryCanceled: canceling statement due to statement timeout", seconds=15.0
        ),
        ("postgres", "tpch", "1", "candidate"): gate.Outcome(error="SyntaxError: boom", seconds=0.1),
    }
    assert [(row["query"], row["timed_out"]) for row in gate.slowest(results)["postgres"]] == [
        ("20", True),
        ("1", False),
    ]


@pytest.mark.parametrize("base", [None, gate.Outcome(error="timeout"), gate.Outcome()])
def test_obt_base_equivalence_fails_closed_without_base_rows(base):
    candidate = gate.Outcome(rows=[(1,)])
    results = {("duckdb", "tpcds_obt", "1", "candidate"): candidate}
    if base is not None:
        results[("duckdb", "tpcds", "1", "candidate")] = base
    side = {"queries": {"tpcds_obt": {"1": {"duckdb": "SELECT 1"}}}}
    report = gate.evaluate(results, {"candidate": side}, {}, [], ["duckdb"])
    assert not report.passed
    assert [(f.benchmark, f.check) for f in report.unexplained] == [("tpcds_obt", "base-equivalence")]


@pytest.mark.parametrize("engine_class", [SqliteEngine, DuckdbEngine, DatafusionEngine], ids=lambda item: item.name)
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("CREATE VIEW v AS SELECT 42 AS a; SELECT a FROM v; DROP VIEW v", [(42,)]),
        ("CREATE VIEW v AS SELECT 42 AS a; SELECT a FROM v WHERE a = 1; DROP VIEW v", []),
        ("CREATE VIEW v AS SELECT 42 AS a; DROP VIEW v", []),
        ("SELECT 1; SELECT 2", [(1,)]),
    ],
)
def test_script_returns_the_rows_of_its_query(tmp_path, engine_class, script, expected):
    if not engine_class.available():
        pytest.skip(f"{engine_class.name} is not installed")
    engine = engine_class(30.0)
    engine.open(Dataset("none", "", {}), tmp_path)
    try:
        assert engine.execute(script) == expected
    finally:
        engine.close()


@pytest.mark.parametrize("engine_class", [DuckdbEngine, DatafusionEngine], ids=lambda item: item.name)
def test_rows_written_by_a_script_are_not_its_result(tmp_path, engine_class):
    if not engine_class.available():
        pytest.skip(f"{engine_class.name} is not installed")
    engine = engine_class(30.0)
    engine.open(Dataset("none", "", {}), tmp_path)
    try:
        script = "CREATE TABLE t AS SELECT 1 AS a; INSERT INTO t VALUES (7); SELECT a FROM t ORDER BY a; DROP TABLE t"
        assert engine.execute(script) == [(1,), (7,)]
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("CREATE TABLE q AS SELECT 1 AS a, 'x' AS b; PIVOT q ON b USING sum(a); DROP TABLE q", [(1,)]),
        ("CREATE TABLE q (a INT); INSERT INTO q VALUES (7) RETURNING a; DROP TABLE q", [(7,)]),
        ("CREATE TABLE q (a INT); INSERT INTO q VALUES (7); DROP TABLE q", []),
        ('CREATE TABLE q ("Count" INT); INSERT INTO q VALUES (7) RETURNING *; DROP TABLE q', [(7,)]),
        ("CREATE TABLE q (\"Count\" TEXT); INSERT INTO q VALUES ('é') returning *; DROP TABLE q", [("é",)]),
        (
            'CREATE TABLE q AS SELECT 1 AS "Count"; UPDATE q SET "Count" = 8 RETURNING "Count"; DROP TABLE q',
            [(8,)],
        ),
        ("CREATE TABLE q (\"Count\" TEXT); INSERT INTO q VALUES ('RETURNING') /* RETURNING */; DROP TABLE q", []),
        ('CREATE TABLE q AS SELECT 1 AS a; SELECT count(*) AS "Count" FROM q; DROP TABLE q', [(1,)]),
    ],
)
def test_duckdb_script_tells_rows_from_change_counts(tmp_path, script, expected):
    engine = DuckdbEngine(30.0)
    engine.open(Dataset("none", "", {}), tmp_path)
    try:
        assert engine.execute(script) == expected
    finally:
        engine.close()
