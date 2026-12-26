from __future__ import annotations

from benchbox.sql_compat.decision import FailureMode
from benchbox.sql_compat.rules._registration import register_ddl_rewrite

register_ddl_rewrite(
    platform="fabric_dw",
    rule_name="optimize_table_definition",
    transformer_id="translate_ddl:schema",
    description="Qualify CREATE TABLE names with [schema] for Fabric Warehouse through translate_ddl; "
    "DuckDB DDL output omits the schema qualifier.",
    reason="Fabric Warehouse requires schema-qualified table names in CREATE TABLE. "
    "Without the schema prefix, tables are created in the wrong schema or the "
    "statement references an unqualified name that doesn't resolve correctly.",
)

register_ddl_rewrite(
    platform="fabric_dw",
    rule_name="size_text_columns",
    transformer_id="translate_ddl:tsql_text_lengths",
    description="Give Fabric Warehouse text columns declared without a length one through translate_ddl: "
    "VARCHAR(8000), or NVARCHAR(4000) for national text.",
    reason="A T-SQL column definition without a length holds one character, so loaded text would fail or be truncated.",
    failure_mode=FailureMode.SILENT_CORRUPTION,
)
