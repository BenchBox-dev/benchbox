from __future__ import annotations

from typing import Any

_UNLISTED_RELATIONS = """
SELECT n.nspname, c.relname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND left(n.nspname, 3) <> 'pg_'
  AND left(n.nspname, 12) <> '_timescaledb'
  AND n.nspname NOT IN ('information_schema', 'catalog_history')
  AND NOT (n.nspname = %s AND c.relkind IN ('r', 'p') AND EXISTS (
    SELECT 1 FROM information_schema.tables t
    WHERE t.table_schema = n.nspname AND t.table_name = c.relname
  ))
"""
_NOT_EXTENSION_OWNED = """
  AND NOT EXISTS (
    SELECT 1 FROM pg_depend d
    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
  )
"""


def unlisted_postgres_relations(connection: Any, schema: str, *, extensions: bool) -> list[str]:
    cursor = connection.cursor()
    try:
        cursor.execute(_UNLISTED_RELATIONS + (_NOT_EXTENSION_OWNED if extensions else ""), (schema,))
        return [f"{row[0]}.{row[1]}" for row in cursor.fetchall()]
    finally:
        cursor.close()
