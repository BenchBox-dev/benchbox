from __future__ import annotations

from typing import Any, Callable

from benchbox.platforms.base.connection_lifecycle import ConnectionLifecycleMixin
from benchbox.platforms.base.external_objects import DUCKDB_RELATION_KINDS_SQL

_NAMESPACE_SQL = "SELECT current_database(), current_schema()"
_NAMESPACE_AND_SEARCH_PATH_SQL = "SELECT current_database(), current_schema(), current_setting('search_path')"
_RELATIONS_SQL = (
    "SELECT database_name, schema_name, lower(table_name) FROM duckdb_tables() "
    "UNION ALL SELECT database_name, schema_name, lower(view_name) FROM duckdb_views() WHERE NOT internal"
)


def _names_written_elsewhere(query: Callable[[str], Any], names: set[str]) -> set[str]:
    current = query(_NAMESPACE_AND_SEARCH_PATH_SQL)
    if not (isinstance(current, list) and current and isinstance(current[0], tuple) and len(current[0]) == 3):
        return set()
    database, schema, search_path = current[0]
    reachable = {database} | {
        entry.split(".")[0].strip(' "') for entry in str(search_path or "").split(",") if "." in entry
    }
    here: set[str] = set()
    elsewhere: set[str] = set()
    temporary: set[str] = set()
    for holder, namespace, name in query(_RELATIONS_SQL):
        if name not in names:
            continue
        if holder == "temp":
            temporary.add(name)
        elif (holder, namespace) == (database, schema):
            here.add(name)
        elif holder in reachable:
            elsewhere.add(name)
    return temporary | (elsewhere - here)


class DuckDBDialectMixin(ConnectionLifecycleMixin):
    def _dialect_rows(self, connection: Any, sql: str) -> list[Any]:
        raise NotImplementedError

    def _refuse_loads_written_elsewhere(self, connection: Any, names: set[str], existing: set[str]) -> None:
        self._refuse_elsewhere(
            _names_written_elsewhere(lambda sql: self._dialect_rows(connection, sql), names),
            "an unqualified insert would write to a temporary or attached table, or to another schema; drop or rename "
            "that table, detach that database, or switch back to the schema BenchBox loads into",
        )


class DuckDBConnectionMixin(DuckDBDialectMixin):
    def _dialect_rows(self, connection: Any, sql: str) -> list[Any]:
        return connection.execute(sql).fetchall()

    def _creation_target(self, connection: Any) -> tuple[str, ...]:
        execute = getattr(connection, "execute", None)
        row = execute(_NAMESPACE_SQL).fetchone() if execute else None
        if isinstance(row, (tuple, list)) and len(row) == 2 and all(isinstance(value, str) for value in row):
            return tuple(row)
        return super()._creation_target(connection)

    def _get_existing_tables(self, connection: Any) -> list[str]:
        return [row[0].lower() for row in self._dialect_rows(connection, "SHOW TABLES")]


class DuckDBServerMixin(DuckDBDialectMixin):
    creation_target_sql = _NAMESPACE_SQL

    def _current_schema_relations(self, connection: Any) -> list[Any]:
        return self._dialect_rows(connection, DUCKDB_RELATION_KINDS_SQL)

    def _get_existing_tables(self, connection: Any) -> list[str]:
        return [row[0] for row in self._current_schema_relations(connection)]
