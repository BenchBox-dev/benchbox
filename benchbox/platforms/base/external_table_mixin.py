from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from benchbox.platforms.base.external_objects import (
    EXTERNAL_TABLE,
    KEEP,
    TABLE,
    VIEW,
    ExternalDefinition,
    ExternalObjectGuardMixin,
    ddl_clauses,
)
from benchbox.utils.clock import elapsed_seconds, mono_time

_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
_TABLE_CLAUSES = (
    r"\bexternal_location\s*=\s*'(?P<location>[^']*)'"
    r"|(?P<parquet>\bformat\s*=\s*'PARQUET')"
    r"|(?P<partitioned>\bpartitioned_by\s*=)"
)
_UNMAPPABLE_TYPE_RE = re.compile(r"ARRAY|VARIANT|STRUCT|VECTOR|\bMAP\b|\[", re.IGNORECASE)


def map_external_column_type(column_type: str, *, text: str = "VARCHAR", double: str = "DOUBLE") -> str:
    normalized = str(column_type).strip().upper()
    if not normalized:
        return text
    if normalized.startswith(("DECIMAL", "NUMERIC", "VARCHAR", "CHAR", "TIMESTAMP")):
        return normalized
    if "BIGINT" in normalized:
        return "BIGINT"
    if "SMALLINT" in normalized:
        return "SMALLINT"
    if "INT" in normalized:
        return "INTEGER"
    if "DOUBLE" in normalized:
        return double
    if "REAL" in normalized or "FLOAT" in normalized:
        return "REAL"
    if "DATE" in normalized:
        return "DATE"
    if "BOOLEAN" in normalized or normalized == "BOOL":
        return "BOOLEAN"
    return text


def external_columns(benchmark: Any, table_name: str, platform: str) -> list[tuple[str, str]]:
    if not hasattr(benchmark, "get_schema"):
        raise ValueError(
            f"Benchmark schema metadata unavailable for '{table_name}'. "
            f"{platform} external mode requires benchmark.get_schema()."
        )

    schema = benchmark.get_schema() or {}
    unsupported = (
        f"{platform} external mode is not supported for this benchmark: it cannot read the schema of "
        f"table '{table_name}'. Use native mode."
    )
    if not isinstance(schema, dict):
        raise ValueError(unsupported)
    table_schema = schema.get(table_name) or schema.get(table_name.lower()) or schema.get(table_name.upper())
    if not table_schema:
        raise ValueError(f"No schema definition found for table '{table_name}'.")
    if not isinstance(table_schema, dict):
        raise ValueError(unsupported)
    if not table_schema.get("columns"):
        raise ValueError(f"No columns found in schema definition for table '{table_name}'.")

    from benchbox.utils.format_converters.base import SchemaError, normalize_schema_columns

    try:
        columns = normalize_schema_columns(table_schema)
    except SchemaError as e:
        raise ValueError(f"{unsupported} ({e})") from e

    resolved = []
    for column in columns:
        column_name = str(column["name"]).strip().lower()
        column_type = str(column["type"])
        if not column_name:
            raise ValueError(f"Column with empty name found in schema for table '{table_name}'.")
        if not _IDENTIFIER_RE.match(column_name):
            raise ValueError(
                f"Column name '{column_name}' in table '{table_name}' is not a valid SQL "
                f"identifier (must match {_IDENTIFIER_RE.pattern}). Quote or rename the column."
            )
        if _UNMAPPABLE_TYPE_RE.search(column_type):
            raise ValueError(
                f"{platform} external mode is not supported for this benchmark: column '{column_name}' in "
                f"table '{table_name}' has type {column_type}, which has no safe external type. Use native mode."
            )
        resolved.append((column_name, column_type))
    return resolved


class HiveExternalTableMixin(ExternalObjectGuardMixin):
    external_tables_read_load_source = False

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return {name: kind for name, (kind, _) in self._hive_relations(connection, names).items()}

    def _existing_hive_externals(self, connection: Any, names: set[str]) -> dict[str, ExternalDefinition]:
        relations = self._hive_relations(connection, names)
        self.refuse_real_tables(name for name, (kind, _) in relations.items() if kind == TABLE)
        self.refuse_views(name for name, (kind, _) in relations.items() if kind == VIEW)
        external = {name: location for name, (kind, location) in relations.items() if kind == EXTERNAL_TABLE}
        clauses: dict[str, dict[str, tuple[str, int]]] = {}
        columns: dict[str, list[tuple[str, str]]] = {}
        if external:
            with self.catalog_lookup(external):
                clauses = self._table_clauses(connection, external)
                schema = getattr(self, "schema", "").replace("'", "''")
                cursor = connection.cursor()
                try:
                    cursor.execute(
                        f"SELECT table_name, column_name, data_type FROM {getattr(self, 'catalog', '')}"
                        f".information_schema.columns WHERE table_schema = lower('{schema}') "
                        "ORDER BY table_name, ordinal_position"
                    )
                    for table_name, column_name, column_type in cursor.fetchall():
                        columns.setdefault(table_name.lower(), []).append((column_name, column_type))
                finally:
                    cursor.close()
        return {
            name: ExternalDefinition(
                location,
                "parquet" if "parquet" in clauses[name] else "",
                tuple(columns.get(name, ())),
                "partitioned" if "partitioned" in clauses[name] else "",
            )
            for name, location in external.items()
        }

    def _table_clauses(self, connection: Any, names: Iterable[str]) -> dict[str, dict[str, tuple[str, int]]]:
        catalog = getattr(self, "catalog", "")
        schema = getattr(self, "schema", "")
        cursor = connection.cursor()
        try:
            found = {}
            for name in names:
                cursor.execute(f"SHOW CREATE TABLE {catalog}.{schema}.{name}")
                found[name] = ddl_clauses(_TABLE_CLAUSES, "\n".join(str(row[0]) for row in cursor.fetchall()))
            return found
        finally:
            cursor.close()

    def _hive_relations(self, connection: Any, names: set[str]) -> dict[str, tuple[str, str]]:
        catalog = getattr(self, "catalog", "")
        schema = getattr(self, "schema", "")
        with self.catalog_lookup(names):
            cursor = connection.cursor()
            try:
                escaped_schema = schema.replace("'", "''")
                cursor.execute(
                    f"SELECT table_name, table_type FROM {catalog}.information_schema.tables "
                    f"WHERE table_schema = lower('{escaped_schema}')"
                )
                present = [(name, table_type) for name, table_type in cursor.fetchall() if name.lower() in names]
                relations: dict[str, tuple[str, str]] = {}
                for name, table_type in present:
                    if table_type == "VIEW":
                        relations[name.lower()] = (VIEW, "")
                        continue
                    cursor.execute(f"SHOW CREATE TABLE {catalog}.{schema}.{name}")
                    ddl = "\n".join(str(row[0]) for row in cursor.fetchall())
                    location = ddl_clauses(_TABLE_CLAUSES, ddl).get("location")
                    relations[name.lower()] = (EXTERNAL_TABLE, location[0]) if location else (TABLE, "")
                return relations
            finally:
                cursor.close()

    def validate_external_table_requirements(self) -> None:
        if not getattr(self, "staging_root", None):
            platform = getattr(self, "platform_name", type(self).__name__)
            raise ValueError(
                f"{platform} external mode requires --platform-option staging_root=<cloud-uri> "
                "(for example s3://bucket/path or gs://bucket/path)."
            )

    _map_external_column_type = staticmethod(map_external_column_type)

    def _build_external_column_definitions(self, benchmark: Any, table_name: str) -> str:
        platform = getattr(self, "platform_name", type(self).__name__)
        return ", ".join(
            f"{name} {self._map_external_column_type(column_type)}"
            for name, column_type in external_columns(benchmark, table_name, platform)
        )

    def _build_external_location(self, table_name: str) -> str:
        staging_root = getattr(self, "staging_root", None)
        assert staging_root is not None
        escaped = staging_root.rstrip("/").replace("'", "''")
        return f"{escaped}/{table_name.lower()}/"

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        self.validate_external_table_requirements()

        target_catalog = getattr(self, "catalog", "")
        target_schema = getattr(self, "schema", "")
        validate_id = getattr(self, "_validate_identifier", None)
        if callable(validate_id):
            if not validate_id(target_catalog) or not validate_id(target_schema):
                raise ValueError(f"Invalid catalog or schema for external mode: {target_catalog}.{target_schema}")

        start_time = mono_time()
        table_stats: dict[str, int] = {}
        cursor = connection.cursor()

        try:
            resolve_fn = self._resolve_data_files
            data_files = resolve_fn(benchmark, data_dir)
            self.record_external_format("parquet")
            existing = self._existing_hive_externals(connection, {name.lower() for name in data_files})
            platform = getattr(self, "platform_name", type(self).__name__)
            requested = {
                name.lower(): ExternalDefinition(
                    self._build_external_location(name.lower()),
                    "parquet",
                    tuple(
                        (column, self._map_external_column_type(column_type))
                        for column, column_type in external_columns(benchmark, name.lower(), platform)
                    ),
                )
                for name in data_files
                if name.lower() in existing
            }
            actions = self.plan_external_tables(requested, existing, benchmark="")
            definitions: dict[str, tuple[str, str]] = {}
            for table_name in data_files:
                table_name_lower = table_name.lower()
                if callable(validate_id) and not validate_id(table_name_lower):
                    raise ValueError(f"Invalid table identifier for external mode: {table_name}")

                definitions[table_name_lower] = (
                    self._build_external_location(table_name_lower),
                    self._build_external_column_definitions(benchmark, table_name_lower),
                )

            for table_name_lower, (location, column_defs) in definitions.items():
                qualified_table = f"{target_catalog}.{target_schema}.{table_name_lower}"
                if actions.get(table_name_lower) != KEEP:
                    cursor.execute(
                        f"""
                        CREATE TABLE {qualified_table} ({column_defs})
                        WITH (
                            external_location = '{location}',
                            format = 'PARQUET'
                        )
                        """
                    )
                cursor.execute(f"SELECT COUNT(*) FROM {qualified_table}")
                result = cursor.fetchone()
                table_stats[table_name_lower] = int(result[0]) if result else 0

        finally:
            cursor.close()

        total_time = elapsed_seconds(start_time)
        return table_stats, total_time, None
