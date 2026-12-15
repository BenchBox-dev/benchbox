from __future__ import annotations

from benchbox._vendor.sqlglot import exp

_NATIVE_PARSE = {
    "snowflake": "PARSE_JSON(HEX_DECODE_STRING({hex}))",
    "postgres": "CAST(CONVERT_FROM(DECODE({hex}, 'hex'), 'UTF8') AS JSONB)",
    "redshift": "JSON_PARSE(FROM_HEX({hex}))",
    "doris": "CAST(CAST(UNHEX({hex}) AS JSON) AS VARIANT)",
    "clickhouse": "CAST(unhex({hex}) AS JSON)",
    "bigquery": "PARSE_JSON(CAST(FROM_HEX({hex}) AS STRING))",
    "databricks": "PARSE_JSON(DECODE(UNHEX({hex}), 'UTF-8'))",
    "spark": "PARSE_JSON(DECODE(UNHEX({hex}), 'UTF-8'))",
}

_STORAGE_TYPE = {"postgres": "JSONB", "redshift": "SUPER", "clickhouse": "JSON", "bigquery": "JSON"}
_DDL_SUFFIX = {
    "doris": ' DUPLICATE KEY (event_id) DISTRIBUTED BY HASH(event_id) BUCKETS 1 PROPERTIES ("replication_num" = "1")',
    "clickhouse": " ENGINE = MergeTree ORDER BY event_id",
}


def _scalar(dialect: str, data: str, field: str, *, text: bool) -> str:
    if dialect == "snowflake":
        return f"CAST({data}:{field} AS {'VARCHAR' if text else 'BIGINT'})"
    if dialect == "postgres":
        value = f"({data} ->> '{field}')"
        return value if text else f"CAST({value} AS BIGINT)"
    if dialect == "redshift":
        return f"CAST({data}.{field} AS {'VARCHAR' if text else 'BIGINT'})"
    if dialect == "doris":
        return f"CAST({data}['{field}'] AS {'STRING' if text else 'BIGINT'})"
    if dialect == "clickhouse":
        return f"CAST({data}.{field} AS Nullable({'String' if text else 'Int64'}))"
    if dialect == "bigquery":
        value = f"JSON_VALUE({data}, '$.{field}')"
        return value if text else f"CAST({value} AS INT64)"
    if dialect in {"spark", "databricks"}:
        return f"VARIANT_GET({data}, '$.{field}', '{'STRING' if text else 'BIGINT'}')"
    raise ValueError(f"No native document extraction for {dialect}")


def _epoch_hour(dialect: str, value: str) -> str:
    if dialect in {"spark", "databricks", "doris"}:
        return f"({value} DIV 3600000000)"
    if dialect == "bigquery":
        return f"DIV({value}, 3600000000)"
    if dialect == "clickhouse":
        return f"intDiv({value}, 3600000000)"
    if dialect == "snowflake":
        return f"CAST(({value} - MOD({value}, 3600000000)) / 3600000000 AS BIGINT)"
    return f"({value} / 3600000000)"


def semistructured_documents(
    expression: exp.Expression, *, dialect: str, table_format: str | None = None, copy: bool = True
) -> exp.Expression:
    if dialect not in _NATIVE_PARSE:
        raise ValueError(f"No native document rewrite for {dialect}")
    tree = expression.copy() if copy else expression
    if isinstance(tree, exp.Create):
        schema = tree.this
        document = next(column for column in schema.expressions if column.name == "data")
        document.set("kind", exp.Var(this=_STORAGE_TYPE.get(dialect, "VARIANT")))
        if dialect == "clickhouse":
            event_id = next(column for column in schema.expressions if column.name == "event_id")
            event_id.set("kind", exp.Var(this="Int64"))
            event_id.set("constraints", [])
        suffix = _DDL_SUFFIX.get(dialect, "")
        if dialect in {"databricks", "spark"}:
            if table_format == "iceberg" and dialect == "spark":
                suffix = " USING ICEBERG TBLPROPERTIES ('format-version' = '3')"
            elif table_format == "delta":
                suffix = " USING DELTA"
            else:
                raise ValueError(f"Invalid document table format for {dialect}: {table_format!r}")
        return exp.Var(this=tree.sql(dialect=dialect) + suffix)

    def replace(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Anonymous):
            if node.name.upper() == "BB_DOCUMENT_PARSE":
                literal = node.expressions[0].sql(dialect=dialect)
                return exp.Var(this=_NATIVE_PARSE[dialect].format(hex=literal))
            if node.name.upper() in {"BB_DOCUMENT_TEXT", "BB_DOCUMENT_INT", "BB_DOCUMENT_HOUR"}:
                data, path = node.expressions
                scalar = _scalar(dialect, data.sql(dialect=dialect), path.name, text=node.name == "BB_DOCUMENT_TEXT")
                if node.name == "BB_DOCUMENT_HOUR":
                    scalar = _epoch_hour(dialect, scalar)
                return exp.Var(this=scalar)
        if dialect == "clickhouse" and isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct):
            return exp.Anonymous(this="uniqExact", expressions=node.this.expressions)
        return node

    for node in reversed(list(tree.walk())):
        rewritten = replace(node)
        if rewritten is not node:
            node.replace(rewritten)
    return tree
