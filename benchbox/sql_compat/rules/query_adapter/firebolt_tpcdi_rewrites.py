from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import staged_columns

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="firebolt",
    dialect="postgres",
    admitted=True,
    engine_package="firebolt-sdk",
    qualified_version="1.19.0",
    server_engine=True,
    companion_packages={"firebolt-sdk": "1.19.0"},
    strategies={
        "ingest": "http_upload",
        "xml": XML_CLIENT,
        "apply": APPLY_TRANSACTION,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("range_windows_to_self_join", {"partition_null_safe": False}),
        ("ignore_nulls_to_running_group_max", {"dialect": "postgres"}),
        ("cast_time_to_text", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("create_or_replace_table_to_drop_create", {}),
        ("firebolt_functions", {}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "cast_message_data_to_bigint",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
        "type_union_null_batch_column",
        "firebolt_functions",
    ),
    type_map={"TIME": "TEXT", "SMALLINT": "INTEGER"},
    flag_type_map={"BOOLEAN": "BOOLEAN"},
)
