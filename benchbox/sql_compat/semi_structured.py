from __future__ import annotations

from benchbox.utils.dialect_utils import translate_sql_query


def translate_variant_query(engine: str, query: str, file_count: int) -> str:
    inputs = " UNION ALL ".join(f"SELECT event_id, data FROM event_file_{index}" for index in range(file_count))
    statement = f"WITH events AS ({inputs}) {query}"
    return translate_sql_query(statement, engine, source_dialect="duckdb", strict=True)
