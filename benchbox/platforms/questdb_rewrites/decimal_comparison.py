from __future__ import annotations

from functools import cache

from benchbox.platforms.questdb_rewrites import QUESTDB_DIALECT, exp
from benchbox.platforms.questdb_rewrites.count_distinct_decimal import _decimal_columns
from benchbox.utils.dialect_utils import apply_rewrite, sql_query_scopes

ORDER = 303

_DECIMAL_TYPES = (
    exp.DataType.Type.DECIMAL,
    exp.DataType.Type.DECIMAL32,
    exp.DataType.Type.DECIMAL64,
    exp.DataType.Type.DECIMAL128,
    exp.DataType.Type.DECIMAL256,
)
_FLOATING_TYPES = (exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)
_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div)


@cache
def _money_columns() -> frozenset[str]:
    from benchbox.core.tpch.schema import TABLES, DataType

    return _decimal_columns() | frozenset(
        column.name for table in TABLES for column in table.columns if column.data_type is DataType.DECIMAL
    )


def _is_floating(node: exp.Expr) -> bool:
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return node.args["to"].this in _FLOATING_TYPES
    return not isinstance(node, _COMPARISONS) and any(_is_floating(value) for value in _value_arms(node))


def _is_decimal(node: exp.Expr) -> bool:
    if isinstance(node, exp.Column):
        return bool(node.meta.get("questdb_decimal")) or node.name.lower() in _money_columns()
    if isinstance(node, (exp.Case, exp.If)):
        return any(_is_decimal(value) for value in _value_arms(node)) and not _is_floating(node)
    if isinstance(node, exp.Subquery):
        projections = node.this.selects
        return len(projections) == 1 and _is_decimal(projections[0])
    if isinstance(node, (exp.Window, exp.Alias, exp.Filter, exp.IgnoreNulls, exp.RespectNulls)):
        return _is_decimal(node.this)
    if isinstance(node, (exp.Coalesce, exp.Greatest, exp.Least)):
        return _is_decimal(node.this) or any(_is_decimal(value) for value in node.expressions)
    if isinstance(node, (exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue)):
        return _is_decimal(node.this)
    if isinstance(node, (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Abs, exp.Neg, exp.Round)):
        return _is_decimal(node.this)
    if isinstance(node, exp.Paren):
        return _is_decimal(node.this)
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return node.args["to"].this in _DECIMAL_TYPES
    if isinstance(node, exp.Nullif):
        return _is_decimal(node.this)
    if isinstance(node, _ARITHMETIC):
        left, right = node.this, node.expression
        if isinstance(node, (exp.Mul, exp.Div)):
            return (_is_decimal(left) or _is_decimal(right)) and not _is_floating(node)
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


def _value_arms(node: exp.Expr):
    if isinstance(node, exp.Case):
        for branch in node.args["ifs"]:
            yield branch.args["true"]
        if node.args.get("default") is not None:
            yield node.args["default"]
    elif isinstance(node, exp.If):
        yield node.args["true"]
        if node.args.get("false") is not None:
            yield node.args["false"]
    elif isinstance(node, (exp.Coalesce, exp.Least, exp.Greatest, exp.In)):
        yield node.this
        yield from node.expressions
    elif isinstance(node, (exp.Lag, exp.Lead)):
        yield node.this
        if node.args.get("default") is not None:
            yield node.args["default"]
    elif isinstance(node, _ARITHMETIC + _COMPARISONS + (exp.Nullif,)):
        yield node.this
        yield node.expression
    elif isinstance(node, (exp.Paren, exp.Neg, exp.Abs, exp.Alias)):
        yield node.this


def _exact_value(node: exp.Expr) -> None:
    if isinstance(node, exp.Literal):
        if _fractional_literal(node) is not None:
            node.replace(exp.Literal.number(f"{node.this}m"))
    elif not isinstance(node, _COMPARISONS):
        for value in _value_arms(node):
            _exact_value(value)


def _rewrite(node: exp.Expr) -> exp.Expr:
    if isinstance(
        node,
        _ARITHMETIC
        + _COMPARISONS
        + (exp.Case, exp.If, exp.Coalesce, exp.Least, exp.Greatest, exp.In, exp.Nullif, exp.Lag, exp.Lead),
    ):
        values = tuple(_value_arms(node))
        if any(_is_decimal(value) for value in values) and not any(_is_floating(value) for value in values):
            for value in values:
                _exact_value(value)
    return node


@cache
def _staging_types() -> dict[str, dict[str, str]]:
    from benchbox.core.transaction_primitives.schema import STAGING_TABLES as transactions
    from benchbox.core.write_primitives.schema import STAGING_TABLES as writes

    return {
        name.lower(): {column["name"].lower(): column["type"] for column in table["columns"]}
        for name, table in (transactions | writes).items()
    }


@cache
def _staging_columns() -> dict[str, tuple[str, ...]]:
    return {
        name: tuple(column if kind.startswith("DECIMAL") else "" for column, kind in types.items())
        for name, types in _staging_types().items()
    }


def _rewrite_insert(insert: exp.Insert) -> None:
    target = insert.this
    table = target.this if isinstance(target, exp.Schema) else target
    columns = _staging_columns().get(table.name.lower())
    if isinstance(target, exp.Schema):
        decimal_names = columns or _money_columns()
        columns = tuple(name.name.lower() in decimal_names for name in target.expressions)
    if not columns:
        return
    source = insert.expression
    rows = source.expressions if isinstance(source, exp.Values) else [source]
    for row in rows:
        for decimal, value in zip(columns, row.expressions):
            if decimal:
                _exact_value(value)


def transform(expression: exp.Expr) -> exp.Expr:
    if not expression.find(exp.AggFunc, exp.Anonymous, exp.Div, exp.In) and not any(
        _fractional_literal(literal) is not None for literal in expression.find_all(exp.Literal)
    ):
        return expression
    if isinstance(expression, exp.Insert):
        _rewrite_insert(expression)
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
                if item.alias_or_name and _is_decimal(item)
            }
    expression = expression.transform(_rewrite)
    decimal_columns = {column.name for column in expression.find_all(exp.Column) if _is_decimal(column)}
    for name, args in (
        ("questdb_decimal_assignments", {"columns": _staging_types()}),
        ("questdb_decimal_in_filters", {"decimal_columns": decimal_columns}),
        ("questdb_decimal_division", {"is_decimal": _is_decimal}),
        ("questdb_decimal_aggregates", {"is_decimal": _is_decimal}),
    ):
        expression = apply_rewrite(name, expression, QUESTDB_DIALECT, copy=False, **args)
    return expression
