from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import click
import pytest

from benchbox.cli.run_pairs import report_pairs
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.pairs import run_pairs, select_pairs
from benchbox.core.read_primitives.simplification import Probe
from benchbox.utils.dialect_utils import same_query_structure

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REF = Probe("ref", "reference", "l_quantity > 5", None, False)
_CASE = Probe("case", "range", "l_quantity > 5 AND l_quantity > 0", "ref", False)


class Source:
    settings = {"storage": "memory"}

    def __init__(self, mode):
        self.events = []
        self.mode = mode

    def prepare(self, probe):
        if self.mode == "unsupported" and probe == _CASE:
            raise QuerySkippedError("NULL semantics differ")

        def execute():
            self.events.append(probe.query_id)
            return 3 if probe == _CASE and self.mode == "wrong" else 2

        return execute, _REF.sql if self.mode == "rewritten" else probe.sql

    def plans(self, probe):
        self.events.append("explain:" + probe.query_id)
        return None, None


@pytest.mark.parametrize(
    "left,right,expected",
    [
        (None, None, "match"),
        (None, 0, "mismatch"),
        (0.1 + 0.2, 0.3, "match"),
        (Decimal("100000000000.01"), Decimal("100000000000.02"), "mismatch"),
        (2**60, 2**60 + 1, "mismatch"),
    ],
)
def test_revenue_comparison_preserves_fractions_and_nulls(left, right, expected):
    class Revenue(Source):
        def prepare(self, probe):
            return lambda: right if probe == _CASE else left, probe.sql

    report = run_pairs(Revenue("normal"), "duckdb", 2, 1, [_REF, _CASE], control=_REF)
    case = report["cases"][0]
    assert case["correctness"] == expected
    assert case["challenge"]["samples"][0]["value"] == (str(right) if isinstance(right, Decimal) else right)
    if expected == "mismatch":
        assert "median_ratio" not in case


@pytest.mark.parametrize("mode,status", [("wrong", "mismatch"), ("rewritten", "match"), ("unsupported", "unsupported")])
def test_no_credit_for_invalid_pairs(mode, status):
    source = Source(mode)
    report = run_pairs(source, "sqlite", 4, 1, [_REF, _CASE], control=ReadPrimitivesBenchmark.pair_control)
    case = report["cases"][0]
    assert case["correctness"] == status
    assert "median_ratio" not in case and "median_delta_ms" not in case
    assert case["plan_comparison"] == "unknown"
    result = SimpleNamespace(execution_metadata={"paired_diagnostics": report})
    if mode == "wrong":
        with pytest.raises(click.ClickException, match="case"):
            report_pairs(result, "read_primitives", quiet=True)
    else:
        report_pairs(result, "read_primitives", quiet=True)


def test_failed_diagnostics_report_the_saved_measurement_even_in_quiet_mode():
    result = SimpleNamespace(
        execution_metadata={"paired_diagnostics": {"status": "failed", "error_type": "RuntimeError"}}
    )
    with pytest.raises(click.ClickException, match="Benchmark saved.*RuntimeError"):
        report_pairs(result, "read_primitives", quiet=True)


def test_clickhouse_settings_do_not_mask_filter_changes():
    settings = " SETTINGS joined_subquery_requires_alias = 0"
    assert same_query_structure(_CASE.sql, _CASE.sql + settings, "clickhouse")
    assert not same_query_structure(_CASE.sql, _REF.sql + settings, "clickhouse")
    assert not same_query_structure(_CASE.sql, "SELECT (", "clickhouse")


def test_warm_abba_and_post_measurement_analysis(monkeypatch):
    source = Source("match")
    durations = iter([0.001, 0.001, 0.002, 0.003, 0.009, 0.002])
    monkeypatch.setattr("benchbox.core.read_primitives.pairs.elapsed_seconds", lambda start: next(durations))
    case = run_pairs(source, "sqlite", 4, 1, [_REF, _CASE], control=ReadPrimitivesBenchmark.pair_control)["cases"][0]
    assert source.events == ["scan_control"] * 3 + [
        "ref",
        "case",
        "ref",
        "case",
        "case",
        "ref",
        "explain:scan_control",
        "explain:ref",
        "explain:case",
    ]
    assert case["median_ratio"] == 3
    assert case["median_delta_ms"] == 4
    assert case["challenge"]["mad_ms"] == 3
    assert case["plan_comparison"] == "unknown"


def test_missing_reference_and_invalid_selection():
    source = Source("match")
    control = ReadPrimitivesBenchmark.pair_control
    assert run_pairs(source, "sqlite", 1, 1, [_CASE], control=control)["cases"][0]["correctness"] == "missing_reference"
    with pytest.raises(ValueError, match="ABBA"):
        run_pairs(source, "sqlite", 1, 21, [_REF, _CASE], control=control)


def test_pair_selection_does_not_expand_to_unrelated_challenges():
    benchmark = SimpleNamespace(query_pairs=(_REF, _CASE, Probe("other", "range", "x", "ref", False)))
    assert select_pairs(benchmark, ["CASE", "ordinary"]) == (_REF, _CASE)
    for subset in ([], ["ordinary"], ["ref"]):
        with pytest.raises(ValueError, match="challenge"):
            select_pairs(benchmark, subset)
