from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_SHADOW_SWAP,
    UNSAFE_REBUILD_REFUSAL,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import staged_columns, table_column_types

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="presto",
    dialect="presto",
    admitted=False,
    update_refusal=UNSAFE_REBUILD_REFUSAL,
    atomic_table_replacement=False,
    engine_package="presto-python-client",
    qualified_version="",
    strategies={
        "ingest": "insert_values",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("range_windows_to_self_join", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("temporary_table_to_table", {"dialect": "presto"}),
        ("create_or_replace_table_to_drop_create", {"dialect": "presto"}),
        ("insert_select_cast_to_target", {"columns": table_column_types(), "dialect": "presto"}),
    ),
    appendix_modifications=("flag_comparisons_to_boolean",),
    reporting_modifications=("insert_select_cast_to_target_presto",),
    ddl_options={"strip_not_null": True},
)
