from __future__ import annotations

import operator
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from benchbox._vendor.sqlglot import exp, parse_one
from benchbox.core.dataframe.query import DataFrameQuery, QueryCategory
from benchbox.core.read_primitives.simplification import PROBES, Probe

if TYPE_CHECKING:
    from benchbox.core.dataframe.context import DataFrameContext

_ANCHOR_COLUMN = "l_orderkey"
_COMPARISONS: dict[type[exp.Expression], Callable[[Any, Any], Any]] = {
    exp.EQ: operator.eq,
    exp.NEQ: operator.ne,
    exp.GT: operator.gt,
    exp.GTE: operator.ge,
    exp.LT: operator.lt,
    exp.LTE: operator.le,
}


def _literal(node: exp.Expression) -> Any:
    if isinstance(node, exp.Null):
        return None
    if isinstance(node, exp.Neg):
        return -_literal(node.this)
    if isinstance(node, exp.Paren):
        return _literal(node.this)
    if isinstance(node, exp.Literal) and not node.is_string:
        text = str(node.this)
        return int(text) if text.lstrip("-").isdigit() else float(text)
    raise NotImplementedError(f"Unsupported simplification literal: {node.sql()}")


def _expr_value(ctx: DataFrameContext, node: exp.Expression) -> Any:
    if isinstance(node, exp.Paren):
        return _expr_value(ctx, node.this)
    if isinstance(node, exp.Column):
        return ctx.col(node.name)
    if isinstance(node, exp.Case):
        branches = node.args["ifs"]
        builder = ctx.when(_expr_condition(ctx, branches[0].this)).then(_expr_value(ctx, branches[0].args["true"]))
        for branch in branches[1:]:
            builder = builder.when(_expr_condition(ctx, branch.this)).then(_expr_value(ctx, branch.args["true"]))
        default = node.args.get("default")
        return builder.otherwise(_expr_value(ctx, default) if default is not None else ctx.lit(None))
    return ctx.lit(_literal(node))


def _expr_condition(ctx: DataFrameContext, node: exp.Expression) -> Any:
    if isinstance(node, exp.Paren):
        return _expr_condition(ctx, node.this)
    if isinstance(node, exp.And):
        return _expr_condition(ctx, node.this) & _expr_condition(ctx, node.expression)
    if isinstance(node, exp.Or):
        return _expr_condition(ctx, node.this) | _expr_condition(ctx, node.expression)
    if isinstance(node, exp.Not):
        return ~_expr_condition(ctx, node.this)
    for node_type, compare in _COMPARISONS.items():
        if isinstance(node, node_type):
            return compare(_expr_value(ctx, node.this), _expr_value(ctx, node.expression))
    if isinstance(node, exp.Between):
        value = _expr_value(ctx, node.this)
        return (value >= _expr_value(ctx, node.args["low"])) & (value <= _expr_value(ctx, node.args["high"]))
    if isinstance(node, exp.In):
        value = _expr_value(ctx, node.this)
        values = [_literal(item) for item in node.expressions]
        if None not in values:
            return value.is_in(values)
        condition = value == _expr_value(ctx, node.expressions[0])
        for item in node.expressions[1:]:
            condition = condition | (value == _expr_value(ctx, item))
        return condition
    if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        return _expr_value(ctx, node.this).is_null()
    raise NotImplementedError(f"Unsupported simplification predicate: {node.sql()}")


class _Operand(NamedTuple):
    value: Any
    valid: Any


class _Truth(NamedTuple):
    true: Any
    false: Any


class _Rows:
    def __init__(self, frame: Any) -> None:
        anchor = frame[_ANCHOR_COLUMN]
        self.frame = frame
        self.always = anchor.isnull() | anchor.notnull()
        self.never = ~self.always

    def series(self, value: Any) -> Any:
        if isinstance(value, bool):
            return self.always if value else self.never
        return value

    def both(self, left: Any, right: Any) -> Any:
        return self.series(left) & self.series(right)


def _pandas_value(rows: _Rows, node: exp.Expression) -> _Operand:
    if isinstance(node, exp.Paren):
        return _pandas_value(rows, node.this)
    if isinstance(node, exp.Column):
        series = rows.frame[node.name]
        return _Operand(series, series.notnull())
    if isinstance(node, exp.Case):
        default = node.args.get("default")
        fallback = _pandas_value(rows, default) if default is not None else _Operand(None, False)
        zero = rows.always.astype("float64") * 0.0
        value = zero + (0 if fallback.value is None else fallback.value)
        valid = rows.series(fallback.valid)
        for branch in reversed(node.args["ifs"]):
            taken = _pandas_condition(rows, branch.this).true
            result = _pandas_value(rows, branch.args["true"])
            value = value.mask(taken, zero + (0 if result.value is None else result.value))
            valid = valid.mask(taken, rows.series(result.valid))
        return _Operand(value, valid)
    constant = _literal(node)
    return _Operand(0 if constant is None else constant, constant is not None)


def _pandas_compare(rows: _Rows, compare: Callable[[Any, Any], Any], left: _Operand, right: _Operand) -> _Truth:
    known = rows.both(left.valid, right.valid)
    matched = compare(left.value, right.value)
    if isinstance(matched, bool):
        matched = rows.series(matched)
    matched = matched.fillna(False).astype(bool)
    return _Truth(matched & known, ~matched & known)


def _pandas_condition(rows: _Rows, node: exp.Expression) -> _Truth:
    if isinstance(node, exp.Paren):
        return _pandas_condition(rows, node.this)
    if isinstance(node, exp.And):
        left, right = _pandas_condition(rows, node.this), _pandas_condition(rows, node.expression)
        return _Truth(left.true & right.true, left.false | right.false)
    if isinstance(node, exp.Or):
        left, right = _pandas_condition(rows, node.this), _pandas_condition(rows, node.expression)
        return _Truth(left.true | right.true, left.false & right.false)
    if isinstance(node, exp.Not):
        inner = _pandas_condition(rows, node.this)
        return _Truth(inner.false, inner.true)
    for node_type, compare in _COMPARISONS.items():
        if isinstance(node, node_type):
            return _pandas_compare(rows, compare, _pandas_value(rows, node.this), _pandas_value(rows, node.expression))
    if isinstance(node, exp.Between):
        value = _pandas_value(rows, node.this)
        low = _pandas_compare(rows, operator.ge, value, _pandas_value(rows, node.args["low"]))
        high = _pandas_compare(rows, operator.le, value, _pandas_value(rows, node.args["high"]))
        return _Truth(low.true & high.true, low.false | high.false)
    if isinstance(node, exp.In):
        value = _pandas_value(rows, node.this)
        values = [_literal(item) for item in node.expressions]
        matched = value.value.isin(values) & value.valid
        return _Truth(matched, rows.never if None in values else ~matched & value.valid)
    if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        valid = rows.series(_pandas_value(rows, node.this).valid)
        return _Truth(~valid, valid)
    raise NotImplementedError(f"Unsupported simplification predicate: {node.sql()}")


def _make_impls(probe: Probe) -> tuple[Callable[[DataFrameContext], Any], Callable[[DataFrameContext], Any]]:
    tree = parse_one(probe.predicate)

    def expression_impl(ctx: DataFrameContext) -> Any:
        return ctx.get_table("lineitem").filter(_expr_condition(ctx, tree)).select(ctx.count().alias("matched_rows"))

    def pandas_impl(ctx: DataFrameContext) -> Any:
        table = ctx.get_table("lineitem")
        matched = table[_pandas_condition(_Rows(table), tree).true]
        return ctx.scalar_to_df({"matched_rows": len(matched)})

    expression_impl.__name__ = f"{probe.query_id}_expression_impl"
    pandas_impl.__name__ = f"{probe.query_id}_pandas_impl"
    return expression_impl, pandas_impl


def simplification_queries() -> list[DataFrameQuery]:
    queries = []
    for probe in PROBES:
        expression_impl, pandas_impl = _make_impls(probe)
        queries.append(
            DataFrameQuery(
                query_id=probe.query_id,
                query_name=f"Predicate simplification: {probe.query_id.removeprefix('optimizer_simplify_')}",
                description=f"Count of lineitem rows matching a {probe.family} predicate: {probe.predicate}",
                categories=[QueryCategory.FILTER],
                expression_impl=expression_impl,
                pandas_impl=pandas_impl,
                sql_equivalent=probe.sql,
            )
        )
    return queries
