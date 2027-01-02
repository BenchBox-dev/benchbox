from __future__ import annotations

import re
from typing import Any, Callable

from benchbox.core.connection import DatabaseConnection
from benchbox.core.tpch.schema import get_create_all_tables_sql as get_tpch_ddl, get_table as get_tpch_table
from benchbox.utils.sql_identifier import duckdb_identifier_matches


def summarize_validation_failures(validation_results: list[dict[str, Any]]) -> str:
    parts = []
    for vr in validation_results:
        if vr.get("skipped") or vr.get("passed", True):
            continue
        parts.append(f"{vr.get('query_id', '?')} ({vr.get('actual_rows', '?')} rows)")
    if not parts:
        return "validation failed"
    return "validation failed: " + ", ".join(parts)


def quote_identifier(identifier: str) -> str:
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", identifier):
        raise ValueError(
            f"Invalid SQL identifier: {identifier}. "
            "Only alphanumeric and underscore allowed, must start with letter or underscore."
        )

    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


UPPERCASE_IDENTIFIER_DIALECTS = frozenset({"snowflake", "bigquery"})


def quote_identifier_for_dialect(identifier: str, dialect: str | None) -> str:
    normalized = (dialect or "standard").lower()
    if normalized == "bigquery":
        quote_identifier(identifier)
        return f"`{identifier.upper()}`"
    if normalized in ("databricks", "doris", "singlestore", "spark", "starrocks"):
        quote_identifier(identifier)
        escaped = identifier.replace("`", "``")
        return f"`{escaped}`"
    if normalized in UPPERCASE_IDENTIFIER_DIALECTS:
        return quote_identifier(identifier.upper())
    return quote_identifier(identifier)


_REPLACE_IN_PLACE_DIALECTS = frozenset({"databricks"})


def replaces_tables_in_place(dialect: str | None) -> bool:
    return (dialect or "").lower() in _REPLACE_IN_PLACE_DIALECTS


def replace_table_sql(create_sql: str) -> str:
    head, sep, rest = create_sql.partition("CREATE TABLE")
    if not sep or "IF NOT EXISTS" in rest.split("(", 1)[0].upper():
        raise ValueError("replace_table_sql expects a plain CREATE TABLE statement")
    return f"{head}CREATE OR REPLACE TABLE{rest}"


def failed_platform_error(cursor: Any) -> str | None:
    platform_result = getattr(cursor, "platform_result", None)
    if isinstance(platform_result, dict) and platform_result.get("status") == "FAILED":
        return str(platform_result.get("error", "unknown error"))
    if isinstance(cursor, dict) and cursor.get("status") == "FAILED":
        return str(cursor.get("error", "unknown error"))
    return None


def fetch_count_probe(connection: DatabaseConnection, sql: str) -> int:
    cursor = connection.execute(sql)
    if (probe_error := failed_platform_error(cursor)) is not None:
        raise RuntimeError(f"Count probe failed: {probe_error}")
    row = cursor.fetchone()
    return row[0] if row else 0


_CATALOG_PROBE_DIALECTS = frozenset({"postgres", "postgresql"})
_MISSING_TABLE_PHRASES = (
    "does not exist",
    "doesn't exist",
    "no such table",
    "unknown table",
    "unknown_table",
    "not found",
    "cannot be found",
    "table_or_view_not_found",
    "invalid object name",
)


def probe_table(connection: DatabaseConnection, table_name: str, dialect: str | None = None) -> bool:
    quoted_table = quote_identifier_for_dialect(table_name, dialect)
    has_to_regclass = (dialect or "").lower() in _CATALOG_PROBE_DIALECTS and getattr(
        getattr(connection, "platform_adapter", None), "has_to_regclass", True
    )
    by_catalog = has_to_regclass
    if has_to_regclass:
        probe = (
            "SELECT n.nspname = current_schema() FROM pg_catalog.pg_class AS c "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
            f"WHERE c.oid = to_regclass('{quoted_table}')"
        )
    elif (dialect or "").lower() in {"duckdb", "ducklake"}:
        by_catalog = True
        literal = f"'{table_name}'"
        probe = (
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            f"WHERE (table_catalog = 'temp' OR ({duckdb_identifier_matches('table_catalog', 'current_database()')} "
            f"AND {duckdb_identifier_matches('table_schema', 'current_schema()')})) "
            f"AND {duckdb_identifier_matches('table_name', literal)})"
        )
    else:
        no_rows = "WHERE 1 = 0" if (dialect or "").lower() == "tsql" else "LIMIT 0"
        probe = f"SELECT 1 FROM {quoted_table} {no_rows}"
    try:
        cursor = connection.execute(probe)
        if (error := failed_platform_error(cursor)) is not None:
            raise RuntimeError(error)
        if not by_catalog:
            return True
        row = cursor.fetchone()
        if has_to_regclass and row and not row[0]:
            raise RuntimeError(f"Table {table_name} resolves outside the current schema")
        return bool(row and row[0])
    except Exception as exc:
        message = str(exc).partition(" | Query:")[0].lower()
        if table_name.lower() in message and any(phrase in message for phrase in _MISSING_TABLE_PHRASES):
            return False
        raise


def table_exists(
    connection: DatabaseConnection,
    table_name: str,
    log_verbose: Callable[[str], None],
    dialect: str | None = None,
) -> bool:
    try:
        return probe_table(connection, table_name, dialect)
    except Exception as exc:
        log_verbose(f"Unexpected error checking table '{table_name}': {type(exc).__name__}: {exc}")
        return False


def build_tpch_staging_tables_sql(
    *,
    dialect: str,
    tuning_config: Any,
    staging_heading: str,
    get_staging_tables_sql: Callable[[str], str],
) -> str:
    enable_primary_keys = False
    enable_foreign_keys = False

    if tuning_config is not None:
        pk_config = getattr(tuning_config, "primary_keys", None)
        fk_config = getattr(tuning_config, "foreign_keys", None)
        enable_primary_keys = getattr(pk_config, "enabled", False)
        enable_foreign_keys = getattr(fk_config, "enabled", False)

    tpch_ddl = get_tpch_ddl(
        enable_primary_keys=enable_primary_keys,
        enable_foreign_keys=enable_foreign_keys,
    )
    staging_ddl = get_staging_tables_sql(dialect)

    return f"""{tpch_ddl}

-- ============================================================
-- Generated staging load tables
-- ============================================================
-- These tables receive the generator-emitted orders_stage and
-- lineitem_stage files during the generic load phase.
-- ============================================================

{_get_generated_stage_load_tables_sql()}

-- ============================================================
-- {staging_heading}
-- ============================================================
-- These tables are created empty and populated via setup()
-- after TPC-H base data is loaded
-- ============================================================

{staging_ddl}"""


def _get_generated_stage_load_tables_sql() -> str:
    statements = []
    for source_name, stage_name in (("orders", "orders_stage"), ("lineitem", "lineitem_stage")):
        source_sql = get_tpch_table(source_name).get_create_table_sql(
            enable_primary_keys=False,
            enable_foreign_keys=False,
        )
        statements.append(source_sql.replace(f"CREATE TABLE {source_name} (", f"CREATE TABLE {stage_name} (", 1))
    return "\n\n".join(statements)
