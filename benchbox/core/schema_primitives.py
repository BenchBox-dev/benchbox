from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_CREATED_TABLE = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"`]+)", re.I)
_REFERENCED_TABLE = re.compile(r"\bREFERENCES\s+([\w.\"`]+)", re.I)


class BaseSchemaTable:
    def __init__(self, name: str, columns: list[Any]) -> None:
        self.name = name
        self.columns = columns

    def get_primary_key(self) -> list[str]:
        return [col.name for col in self.columns if col.primary_key]

    def get_foreign_keys(self) -> dict[str, tuple[str, str]]:
        return {col.name: col.foreign_key for col in self.columns if col.foreign_key is not None}

    def get_create_table_sql(
        self,
        enable_primary_keys: bool = True,
        enable_foreign_keys: bool = True,
    ) -> str:
        column_defs: list[str] = []
        pk_columns: list[str] = []
        fk_defs: list[str] = []

        for col in self.columns:
            col_def = f"{col.name} {col.get_sql_type()}"

            if not col.nullable:
                col_def += " NOT NULL"

            if col.primary_key and enable_primary_keys:
                pk_columns.append(col.name)

            if col.foreign_key and enable_foreign_keys:
                ref_table, ref_col = col.foreign_key
                fk_defs.append(f"FOREIGN KEY ({col.name}) REFERENCES {ref_table}({ref_col})")

            column_defs.append(col_def)

        if pk_columns and enable_primary_keys:
            column_defs.append(f"PRIMARY KEY ({', '.join(pk_columns)})")

        if enable_foreign_keys:
            column_defs.extend(fk_defs)

        sql = f"CREATE TABLE {self.name} (\n    "
        sql += ",\n    ".join(column_defs)
        sql += "\n);"

        return sql


def get_fk_ordered_table_names(tables: list[Any]) -> list[str]:
    names = [table.name for table in tables]
    name_set = set(names)
    deps: dict[str, set[str]] = {
        table.name: {
            ref_table
            for ref_table, _ref_col in table.get_foreign_keys().values()
            if ref_table in name_set and ref_table != table.name
        }
        for table in tables
    }
    return _stable_topological_order(names, deps)


def order_tables_by_schema_references(names: list[str], schema_sql: str) -> list[str]:
    by_bare_name = {_bare_table_name(name): name for name in names}
    deps: dict[str, set[str]] = {}
    for statement in schema_sql.split(";"):
        created = _CREATED_TABLE.search(statement)
        if created is None or (table := by_bare_name.get(_bare_table_name(created[1]))) is None:
            continue
        referenced = (by_bare_name.get(_bare_table_name(ref)) for ref in _REFERENCED_TABLE.findall(statement))
        deps[table] = {ref for ref in referenced if ref is not None and ref != table}
    return _stable_topological_order(names, deps)


def _bare_table_name(name: str) -> str:
    return name.rsplit(".", 1)[-1].strip('"`').lower()


def _is_in_cycle(name: str, deps: dict[str, set[str]], placed: set[str]) -> bool:
    pending = list(deps.get(name, set()) - placed)
    seen: set[str] = set()
    while pending:
        current = pending.pop()
        if current == name:
            return True
        if current not in seen:
            seen.add(current)
            pending.extend(deps.get(current, set()) - placed)
    return False


def _stable_topological_order(names: list[str], deps: dict[str, set[str]]) -> list[str]:
    ordered: list[str] = []
    placed: set[str] = set()
    remaining = list(names)

    while remaining:
        progressed = False
        for name in list(remaining):
            if deps.get(name, set()) <= placed:
                ordered.append(name)
                placed.add(name)
                remaining.remove(name)
                progressed = True
        if not progressed:
            name = next(name for name in remaining if _is_in_cycle(name, deps, placed))
            logger.warning("Foreign keys form a cycle through table %s; no load order satisfies all of them", name)
            ordered.append(name)
            placed.add(name)
            remaining.remove(name)

    return ordered


class _DottedForeignKeyTable:
    def __init__(self, name: str, table_spec: dict[str, Any]) -> None:
        self.name = name
        self._columns = table_spec.get("columns", [])

    def get_foreign_keys(self) -> dict[str, tuple[str, str]]:
        result: dict[str, tuple[str, str]] = {}
        for column in self._columns:
            foreign_key = column.get("foreign_key")
            if foreign_key:
                ref_table, ref_column = foreign_key.split(".", 1)
                result[column["name"]] = (ref_table, ref_column)
        return result


def get_fk_ordered_table_names_from_column_specs(tables: dict[str, dict[str, Any]]) -> list[str]:
    adapters = [_DottedForeignKeyTable(name, spec) for name, spec in tables.items()]
    return get_fk_ordered_table_names(adapters)
