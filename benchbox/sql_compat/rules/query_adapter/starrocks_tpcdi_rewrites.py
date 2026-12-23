from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_SHADOW_SWAP,
    UNSAFE_REBUILD_REFUSAL,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import staged_columns

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="starrocks",
    dialect="starrocks",
    admitted=False,
    update_refusal=UNSAFE_REBUILD_REFUSAL,
    engine_package="pymysql",
    qualified_version="",
    strategies={
        "ingest": "stream_load",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("alias_derived_tables", {}),
        ("range_windows_to_self_join", {}),
        ("drop_window_nulls_ordering", {"dialect": "starrocks"}),
        ("try_cast_to_cast", {"dialect": "starrocks"}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("update_alias_removal", {"dialect": "starrocks"}),
        ("create_or_replace_table_to_drop_create", {"dialect": "starrocks"}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
    type_map={"TIME": "VARCHAR(16)"},
)
