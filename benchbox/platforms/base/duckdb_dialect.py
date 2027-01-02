from __future__ import annotations

from typing import Any

from benchbox.platforms.base.connection_lifecycle import ConnectionLifecycleMixin
from benchbox.platforms.base.external_objects import DUCKDB_CURRENT_NAMESPACE, DUCKDB_RELATION_KINDS_SQL

_NAMESPACE_SQL = "SELECT current_database(), current_schema()"
_RELATIONS_SQL = (
    f"SELECT lower(table_name), database_name = 'temp', {DUCKDB_CURRENT_NAMESPACE} FROM ("
    "SELECT database_name, schema_name, table_name FROM duckdb_tables() "
    "UNION ALL SELECT database_name, schema_name, view_name FROM duckdb_views() WHERE NOT internal"
    ") AS relations WHERE in_search_path(database_name, schema_name)"
)


class DuckDBDialectMixin(ConnectionLifecycleMixin):
    def _dialect_rows(self, connection: Any, sql: str) -> list[Any]:
        raise NotImplementedError

    def _refuse_loads_written_elsewhere(self, connection: Any, names: set[str], existing: set[str]) -> None:
        here: set[str] = set()
        elsewhere: set[str] = set()
        temporary: set[str] = set()
        for name, is_temp, is_current in self._dialect_rows(connection, _RELATIONS_SQL):
            if name in names:
                (temporary if is_temp else here if is_current else elsewhere).add(name)
        self._refuse_elsewhere(
            temporary | (elsewhere - here),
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
