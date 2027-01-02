from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import MARKET_DATE_COLUMNS, staged_columns

COMPANION_PACKAGES = {"psycopg": "3.3.3", "psycopg-binary": "3.3.3"}
STRATEGIES = {
    "ingest": "copy_from_stdin",
    "xml": XML_CLIENT,
    "apply": APPLY_TRANSACTION,
    "boolean": "boolean",
}

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="postgresql",
    dialect="postgres",
    admitted=True,
    largest_scale_passed=5,
    engine_package="psycopg",
    qualified_version="18.6",
    server_engine=True,
    companion_packages=COMPANION_PACKAGES,
    strategies=STRATEGIES,
    etl_rewrites=(
        ("year_window_extremes_to_month_joins", {"columns": MARKET_DATE_COLUMNS, "partition_null_safe": False}),
        ("arg_extremes_to_array_agg", {}),
        ("ignore_nulls_to_array_agg", {}),
        ("try_cast_to_input_check", {}),
        ("regexp_extract_to_regexp_match", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("create_or_replace_table_to_drop_create", {}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "cast_message_data_to_bigint",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries_on_equal_keys",
        "type_union_null_batch_column",
    ),
    split_audit=True,
)
