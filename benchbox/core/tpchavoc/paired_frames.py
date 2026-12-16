from __future__ import annotations

from collections.abc import Callable
from datetime import date
from functools import partial
from typing import Any

from benchbox.core.read_primitives.simplification import Probe
from benchbox.core.tpch.dataframe_queries import TPCH_DEFAULT_PARAMS
from benchbox.core.tpchavoc.dataframe_queries import q06, q19


def _bounds(ctx: Any, *, challenge: bool, expression: bool) -> Any:
    table = ctx.get_table("lineitem")
    params = TPCH_DEFAULT_PARAMS[6]
    if expression:
        mask = q06._q6_expr_predicate(ctx, params)
        if challenge:
            mask &= (
                (ctx.col("l_shipdate") >= ctx.lit(date(1993, 1, 1)))
                & (ctx.col("l_shipdate") < ctx.lit(date(1996, 1, 1)))
                & (ctx.col("l_quantity") < ctx.lit(50))
            )
        return q06._q6_expr_sum(table.filter(mask), ctx)
    mask = q06._q6_pandas_predicate(table, params)
    if challenge:
        mask &= (
            (table["l_shipdate"] >= date(1993, 1, 1))
            & (table["l_shipdate"] < date(1996, 1, 1))
            & (table["l_quantity"] < 50)
        )
    return q06._q6_pandas_sum(table[mask])


def _shipping(ctx: Any, *, challenge: bool, expression: bool) -> Any:
    table, part = ctx.get_table("lineitem"), ctx.get_table("part")
    params = TPCH_DEFAULT_PARAMS[19]
    if expression:
        joined = table.join(part, left_on="l_partkey", right_on="p_partkey")
        common = q19._q19_expr_common(ctx.col, ctx.lit)
        branches = [q19._q19_expr_branch(ctx.col, ctx.lit, params, spec) for spec in q19._q19_branches()]
    else:
        joined = table.merge(part, left_on="l_partkey", right_on="p_partkey")
        common, _, branches = q19._q19_pandas_masks(joined, params)
    a, b, c = branches
    mask = ((common & a) | (common & b) | (common & c)) if challenge else common & (a | b | c)
    if expression:
        return joined.filter(mask).select(q19._q19_expr_revenue(ctx.col, ctx.lit)).sum()
    return q19._q19_pandas_sum(joined[mask])


def frame_impl(probe: Probe, family: str) -> Callable[[Any], Any]:
    reference = probe.reference_id or probe.query_id
    run = {"havoc_q6_canonical": _bounds, "havoc_q19_factored": _shipping}[reference]
    return partial(run, challenge=bool(probe.reference_id), expression=family == "expression")
