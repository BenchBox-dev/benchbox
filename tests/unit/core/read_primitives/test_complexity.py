from __future__ import annotations

import itertools
import sqlite3
from typing import Any

import pytest

from benchbox.core.hooks.benchmark_hooks import BenchmarkHookRegistry, BenchmarkOptionError
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.complexity import ANCHORS, PAIR_WIDTHS, complexity_probes
from benchbox.core.read_primitives.pairs import select_pairs
from benchbox.core.read_primitives.simplification import PROBES
from benchbox.core.read_primitives.simplification_frames import _make_impls

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_COLUMNS = ("l_orderkey", "l_quantity", "l_suppkey", "l_discount", "l_tax")
_FAMILIES = tuple(ANCHORS)


def _rows() -> list[tuple[Any, ...]]:
    quantities = (None, 5.0, 19.9, 20.0, 21.5, 24.0, 25.0, 25.5, 26.0, 27.0, 30.0, 30.5, 35.0)
    suppkeys = (None, 1, 2, 3, 5, 9, 17, 32, 33)
    discounts = (None, 0.02, 0.05, 0.08)
    taxes = (None, 0.02, 0.04, 0.06)
    return [(index, *row) for index, row in enumerate(itertools.product(quantities, suppkeys, discounts, taxes))]


@pytest.fixture(scope="module")
def counts() -> dict[str, int]:
    connection = sqlite3.connect(":memory:")
    connection.execute(f"CREATE TABLE lineitem ({', '.join(_COLUMNS)})")
    connection.executemany(f"INSERT INTO lineitem VALUES ({', '.join('?' * len(_COLUMNS))})", _rows())
    shared = {"optimizer_simplify_ref_quantity", "optimizer_simplify_ref_interval"}
    probes = [p for p in PROBES if p.query_id in shared] + list(complexity_probes(PAIR_WIDTHS))
    result = {probe.query_id: connection.execute(probe.sql).fetchone()[0] for probe in probes}
    connection.close()
    return result


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " ",
        ",",
        "2,",
        ",2",
        "2,,4",
        "0",
        "1",
        "3",
        "64",
        "-2",
        "+2",
        "two",
        "2.0",
        "4,2",
        "2,2",
        "2,4,4",
        "2,4,8,16,32,64",
    ],
)
def test_pair_widths_option_rejects_invalid_lists(raw):
    with pytest.raises(BenchmarkOptionError):
        BenchmarkHookRegistry.parse_options("read_primitives", [("pair_widths", raw)])


def test_pair_widths_option_parses_ascending_subset_and_full_list():
    parsed = BenchmarkHookRegistry.parse_options("read_primitives", [("pair_widths", " 2, 8,32 ")])
    full = BenchmarkHookRegistry.parse_options("read_primitives", [("pair_widths", "2,4,8,16,32")])

    assert parsed == {"pair_widths": (2, 8, 32)}
    assert full == {"pair_widths": PAIR_WIDTHS}


def test_pair_widths_requires_paired_mode():
    with pytest.raises(BenchmarkOptionError, match="paired=true"):
        ReadPrimitivesBenchmark(pair_widths=(2,))
    with pytest.raises(BenchmarkOptionError, match="paired=true"):
        ReadPrimitivesBenchmark(paired=False, pair_widths=(2,))
    with pytest.raises(BenchmarkOptionError):
        ReadPrimitivesBenchmark(paired=True, pair_widths=(4, 2))


def test_default_pairs_and_catalog_are_unchanged_by_widths():
    plain = ReadPrimitivesBenchmark(paired=True)
    widened = ReadPrimitivesBenchmark(paired=True, pair_widths=(2, 32))

    assert plain.query_pairs is PROBES
    assert widened.query_pairs[: len(PROBES)] == PROBES
    assert ReadPrimitivesBenchmark.query_pairs is PROBES
    catalog_ids = set(widened.query_manager.get_all_queries())
    assert not any(probe.query_id in catalog_ids for probe in widened.query_pairs[len(PROBES) :])
    assert catalog_ids == set(plain.query_manager.get_all_queries())


def test_generated_probes_are_deterministic_and_carry_widths():
    first = complexity_probes(PAIR_WIDTHS)
    assert first == complexity_probes(PAIR_WIDTHS)
    assert len({probe.query_id for probe in first}) == len(first)
    by_id = {probe.query_id: probe for probe in PROBES + first}
    challenges = [probe for probe in first if probe.reference_id]
    assert len(challenges) == len(_FAMILIES) * len(PAIR_WIDTHS)
    assert all(probe.width in PAIR_WIDTHS for probe in first)
    for probe in challenges:
        assert probe.reference_id in by_id
        assert probe.family in _FAMILIES
        assert probe.selection_ids == (ANCHORS[probe.family],)


def test_anchors_are_unique_existing_ordinary_queries():
    ordinary = {probe.query_id for probe in PROBES if probe.reference_id}
    assert len(set(ANCHORS.values())) == len(ANCHORS)
    assert set(ANCHORS.values()) <= ordinary


@pytest.mark.parametrize("family", _FAMILIES)
@pytest.mark.parametrize("widths", [PAIR_WIDTHS, (4, 16)])
def test_anchor_selects_existing_challenge_plus_one_case_per_width(family, widths):
    from types import SimpleNamespace

    benchmark = SimpleNamespace(query_pairs=PROBES + complexity_probes(widths))

    selected = select_pairs(benchmark, [ANCHORS[family].upper()])
    challenges = [probe for probe in selected if probe.reference_id]

    assert len(challenges) == 1 + len(widths)
    assert [probe.width for probe in challenges if probe.family == family] == list(widths)
    assert {probe.query_id for probe in selected} >= {probe.reference_id for probe in challenges}


def test_selecting_every_anchor_yields_all_generated_cases():
    benchmark = ReadPrimitivesBenchmark(paired=True, pair_widths=PAIR_WIDTHS)

    selected = select_pairs(benchmark, list(ANCHORS.values()))

    assert len([probe for probe in selected if probe.reference_id]) == len(ANCHORS) * (1 + len(PAIR_WIDTHS))


def test_default_pairs_ignore_generated_anchors_without_widths():
    benchmark = ReadPrimitivesBenchmark(paired=True)

    selected = select_pairs(benchmark, [ANCHORS["multi_pass"]])

    assert [probe.query_id for probe in selected if probe.reference_id] == [ANCHORS["multi_pass"]]


def test_fixture_distinguishes_filters_and_includes_nulls(counts):
    total = len(_rows())
    reference = counts["optimizer_simplify_ref_quantity"]
    assert 0 < reference < total
    assert sum(row[1] is None for row in _rows()) > 0
    assert (
        counts["optimizer_complexity_ref_common_factors_w32"] > counts["optimizer_complexity_ref_common_factors_w2"] > 0
    )
    assert 0 < counts["optimizer_simplify_ref_interval"] != reference


@pytest.mark.parametrize(
    "probe", [p for p in complexity_probes(PAIR_WIDTHS) if p.reference_id], ids=lambda p: p.query_id
)
def test_generated_challenge_matches_reference_on_nullable_data(probe, counts):
    assert counts[probe.query_id] == counts[probe.reference_id]


@pytest.mark.parametrize("probe", complexity_probes((32,)), ids=lambda p: p.query_id)
def test_width_32_predicates_are_linear_and_run_in_pandas_and_polars(probe, counts):
    import pandas as pd

    assert len(probe.predicate) < 4000
    frame = pd.DataFrame(_rows(), columns=list(_COLUMNS))
    expression_impl, pandas_impl = _make_impls(probe)
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("lineitem", frame)
    result = pandas_impl(ctx)
    result = getattr(result, "native", result)
    assert int(result["matched_rows"].iloc[0]) == counts[probe.query_id]

    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    pctx = PolarsDataFrameAdapter().create_context()
    pctx.register_table(
        "lineitem", pl.DataFrame(_rows(), schema=list(_COLUMNS), orient="row", infer_schema_length=None).lazy()
    )
    assert expression_impl(pctx).collect()["matched_rows"].to_list() == [counts[probe.query_id]]
