from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.hooks import TPCDIRuntime, default_runtime
from benchbox.core.tpcdi.platform_profile import TPCDIPlatformProfile, profile_for
from benchbox.utils.dialect_utils import (
    parse_sql_statements,
    placeholder_names,
    split_sql_statements,
    sql_expressions,
    translate_ddl,
    translate_sql_query,
)

SOURCE_DIALECT = "duckdb"


def default_profile() -> TPCDIPlatformProfile:
    profile = profile_for(SOURCE_DIALECT)
    assert profile is not None
    return profile


def render_sql(
    sql: str,
    profile: TPCDIPlatformProfile | None = None,
    *,
    before: Sequence[tuple[str, dict[str, Any]]] = (),
    after: Sequence[tuple[str, dict[str, Any]]] = (),
) -> list[str]:
    with step_timings.timed("rendering"):
        profile = profile or default_profile()
        translated = translate_sql_query(
            sql,
            profile.dialect,
            source_dialect=SOURCE_DIALECT,
            identify=False,
            strict="raise_unsupported",
            rewrites=[*before, *profile.etl_rewrites, *after],
        )
        statements = split_sql_statements(translated, profile.dialect)
        if not profile.table_format:
            return statements
        return [_name_table_format(statement, profile) for statement in statements]


def _name_table_format(statement: str, profile: TPCDIPlatformProfile) -> str:
    exp = sql_expressions()
    (parsed,) = parse_sql_statements(statement, profile.dialect)
    if not isinstance(parsed, exp.Create) or parsed.kind != "TABLE" or parsed.expression is None:
        return statement
    (named,) = translate_ddl(
        statement,
        profile.dialect,
        profile.dialect,
        identify=False,
        default_layout={"format": profile.table_format},
    )
    return named


def execute_sql(
    connection: Any,
    sql: str,
    runtime: TPCDIRuntime | None = None,
    parameters: Mapping[str, Any] | None = None,
) -> Any:
    runtime = runtime or default_runtime()
    cursor = None
    for statement in render_sql(sql, runtime.profile):
        cursor = runtime.hooks.execute(connection, statement, parameters)
    return cursor


def statement_parameters(statement: str, dialect: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    return {name: parameters[name] for name in placeholder_names(statement, dialect)}


def execute_statements(
    connection: Any, statements: Sequence[str], runtime: TPCDIRuntime, parameters: Mapping[str, Any]
) -> None:
    for statement in statements:
        runtime.hooks.execute(connection, statement, statement_parameters(statement, runtime.dialect, parameters))
