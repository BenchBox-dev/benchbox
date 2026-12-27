from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from benchbox.core.dataframe.pandas_groups import collect, native_frame
from benchbox.core.dataframe.pandas_ops import mean
from benchbox.core.dataframe.query import DataFrameQuery, QueryCategory
from benchbox.core.read_primitives.sampling_sql import (
    LIMIT_ROWS,
    RANDOM_FILTER_PERCENT,
    SAMPLING_QUERIES,
    TOPN_KEYS,
)

if TYPE_CHECKING:
    from benchbox.core.dataframe.context import DataFrameContext

_COLUMNS = ["l_extendedprice", "l_returnflag"]
_FLAGS = (("flag_a", "A"), ("flag_n", "N"), ("flag_r", "R"))

SAMPLING_FRAME_SKIPS = (
    "sampling_system",
    "sampling_system_random",
    "sampling_system_random_topn",
    "sampling_key",
)
SAMPLING_NON_POLARS_EXPRESSION_SKIPS = (
    "sampling_random_filter",
    "sampling_bernoulli",
    "sampling_random_topn",
)


def _aggregates(ctx: DataFrameContext) -> list[Any]:
    flags = ctx.col("l_returnflag")
    counts = [
        ctx.when(flags == ctx.lit(flag)).then(ctx.lit(1)).otherwise(ctx.lit(0)).sum().alias(name)
        for name, flag in _FLAGS
    ]
    return [ctx.count().alias("sampled_rows"), ctx.col("l_extendedprice").mean().alias("avg_price"), *counts]


def _full_scan_expression(ctx: DataFrameContext) -> Any:
    return ctx.get_table("lineitem").select(*_aggregates(ctx))


def _limit_expression(ctx: DataFrameContext) -> Any:
    return ctx.get_table("lineitem").select(*_COLUMNS).limit(LIMIT_ROWS).select(*_aggregates(ctx))


def _ordered_expression(ctx: DataFrameContext) -> Any:
    rows = ctx.get_table("lineitem").select(*_COLUMNS, *TOPN_KEYS)
    return rows.sort(list(TOPN_KEYS)).limit(LIMIT_ROWS).select(*_aggregates(ctx))


def polars_average(column: str) -> Any:
    import polars as pl

    return (pl.col(column).sum().cast(pl.Float64) / pl.count(column)).fill_nan(None)


def _polars_summary(frame: Any) -> Any:
    import polars as pl

    counts = [(pl.col("l_returnflag") == flag).sum().cast(pl.Int64).alias(name) for name, flag in _FLAGS]
    return frame.select(
        pl.len().cast(pl.Int64).alias("sampled_rows"),
        polars_average("l_extendedprice").alias("avg_price"),
        *counts,
    )


def _draw_generator() -> Any:
    import numpy as np

    return np.random.default_rng()


def _polars_keyed(ctx: DataFrameContext) -> Any:
    import polars as pl

    rng = _draw_generator()
    draw = pl.col("l_returnflag").map_batches(
        lambda batch: pl.Series(rng.random(len(batch))), return_dtype=pl.Float64, is_elementwise=True
    )
    return ctx.get_table("lineitem").native.select(*_COLUMNS).with_columns(draw.alias("_draw"))


def _polars_filter_expression(ctx: DataFrameContext) -> Any:
    import polars as pl

    return _polars_summary(_polars_keyed(ctx).filter(pl.col("_draw") < RANDOM_FILTER_PERCENT))


def _polars_top_expression(ctx: DataFrameContext) -> Any:
    return _polars_summary(_polars_keyed(ctx).bottom_k(LIMIT_ROWS, by="_draw"))


def _pandas_rows(ctx: DataFrameContext, *extra: str) -> Any:
    return collect(native_frame(ctx.get_table("lineitem")[[*_COLUMNS, *extra]]))


def _pandas_summary(ctx: DataFrameContext, rows: Any) -> Any:
    count = len(rows)
    flags = rows["l_returnflag"]
    data: dict[str, Any] = {
        "sampled_rows": count,
        "avg_price": mean(rows["l_extendedprice"]) if count else None,
    }
    data.update({name: int((flags == flag).sum()) for name, flag in _FLAGS})
    return ctx.scalar_to_df(data)


def _pandas_full_scan(ctx: DataFrameContext) -> Any:
    return _pandas_summary(ctx, _pandas_rows(ctx))


def _pandas_limit(ctx: DataFrameContext) -> Any:
    return _pandas_summary(ctx, _pandas_rows(ctx).head(LIMIT_ROWS))


def _pandas_filter(ctx: DataFrameContext) -> Any:
    rows = _pandas_rows(ctx)
    return _pandas_summary(ctx, rows[_draw_generator().random(len(rows)) < RANDOM_FILTER_PERCENT])


def _pandas_top(ctx: DataFrameContext) -> Any:
    rows = _pandas_rows(ctx)
    keyed = rows.assign(_draw=_draw_generator().random(len(rows)))
    return _pandas_summary(ctx, keyed.nsmallest(LIMIT_ROWS, "_draw"))


def _pandas_ordered(ctx: DataFrameContext) -> Any:
    return _pandas_summary(ctx, _pandas_rows(ctx, *TOPN_KEYS).nsmallest(LIMIT_ROWS, list(TOPN_KEYS)))


def _named(impl: Callable[[DataFrameContext], Any], query_id: str, family: str) -> Callable[[DataFrameContext], Any]:
    def run(ctx: DataFrameContext) -> Any:
        return impl(ctx)

    run.__name__ = f"{query_id}_{family}_impl"
    return run


def sampling_queries() -> list[DataFrameQuery]:
    specs = (
        (
            "sampling_full_scan",
            "Sampling baseline: full scan",
            "Row count, average price and return-flag counts over every lineitem row",
            [QueryCategory.SCAN, QueryCategory.AGGREGATE],
            _full_scan_expression,
            _pandas_full_scan,
        ),
        (
            "sampling_limit",
            "Sampling: LIMIT 100",
            "Summary of the first 100 lineitem rows the engine returns",
            [QueryCategory.SCAN, QueryCategory.AGGREGATE],
            _limit_expression,
            _pandas_limit,
        ),
        (
            "sampling_random_filter",
            "Sampling: random row filter",
            "Summary of lineitem rows kept by an independent 1% random draw per row",
            [QueryCategory.FILTER, QueryCategory.AGGREGATE],
            _polars_filter_expression,
            _pandas_filter,
        ),
        (
            "sampling_bernoulli",
            "Sampling: Bernoulli row sample",
            "Summary of a 1% Bernoulli sample where every lineitem row is kept independently",
            [QueryCategory.FILTER, QueryCategory.AGGREGATE],
            _polars_filter_expression,
            _pandas_filter,
        ),
        (
            "sampling_random_topn",
            "Sampling: random top-N",
            "Summary of 100 lineitem rows with the smallest random draw",
            [QueryCategory.SORT, QueryCategory.AGGREGATE],
            _polars_top_expression,
            _pandas_top,
        ),
        (
            "sampling_topn",
            "Sampling comparison: ordered top-N",
            "Summary of the 100 lineitem rows with the lowest order key and line number; not a random sample",
            [QueryCategory.SORT, QueryCategory.AGGREGATE],
            _ordered_expression,
            _pandas_ordered,
        ),
    )
    return [
        DataFrameQuery(
            query_id=query_id,
            query_name=name,
            description=description,
            categories=categories,
            sql_equivalent=SAMPLING_QUERIES[query_id],
            expression_impl=_named(expression, query_id, "expression"),
            pandas_impl=_named(pandas, query_id, "pandas"),
        )
        for query_id, name, description, categories, expression, pandas in specs
    ]
