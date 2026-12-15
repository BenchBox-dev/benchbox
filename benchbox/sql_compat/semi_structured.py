from __future__ import annotations

from benchbox._vendor.sqlglot import exp
from benchbox.utils.dialect_utils import translate_sql_query


def translate_variant_query(engine: str, query: str, file_count: int) -> str:
    projection = (
        "SELECT variant_get(data, '$.kind', 'STRING') AS kind, "
        "variant_get(data, '$.user_id', 'BIGINT') AS user_id, "
        "variant_get(data, '$.time_us', 'BIGINT') AS time_us FROM event_file_{}"
    )
    inputs = " UNION ALL ".join(projection.format(index) for index in range(file_count))
    statement = f"WITH events AS ({inputs}) {query}"
    return translate_sql_query(
        statement,
        engine,
        source_dialect="duckdb",
        strict=True,
        rewrites=[("variant_integer_division", {})] if engine == "datafusion" else None,
    )


def variant_integer_division(expression: exp.Expression, *, copy: bool = True) -> exp.Expression:
    return expression.transform(_datafusion_integer_division, copy=copy)


def _datafusion_integer_division(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.IntDiv):
        return exp.Div(this=node.this, expression=node.expression, typed=True)
    return node
