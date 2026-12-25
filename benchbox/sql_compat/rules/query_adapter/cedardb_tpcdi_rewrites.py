from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import staged_columns

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="cedardb",
    dialect="postgres",
    admitted=True,
    largest_scale_passed=3,
    engine_package="psycopg",
    qualified_version="v2026-12-02",
    server_engine=True,
    companion_packages={"psycopg": "3.3.3", "psycopg-binary": "3.3.3"},
    strategies={
        "ingest": "copy_from_stdin",
        "xml": XML_CLIENT,
        "apply": APPLY_TRANSACTION,
        "boolean": "boolean",
    },
    etl_rewrites=(
        (
            "year_range_frames_to_numeric_key",
            {"columns": {"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}},
        ),
        ("ignore_nulls_to_running_group_max", {"dialect": "postgres"}),
        ("try_cast_to_pattern_check", {}),
        ("regexp_extract_to_regexp_match", {}),
        ("strftime_to_date_parts", {"dialect": "postgres"}),
        ("to_timestamp_text_to_cast", {"dialect": "postgres"}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("create_or_replace_table_to_drop_create", {}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "cast_message_data_to_bigint",
        "type_union_null_batch_column",
    ),
)
