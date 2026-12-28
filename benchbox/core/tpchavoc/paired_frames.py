from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from benchbox.core.read_primitives.simplification import Probe
from benchbox.core.tpch.dataframe_queries import get_tpch_parameters
from benchbox.core.tpchavoc.dataframe_queries import q06, q19
from benchbox.core.tpchavoc.revenue import Q19_BRANCHES, dashboard_bounds


def _bounds(ctx: Any, *, params: dict[str, Any], challenge: bool, expression: bool) -> Any:
    table = ctx.get_table("lineitem")
    if expression:
        mask = q06._q6_expr_predicate(ctx, params)
        if challenge:
            start, end, quantity = dashboard_bounds(params)
            mask &= (
                (ctx.col("l_shipdate") >= ctx.lit(start))
                & (ctx.col("l_shipdate") < ctx.lit(end))
                & (ctx.col("l_quantity") < ctx.lit(quantity))
            )
        return q06._q6_expr_sum(table.filter(mask), ctx)
    mask = q06._q6_pandas_predicate(table, params)
    if challenge:
        start, end, quantity = dashboard_bounds(params)
        mask &= (table["l_shipdate"] >= start) & (table["l_shipdate"] < end) & (table["l_quantity"] < quantity)
    return q06._q6_pandas_sum(table[mask])


def _shipping(ctx: Any, *, params: dict[str, Any], challenge: bool, expression: bool) -> Any:
    table, part = ctx.get_table("lineitem"), ctx.get_table("part")
    if expression:
        joined = table.join(part, left_on="l_partkey", right_on="p_partkey")
        common = q19._q19_expr_common(ctx.col, ctx.lit)
        branches = [q19._q19_expr_branch(ctx.col, ctx.lit, params, spec) for spec in Q19_BRANCHES]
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
    query, run = {"havoc_q6_canonical": (6, _bounds), "havoc_q19_factored": (19, _shipping)}[reference]
    return partial(
        run, params=get_tpch_parameters(query), challenge=bool(probe.reference_id), expression=family == "expression"
    )
