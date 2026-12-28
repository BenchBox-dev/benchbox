from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.read_primitives.dataframe_queries import (
    REGISTRY,
    get_skip_for_dataframe,
    get_skip_for_datafusion,
    get_skip_for_polars,
    get_skip_for_pyspark,
)
from benchbox.core.read_primitives.sampling import check_independent_draws

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_COLUMNS = ("l_orderkey", "l_linenumber", "l_extendedprice", "l_returnflag")
_PRICE = {"A": 1.0, "N": 10.0, "R": 100.0}
_SAMPLED = ("sampling_random_filter", "sampling_bernoulli", "sampling_random_topn")
_REGISTERED = ("sampling_full_scan", "sampling_limit", "sampling_topn", *_SAMPLED)
_BLOCK = ("sampling_system", "sampling_system_random", "sampling_system_random_topn", "sampling_key")


def _flags(count: int) -> list[str]:
    return [("A", "N", "R")[index % 3] if index % 7 else "R" for index in range(count)]


def _table(count: int) -> dict[str, list[Any]]:
    flags = _flags(count)
    return {
        "l_orderkey": list(range(count)),
        "l_linenumber": [1] * count,
        "l_extendedprice": [_PRICE[flag] for flag in flags],
        "l_returnflag": flags,
    }


def _polars_context(data: dict[str, list[Any]]) -> Any:
    import polars as pl

    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    schema = {
        "l_orderkey": pl.Int64,
        "l_linenumber": pl.Int64,
        "l_extendedprice": pl.Float64,
        "l_returnflag": pl.String,
    }
    ctx = PolarsDataFrameAdapter().create_context()
    ctx.register_table("lineitem", pl.DataFrame(data, schema=schema).lazy())
    return ctx


def _pandas_context(data: dict[str, list[Any]]) -> Any:
    import pandas as pd

    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("lineitem", pd.DataFrame(data, columns=list(_COLUMNS)).astype({"l_extendedprice": "float64"}))
    return ctx


def _row(result: Any) -> dict[str, Any]:
    import polars as pl

    native = getattr(result, "native", result)
    if isinstance(native, pl.LazyFrame):
        native = native.collect()
    if isinstance(native, pl.DataFrame):
        native = native.to_pandas()
    assert list(native.columns) == ["sampled_rows", "avg_price", "flag_a", "flag_n", "flag_r"]
    assert len(native) == 1
    record = native.iloc[0].to_dict()
    return {key: None if value != value else value for key, value in record.items()}


def _run(surface: str, query_id: str, data: dict[str, list[Any]]) -> dict[str, Any]:
    query = REGISTRY.get_or_raise(query_id)
    if surface == "expression":
        return _row(query.expression_impl(_polars_context(data)))
    return _row(query.pandas_impl(_pandas_context(data)))


def _expected(flags: list[str]) -> dict[str, Any]:
    prices = [_PRICE[flag] for flag in flags]
    return {
        "sampled_rows": len(flags),
        "avg_price": sum(prices) / len(prices) if prices else None,
        "flag_a": flags.count("A"),
        "flag_n": flags.count("N"),
        "flag_r": flags.count("R"),
    }


def _assert_row(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    assert (
        actual["avg_price"] == pytest.approx(expected["avg_price"])
        if expected["avg_price"]
        else not actual["avg_price"]
    )
    assert {key: actual[key] for key in actual if key != "avg_price"} == {
        key: expected[key] for key in expected if key != "avg_price"
    }


def _assert_consistent(row: dict[str, Any]) -> None:
    flags = row["flag_a"] + row["flag_n"] + row["flag_r"]
    assert flags == row["sampled_rows"]
    weighted = row["flag_a"] * _PRICE["A"] + row["flag_n"] * _PRICE["N"] + row["flag_r"] * _PRICE["R"]
    assert row["avg_price"] * row["sampled_rows"] == pytest.approx(weighted)


@pytest.mark.parametrize("surface", ["expression", "pandas"])
def test_full_scan_summarises_every_row(surface):
    data = _table(1000)

    _assert_row(_run(surface, "sampling_full_scan", data), _expected(data["l_returnflag"]))


@pytest.mark.parametrize("surface", ["expression", "pandas"])
def test_limit_summarises_first_hundred_rows(surface):
    data = _table(1000)

    _assert_row(_run(surface, "sampling_limit", data), _expected(data["l_returnflag"][:100]))


@pytest.mark.parametrize("surface", ["expression", "pandas"])
@pytest.mark.parametrize("query_id", _SAMPLED)
def test_empty_table_gives_null_average_and_zero_counts(surface, query_id):
    row = _run(surface, query_id, _table(0))

    assert row["avg_price"] is None
    assert {key: row[key] for key in ("sampled_rows", "flag_a", "flag_n", "flag_r")} == {
        "sampled_rows": 0,
        "flag_a": 0,
        "flag_n": 0,
        "flag_r": 0,
    }


@pytest.mark.parametrize("surface", ["expression", "pandas"])
def test_random_top_n_takes_exactly_n_rows_or_all_when_fewer(surface):
    full = _run(surface, "sampling_random_topn", _table(5000))
    short = _run(surface, "sampling_random_topn", _table(30))

    assert full["sampled_rows"] == 100
    _assert_consistent(full)
    _assert_row(short, _expected(_table(30)["l_returnflag"]))


@pytest.mark.parametrize("surface", ["expression", "pandas"])
@pytest.mark.parametrize("query_id", ["sampling_random_filter", "sampling_bernoulli"])
@pytest.mark.parametrize("draw, expected_rows", [(0.009, 4), (0.01, 0)])
def test_one_percent_draw_selects_only_values_below_threshold(surface, query_id, monkeypatch, draw, expected_rows):
    import numpy as np

    class Draw:
        def random(self, size):
            return np.full(size, draw)

    monkeypatch.setattr("benchbox.core.read_primitives.sampling_frames._draw_generator", Draw)
    data = _table(4)
    _assert_row(_run(surface, query_id, data), _expected(data["l_returnflag"][:expected_rows]))


def test_registry_holds_only_implementable_sampling_queries():
    sampling_ids = {query.query_id for query in REGISTRY.get_all_queries() if query.query_id.startswith("sampling_")}

    assert sampling_ids == set(_REGISTERED)


def test_published_query_counts_match_both_catalogs():
    from benchbox.core.benchmark_registry import get_benchmark_metadata
    from benchbox.core.read_primitives.catalog import load_primitives_catalog

    published = get_benchmark_metadata("read_primitives")
    assert published is not None
    sql, frames = len(load_primitives_catalog().queries), len(REGISTRY.get_all_queries())
    assert published["num_queries"] == sql
    assert published["query_description"].startswith(f"{sql} SQL queries and {frames} DataFrame queries")


def test_block_sampling_and_extras_are_skipped_for_every_dataframe_platform():
    assert set(_BLOCK) <= set(get_skip_for_dataframe())
    assert not set(_REGISTERED) & set(get_skip_for_dataframe())


@pytest.mark.parametrize("skips", [get_skip_for_pyspark, get_skip_for_datafusion])
def test_random_queries_are_skipped_where_only_polars_implements_them(skips):
    assert set(_SAMPLED) <= set(skips())
    assert not {"sampling_full_scan", "sampling_limit", "sampling_topn"} & set(skips())
    assert not set(_SAMPLED) & set(get_skip_for_polars())


@pytest.mark.parametrize("surface", ["expression", "pandas"])
def test_ordered_topn_follows_both_keys_whatever_the_storage_order(surface):
    data = _table(150)
    data["l_linenumber"] = [key % 4 for key in data["l_orderkey"]]
    data["l_orderkey"] = [key // 4 for key in data["l_orderkey"]]
    expected = _expected(data["l_returnflag"][:100])
    stored = {name: values[::-1] for name, values in data.items()}
    _assert_row(_run(surface, "sampling_topn", stored), expected)


@pytest.mark.parametrize("surface", ["expression", "pandas"])
def test_random_top_uses_keys_not_input_order(surface, monkeypatch):
    import numpy as np

    from benchbox.core.read_primitives import sampling_frames

    if surface == "expression":
        import polars as pl

        def keyed(ctx):
            return ctx.get_table("lineitem").native.with_columns((-pl.col("l_orderkey")).alias("_draw"))

        monkeypatch.setattr(sampling_frames, "_polars_keyed", keyed)
    else:

        class Draw:
            def random(self, size):
                return np.linspace(1, 0, size)

        monkeypatch.setattr(sampling_frames, "_draw_generator", Draw)
    data = _table(101)
    _assert_row(_run(surface, "sampling_random_topn", data), _expected(data["l_returnflag"][1:]))


@pytest.mark.parametrize("qid", ["sampling_random_filter", "sampling_bernoulli"])
def test_missing_or_dead_random_filter_on_large_population(qid):
    full = (60000, 10, 20000, 20000, 20000)
    reference = [(600, 10, 200, 200, 200)]
    check_independent_draws(qid, reference, [(604, 11, 200, 200, 204)], full)
    for invalid in (full, (0, None, 0, 0, 0)):
        with pytest.raises(ValueError, match="sample size"):
            check_independent_draws(qid, reference, [invalid], full)


def test_independent_draws_check_every_count_and_fixed_sizes():
    reference = [(5, 10, 2, 2, 1)]
    full = (500, 10, 250, 100, 150)
    with pytest.raises(ValueError, match="price"):
        check_independent_draws(
            "sampling_limit", [(100, 10, 50, 20, 30)], [(100, 11, 50, 20, 30)], (100, 10, 50, 20, 30)
        )
    check_independent_draws("sampling_random_filter", reference, [(0, None, 0, 0, 0)], full)
    with pytest.raises(ValueError, match="counts"):
        check_independent_draws("sampling_random_filter", reference, [(88, 11, 44, 44, 4)], full)
    with pytest.raises(ValueError, match="population"):
        check_independent_draws("sampling_bernoulli", reference, [(101, 10, 0, 101, 0)], full)
    with pytest.raises(ValueError, match="fixed-size"):
        check_independent_draws("sampling_random_topn", [(100, 10, 50, 20, 30)], [(99, 10, 50, 20, 29)], full)
