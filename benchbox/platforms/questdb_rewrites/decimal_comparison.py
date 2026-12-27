from __future__ import annotations

from functools import cache

from benchbox.platforms.questdb_rewrites import exp
from benchbox.platforms.questdb_rewrites.count_distinct_decimal import _decimal_columns
from benchbox.utils.dialect_utils import sql_query_scopes

ORDER = 303

_DECIMAL_TYPES = (
    exp.DataType.Type.DECIMAL,
    exp.DataType.Type.DECIMAL32,
    exp.DataType.Type.DECIMAL64,
    exp.DataType.Type.DECIMAL128,
    exp.DataType.Type.DECIMAL256,
)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)
_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div)


@cache
def _money_columns() -> frozenset[str]:
    from benchbox.core.tpch.schema import TABLES, DataType

    return _decimal_columns() | frozenset(
        column.name for table in TABLES for column in table.columns if column.data_type is DataType.DECIMAL
    )


def _is_decimal(node: exp.Expr) -> bool:
    if isinstance(node, exp.Column):
        return bool(node.meta.get("questdb_decimal")) or node.name.lower() in _money_columns()
    if isinstance(node, exp.Case):
        return any(_is_decimal(branch.args["true"]) for branch in node.args["ifs"]) or _is_decimal(
            node.args.get("default")
        )
    if isinstance(node, (exp.Sum, exp.Avg, exp.Min, exp.Max)):
        return _is_decimal(node.this)
    if isinstance(node, exp.Paren):
        return _is_decimal(node.this)
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return node.args["to"].this in _DECIMAL_TYPES
    if isinstance(node, exp.Nullif):
        return _is_decimal(node.this)
    if isinstance(node, _ARITHMETIC):
        left, right = node.this, node.expression
        if isinstance(node, exp.Mul):
            return _is_decimal(left) or _is_decimal(right)
        return (_is_decimal(left) and (isinstance(right, exp.Literal) or _is_decimal(right))) or (
            isinstance(left, exp.Literal) and _is_decimal(right)
        )
    return False


def _fractional_literal(node: exp.Expr) -> exp.Literal | None:
    if isinstance(node, exp.Neg):
        return _fractional_literal(node.this)
    if isinstance(node, exp.Literal) and not node.is_string and "." in node.this and not node.this.endswith("m"):
        return node
    return None


def _to_decimal_literal(node: exp.Expr) -> exp.Expr:
    if isinstance(node, exp.Neg):
        return exp.Neg(this=_to_decimal_literal(node.this))
    return exp.Literal.number(f"{node.this}m")


def _rewrite(node: exp.Expr) -> exp.Expr:
    if not isinstance(node, _COMPARISONS + _ARITHMETIC):
        return node
    left, right = node.this, node.expression
    if _is_decimal(left) and _fractional_literal(right) is not None:
        node.set("expression", _to_decimal_literal(right))
    elif _is_decimal(right) and _fractional_literal(left) is not None:
        node.set("this", _to_decimal_literal(left))
    return node


def transform(expression: exp.Expr) -> exp.Expr:
    if not any(_fractional_literal(literal) is not None for literal in expression.find_all(exp.Literal)):
        return expression
    if expression.find(exp.CTE, exp.Subquery):
        outputs = {}
        for scope in sql_query_scopes(expression):
            sources = {name.lower(): outputs.get(source, set()) for name, source in scope.sources.items()}
            for column in scope.columns:
                name = column.name.lower()
                if column.table:
                    decimal = name in sources.get(column.table.lower(), ())
                else:
                    decimal = any(name in columns for columns in sources.values())
                if decimal:
                    column.meta["questdb_decimal"] = True
            outputs[scope] = {
                item.alias_or_name.lower()
                for item in scope.expression.selects
                if item.alias_or_name and _is_decimal(item.this if isinstance(item, exp.Alias) else item)
            }
    return expression.transform(_rewrite)
