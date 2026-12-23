from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_SHADOW_SWAP, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import staged_columns, table_column_types

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="trino",
    dialect="trino",
    admitted=False,
    engine_package="trino",
    qualified_version="",
    strategies={
        "ingest": "insert_values",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("range_windows_to_self_join", {}),
        ("exact_decimal_quotients", {"decimal_scaled_integers": True}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("temporary_table_to_table", {"dialect": "trino"}),
        ("timestamp_text_iso_cast", {"columns": ["actionts"], "dialect": "trino"}),
        ("update_to_rebuild", {"columns": table_column_types()}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "cast_message_data_to_bigint",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
        "date_integer_arithmetic_to_interval",
        "cast_compared_dates",
    ),
    reporting_modifications=("insert_select_cast_to_target",),
)
