from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_INSERT_OVERWRITE,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import staged_columns, table_column_types

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="starrocks",
    dialect="starrocks",
    admitted=True,
    largest_scale_passed=3,
    engine_package="pymysql",
    qualified_version="4.1.8",
    server_engine=True,
    companion_packages={"pymysql": "1.1.2"},
    strategies={
        "ingest": "stream_load",
        "xml": XML_CLIENT,
        "apply": APPLY_INSERT_OVERWRITE,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("alias_derived_tables", {}),
        ("range_windows_to_self_join", {}),
        ("filtered_aggregates_to_conditional", {"dialect": "starrocks"}),
        ("drop_window_nulls_ordering", {"dialect": "starrocks"}),
        ("try_cast_to_cast", {"dialect": "starrocks"}),
        ("cast_time_to_text", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("update_alias_removal", {"dialect": "starrocks"}),
        ("update_to_rebuild", {"columns": table_column_types()}),
        ("create_or_replace_table_to_drop_create", {"dialect": "starrocks"}),
    ),
    validation_rewrites=(("alias_derived_tables", {}),),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
    type_map={"TIME": "VARCHAR(16)"},
)
