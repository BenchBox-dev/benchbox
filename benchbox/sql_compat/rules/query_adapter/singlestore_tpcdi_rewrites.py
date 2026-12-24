from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import staged_columns

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="singlestore",
    dialect="singlestore",
    admitted=False,
    engine_package="singlestoredb",
    qualified_version="",
    server_engine=True,
    strategies={
        "ingest": "load_data_local",
        "xml": XML_CLIENT,
        "apply": APPLY_TRANSACTION,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("range_windows_to_self_join", {}),
        ("ignore_nulls_to_running_group_max", {"dialect": "postgres"}),
        ("regexp_extract_to_regexp_match", {}),
        ("cast_time_to_text", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("create_or_replace_table_to_drop_create", {}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
    type_map={"TIME": "VARCHAR(16)", "VARCHAR": "VARCHAR(8192)"},
)
