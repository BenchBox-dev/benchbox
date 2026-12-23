from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_SHADOW_SWAP,
    UNSAFE_REBUILD_REFUSAL,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import staged_columns, temporary_relations

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="pyspark",
    dialect="spark",
    admitted=False,
    update_refusal=UNSAFE_REBUILD_REFUSAL,
    atomic_table_replacement=False,
    engine_package="pyspark",
    qualified_version="",
    strategies={
        "ingest": "spark_csv_reader",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("range_windows_to_self_join", {}),
        ("insert_cte_inside_query", {"dialect": "spark"}),
        ("deduplicate_output_aliases", {}),
        ("try_cast_empty_to_null", {"dialect": "spark"}),
        ("drop_temporary_view", {"temporary_views": temporary_relations(), "dialect": "spark"}),
        ("create_or_replace_table_to_drop_create", {"dialect": "spark"}),
    ),
    appendix_modifications=("flag_comparisons_to_boolean",),
    type_map={"TIME": "STRING"},
)
