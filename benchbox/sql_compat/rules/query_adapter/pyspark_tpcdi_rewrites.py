from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_SHADOW_SWAP,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import staged_columns, table_column_types

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="pyspark",
    dialect="spark",
    admitted=True,
    largest_scale_passed=5,
    engine_package="pyspark",
    qualified_version="4.2.0",
    companion_packages={"delta-spark": "4.5.0"},
    strategies={
        "ingest": "spark_csv_reader",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("range_windows_to_self_join", {"dialect": "spark"}),
        ("deduplicate_output_aliases", {}),
        ("try_cast_empty_to_null", {"dialect": "spark"}),
        ("temporary_table_to_table", {"dialect": "trino"}),
        ("cast_time_to_text", {}),
        ("cast_concat_operands_to_text", {}),
        ("update_to_rebuild", {"columns": table_column_types()}),
        ("strptime_to_ntz_parse", {"dialect": "spark"}),
        ("insert_cte_inside_query", {"dialect": "spark"}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
    type_map={"TIME": "STRING", "TIMESTAMP": "TIMESTAMP_NTZ"},
    table_format="delta",
)
