from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.tpcdi.platform_profile import tpcdi_profiles
from benchbox.core.tpcdi.schema import CORE_TABLES

SYNTAX_ONLY = "syntax_only"
LOWERCASE_ALL_IDENTIFIERS = r"^.*$"


@dataclass(frozen=True)
class AuditModification:
    id: str
    rewrite: str
    description: str
    arguments: Callable[[], dict[str, Any]]
    category: str = SYNTAX_ONLY


def flag_columns() -> list[str]:
    return sorted(
        {
            column["name"]
            for table in CORE_TABLES.values()
            for column in table["columns"]
            if str(column["type"]).upper() == "BOOLEAN"
        }
    )


AUDIT_MODIFICATIONS: Mapping[str, AuditModification] = {
    modification.id: modification
    for modification in (
        AuditModification(
            id="flag_comparisons_to_boolean",
            rewrite="flag_comparisons_to_boolean",
            description="Compare BOOLEAN flag columns with true/false where the platform has no boolean = integer",
            arguments=lambda: {"columns": flag_columns()},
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
            id="distinct_batches_from_derived_table",
            rewrite="distinct_driver_to_derived_table",
            description="Select the distinct BatchIDs before evaluating a test's correlated subqueries, where the "
            "platform evaluates them for every driver row before DISTINCT",
            arguments=lambda: {"columns": ["BatchID"]},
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
            id="alias_qualified_projections",
            rewrite="alias_qualified_projections",
            description="Name every qualified column a nested SELECT projects after the column, where the platform "
            "otherwise names it with its qualifier",
            arguments=dict,
        ),
    )
}


def approved_modification_ids() -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                name
                for profile in tpcdi_profiles().values()
                if profile.admitted
                for name in profile.appendix_modifications
            }
        )
    )


def modification_rewrites(ids: Iterable[str]) -> list[tuple[str, dict[str, Any]]]:
    names = list(ids)
    unknown = sorted(set(names) - set(AUDIT_MODIFICATIONS))
    if unknown:
        raise ValueError(f"Unregistered TPC-DI audit modifications: {', '.join(unknown)}")
    return [(AUDIT_MODIFICATIONS[name].rewrite, AUDIT_MODIFICATIONS[name].arguments()) for name in names]
