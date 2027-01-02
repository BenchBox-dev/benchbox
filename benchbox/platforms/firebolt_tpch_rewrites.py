from __future__ import annotations

from benchbox.platforms.datafusion_tpch_rewrites import normalize_tpch_query_id
from benchbox.utils.dialect_utils import translate_sql_query

FIREBOLT_TPCH_REWRITES: dict[str, tuple[str, dict]] = {
    "8": ("decimal_division_to_double", {}),
    "16": ("not_in_subquery_to_not_exists", {"non_null_columns": ["ps_suppkey", "s_suppkey"]}),
}


def rewrite_firebolt_tpch_query(query: str, query_id: str | int | None) -> str:
    rewrite = FIREBOLT_TPCH_REWRITES.get(normalize_tpch_query_id(query_id) or "")
    if rewrite is None:
        return query
    return translate_sql_query(query, "postgres", source_dialect="postgres", identify=False, rewrites=[rewrite])
