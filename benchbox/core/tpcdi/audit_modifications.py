from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.tpcdi.profile_columns import table_column_types
from benchbox.core.tpcdi.schema import CORE_TABLES

LOWERCASE_ALL_IDENTIFIERS = r"^.*$"


@dataclass(frozen=True)
class AuditModification:
    id: str
    rewrite: str
    description: str
    arguments: Callable[[], dict[str, Any]]


def _columns_of_type(sql_type: str) -> list[str]:
    return sorted(
        {
            column["name"]
            for table in CORE_TABLES.values()
            for column in table["columns"]
            if str(column["type"]).upper() == sql_type
        }
    )


AUDIT_MODIFICATIONS: Mapping[str, AuditModification] = {
    modification.id: modification
    for modification in (
        AuditModification(
            id="flag_comparisons_to_boolean",
            rewrite="flag_comparisons_to_boolean",
            description="Compare BOOLEAN flag columns with true/false where the platform has no boolean = integer",
            arguments=lambda: {"columns": _columns_of_type("BOOLEAN")},
        ),
        AuditModification(
            id="cast_compared_dates",
            rewrite="cast_compared_dates",
            description="Compare DATE columns to typed ISO date literals instead of text",
            arguments=lambda: {"columns": _columns_of_type("DATE"), "dialect": "trino"},
        ),
        AuditModification(
            id="date_integer_arithmetic_to_interval",
            rewrite="date_integer_arithmetic_to_interval",
            description="Express integer offsets from dates as day intervals",
            arguments=lambda: {"date_columns": _columns_of_type("DATE")},
        ),
        AuditModification(
            id="insert_select_cast_to_target",
            rewrite="insert_select_cast_to_target",
            description="Convert validation and visibility projections to the destination message column types",
            arguments=lambda: {"columns": table_column_types(), "dialect": "trino"},
        ),
        AuditModification(
            id="insert_select_cast_to_target_presto",
            rewrite="insert_select_cast_to_target",
            description="Convert validation and visibility projections to the destination message column types",
            arguments=lambda: {"columns": table_column_types(), "dialect": "presto"},
        ),
        AuditModification(
            id="alias_derived_tables",
            rewrite="alias_derived_tables",
            description="Name unaliased derived tables on platforms that require an alias",
            arguments=dict,
        ),
        AuditModification(
            id="cast_message_data_to_bigint",
            rewrite="cast_compared_columns",
            description="Cast DImessages.MessageData to BIGINT where it is compared with a number, as DuckDB "
            "implicitly does, on platforms with no common type for text and integers",
            arguments=lambda: {"columns": {"MessageData": "BIGINT"}},
        ),
        AuditModification(
            id="type_union_null_batch_column",
            rewrite="cast_union_null_columns",
            description="Type the NULL Batch column of the audit's UNION branches as INTEGER where the platform "
            "types an all-NULL column as text",
            arguments=lambda: {"columns": {"Batch": "INT"}},
        ),
        AuditModification(
            id="aggregate_correlated_scalar_subqueries",
            rewrite="aggregate_correlated_scalar_subqueries",
            description="Wrap correlated scalar subqueries in an aggregate where the platform requires one",
            arguments=dict,
        ),
        AuditModification(
            id="decorrelate_aggregate_scalar_subqueries",
            rewrite="decorrelate_aggregate_scalar_subqueries",
            description="Rewrite aggregate correlated scalar subqueries as joins where the platform cannot plan them",
            arguments=dict,
        ),
        AuditModification(
            id="lowercase_identifiers",
            rewrite="lowercase_identifiers",
            description="Lowercase identifiers where the platform's names are case-sensitive",
            arguments=lambda: {"patterns": [LOWERCASE_ALL_IDENTIFIERS]},
        ),
        AuditModification(
            id="statement_timestamp_microseconds",
            rewrite="clickhouse_statement_timestamp",
            description="Evaluate CURRENT_TIMESTAMP once per statement with microsecond precision where the "
            "platform's default timestamp has whole-second precision, so visibility rows within one second keep "
            "their order",
            arguments=dict,
        ),
        AuditModification(
            id="alias_qualified_projections",
            rewrite="alias_qualified_projections",
            description="Name every qualified column a nested SELECT projects after the column, where the platform "
            "otherwise names it with its qualifier",
            arguments=dict,
        ),
    )
}


def modification_rewrites(ids: Iterable[str]) -> list[tuple[str, dict[str, Any]]]:
    names = list(ids)
    unknown = sorted(set(names) - set(AUDIT_MODIFICATIONS))
    if unknown:
        raise ValueError(f"Unregistered TPC-DI audit modifications: {', '.join(unknown)}")
    return [(AUDIT_MODIFICATIONS[name].rewrite, AUDIT_MODIFICATIONS[name].arguments()) for name in names]
