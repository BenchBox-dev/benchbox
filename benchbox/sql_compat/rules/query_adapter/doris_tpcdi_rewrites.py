from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_SHADOW_SWAP,
    UNSAFE_REBUILD_REFUSAL,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import staged_columns

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="doris",
    dialect="doris",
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
        ("range_windows_to_self_join", {}),
        ("ignore_nulls_to_running_group_max", {"dialect": "doris"}),
        ("filtered_aggregates_to_conditional", {"dialect": "doris"}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("update_alias_removal", {"dialect": "doris"}),
        ("create_or_replace_table_to_drop_create", {"dialect": "doris"}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
    type_map={"TIME": "VARCHAR(16)"},
)
