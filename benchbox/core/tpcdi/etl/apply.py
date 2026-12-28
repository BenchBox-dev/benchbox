from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from functools import partial
from typing import Any

from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.etl.render import SOURCE_DIALECT, execute_statements, render_sql
from benchbox.core.tpcdi.hooks import TPCDIRuntime, clean_up_after
from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, SHADOW_APPLY_STRATEGIES
from benchbox.utils.dialect_utils import parse_sql_statements, sql_expressions

TRANSACTION_BEGIN = "BEGIN TRANSACTION"
TRANSACTION_COMMIT = "COMMIT"
TRANSACTION_ROLLBACK = "ROLLBACK"
SHADOW_SUFFIX = "__shadow"
RETARGET_TABLES = "retarget_tables"
LOWER_TABLE_REPLACEMENT = "create_or_replace_table_to_drop_create"


def written_tables(sql: str) -> list[str]:
    exp = sql_expressions()
    tables: list[str] = []
    for statement in parse_sql_statements(sql, SOURCE_DIALECT):
        if not isinstance(statement, (exp.Insert, exp.Update, exp.Delete, exp.Create)):
            continue
        if isinstance(statement, exp.Create) and statement.find(exp.TemporaryProperty) is not None:
            continue
        target = statement.this
        table = target.this if isinstance(target, exp.Schema) else target
        name = table.name
        if name not in tables:
            tables.append(name)
    return tables


def transaction(
    connection: Any, statements: Sequence[str], runtime: TPCDIRuntime, parameters: Mapping[str, Any]
) -> None:
    begin, commit, rollback = (
        render_sql(sql, runtime.profile)[0] for sql in (TRANSACTION_BEGIN, TRANSACTION_COMMIT, TRANSACTION_ROLLBACK)
    )
    runtime.hooks.execute(connection, begin)
    try:
        execute_statements(connection, statements, runtime, parameters)
    except BaseException:
        runtime.hooks.execute(connection, rollback)
        raise
    with step_timings.timed("publication"):
        runtime.hooks.execute(connection, commit)


def shadow_statements(sql: str, runtime: TPCDIRuntime) -> tuple[dict[str, str], list[str]]:
    targets = {table: f"{table}{SHADOW_SUFFIX}" for table in written_tables(sql)}
    rewrites = list(runtime.profile.etl_rewrites)
    names = [name for name, _ in rewrites]
    after_retargeting = (LOWER_TABLE_REPLACEMENT, "insert_cte_inside_query", "rebuild_table_keeping_definition")
    position = next((index for index, name in enumerate(names) if name in after_retargeting), len(rewrites))
    rewrites.insert(position, (RETARGET_TABLES, {"tables": targets}))
    return targets, render_sql(sql, replace(runtime.profile, etl_rewrites=tuple(rewrites)))


def shadow_swap(connection: Any, sql: str, runtime: TPCDIRuntime, parameters: Mapping[str, Any]) -> None:
    hooks = runtime.hooks
    targets, statements = shadow_statements(sql, runtime)
    clones: dict[str, str] = {}
    try:
        for table, clone in targets.items():
            clones[table] = clone
            with step_timings.timed("publication"):
                hooks.clone_table(connection, table, clone)
        execute_statements(connection, statements, runtime, parameters)
        with step_timings.timed("publication"):
            hooks.publish(connection, clones)
    except BaseException as error:
        clean_up_after(
            error, {f"drop {clone}": partial(hooks.drop_table, connection, clone) for clone in clones.values()}
        )
        raise


def run(
    connection: Any, sql: str, statements: Sequence[str], runtime: TPCDIRuntime, parameters: Mapping[str, Any]
) -> None:
    strategy = runtime.profile.strategies["apply"]
    if strategy == APPLY_TRANSACTION:
        transaction(connection, statements, runtime, parameters)
    elif strategy in SHADOW_APPLY_STRATEGIES and runtime.visibility_active:
        shadow_swap(connection, sql, runtime, parameters)
    elif strategy in SHADOW_APPLY_STRATEGIES:
        execute_statements(connection, statements, runtime, parameters)
    else:
        raise ValueError(f"unknown TPC-DI apply strategy {strategy!r}")
