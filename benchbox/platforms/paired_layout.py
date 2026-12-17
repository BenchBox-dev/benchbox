from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

_TABLE = "lineitem"
_PROBE_COLUMNS = (
    "l_quantity",
    "l_discount",
    "l_tax",
    "l_partkey",
    "l_suppkey",
    "l_shipdate",
    "l_shipmode",
    "l_shipinstruct",
)
_WORD = re.compile(r"[a-z_][a-z0-9_]*")
_PG_EXTERNAL = {"f"}
_PG_NATIVE = {"r", "p"}
_NOTE = "layout is physical metadata only; elimination and scan avoidance require separate plan evidence"


def _result(engine: str, status: str, **fields: Any) -> dict[str, Any]:
    return {"engine": engine, "table": _TABLE, "status": status, **fields}


def _probe_columns(names: Iterable[Any]) -> list[str]:
    found = {word for name in names if name for word in _WORD.findall(str(name).lower())}
    return [column for column in _PROBE_COLUMNS if column in found]


def _assemble(
    engine: str,
    storage: str,
    columns: Mapping[str, bool | None],
    constraints: Mapping[str, int | None],
    indexes: list[list[Any]],
    access_method: str | None = None,
    foreign_wrapper: str | None = None,
) -> dict[str, Any]:
    nullability = {name: columns.get(name) for name in _PROBE_COLUMNS if name in columns}
    indexed = _probe_columns(column for index in indexes for column in index)
    scan_hints: list[str] = []
    logical_hints: list[str] = []
    if indexed:
        scan_hints.append("index_on_probe_column")
    if storage == "external_parquet":
        scan_hints.append("parquet_row_group_statistics")
    if access_method and access_method != "heap":
        scan_hints.append("non_heap_access_method")
    if any(value is False for value in nullability.values()):
        logical_hints.append("not_null_declared")
    if any(constraints.get(kind) for kind in ("primary_key", "unique", "foreign_key")):
        logical_hints.append("key_constraint_declared")
    if constraints.get("check"):
        logical_hints.append("check_constraint_declared")
    fields: dict[str, Any] = {
        "storage": storage,
        "columns": {name: {"nullable": value} for name, value in nullability.items()},
        "constraints": constraints,
        "indexes": {"count": len(indexes), "probe_columns": indexed},
        "scan_pruning_hints": scan_hints,
        "logical_elimination_hints": logical_hints,
        "credit": "none",
        "note": _NOTE,
    }
    if access_method:
        fields["access_method"] = access_method
    if foreign_wrapper:
        fields["foreign_wrapper"] = foreign_wrapper
    return _result(engine, "observed", **fields)


def _observe_duckdb(connection: Any) -> dict[str, Any]:
    scope = "table_catalog = current_database() AND table_schema = current_schema()"
    table = connection.execute(
        f"SELECT 1 FROM information_schema.tables WHERE table_name = '{_TABLE}' AND {scope}"
    ).fetchone()
    if table is None:
        return _result("duckdb", "absent")
    view = connection.execute(
        "SELECT lower(sql) FROM duckdb_views() "
        f"WHERE view_name = '{_TABLE}' AND database_name = current_database() "
        "AND schema_name = current_schema() AND NOT internal"
    ).fetchone()
    if view is None:
        storage = "native_table"
    else:
        sql = view[0] or ""
        storage = "external_parquet" if "read_parquet" in sql or "parquet_scan" in sql else "view"
    nullable = {
        str(name).lower(): flag == "YES"
        for name, flag in connection.execute(
            f"SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = '{_TABLE}' AND {scope}"
        ).fetchall()
    }
    counts = {"primary_key": 0, "unique": 0, "foreign_key": 0, "check": 0}
    kinds = {"PRIMARY KEY": "primary_key", "UNIQUE": "unique", "FOREIGN KEY": "foreign_key", "CHECK": "check"}
    for (kind,) in connection.execute(
        "SELECT constraint_type FROM duckdb_constraints() "
        f"WHERE table_name = '{_TABLE}' AND database_name = current_database() AND schema_name = current_schema()"
    ).fetchall():
        if kind in kinds:
            counts[kinds[kind]] += 1
    indexes = [
        [expressions]
        for (expressions,) in connection.execute(
            "SELECT CAST(expressions AS VARCHAR) FROM duckdb_indexes() "
            f"WHERE table_name = '{_TABLE}' AND database_name = current_database() "
            "AND schema_name = current_schema()"
        ).fetchall()
    ]
    return _assemble(
        "duckdb", storage, nullable if storage == "native_table" else dict.fromkeys(nullable), counts, indexes
    )


def _observe_sqlite(connection: Any) -> dict[str, Any]:
    cursor = connection.cursor()
    try:
        cursor.execute(f"SELECT type, sql FROM sqlite_master WHERE name = '{_TABLE}' AND type IN ('table', 'view')")
        row = cursor.fetchone()
        if row is None:
            return _result("sqlite", "absent")
        kind, sql = row
        if kind == "view":
            storage = "view"
        elif (sql or "").lstrip().lower().startswith("create virtual"):
            storage = "virtual_table"
        else:
            storage = "native_table"
        cursor.execute(f"PRAGMA table_info({_TABLE})")
        info = cursor.fetchall()
        native = storage == "native_table"
        nullable = {str(r[1]).lower(): (not r[3]) if native else None for r in info}
        counts: dict[str, int | None] = {
            "primary_key": int(any(r[5] for r in info)) if native else 0,
            "unique": 0,
            "foreign_key": 0,
            "check": None,
        }
        indexes: list[list[Any]] = []
        if native:
            cursor.execute(f"PRAGMA foreign_key_list({_TABLE})")
            counts["foreign_key"] = len({r[0] for r in cursor.fetchall()})
            cursor.execute(f"PRAGMA index_list({_TABLE})")
            for index in cursor.fetchall():
                name, unique, origin = index[1], index[2], index[3]
                if origin == "u" and unique:
                    counts["unique"] = (counts["unique"] or 0) + 1
                if origin == "pk":
                    continue
                cursor.execute("SELECT name FROM pragma_index_info(?)", (name,))
                indexes.append([r[0] for r in cursor.fetchall()])
        return _assemble("sqlite", storage, nullable, counts, indexes)
    finally:
        cursor.close()


def _observe_postgres(connection: Any) -> dict[str, Any]:
    cursor = connection.cursor()
    try:
        cursor.execute(
            "SELECT c.oid::bigint, c.relkind, COALESCE(am.amname, '') FROM pg_class c "
            f"LEFT JOIN pg_am am ON am.oid = c.relam WHERE c.oid = to_regclass('{_TABLE}')"
        )
        row = cursor.fetchone()
        if row is None:
            return _result("postgres", "absent")
        oid, relkind, access_method = int(row[0]), row[1], row[2]
        wrapper = None
        if relkind in _PG_NATIVE:
            storage = "native_table"
        elif relkind in _PG_EXTERNAL:
            cursor.execute(
                "SELECT w.fdwname FROM pg_foreign_table ft JOIN pg_foreign_server s ON s.oid = ft.ftserver "
                f"JOIN pg_foreign_data_wrapper w ON w.oid = s.srvfdw WHERE ft.ftrelid = {oid}"
            )
            found = cursor.fetchone()
            wrapper = str(found[0]) if found else None
            storage = "external_parquet" if wrapper and "parquet" in wrapper.lower() else "external_other"
        elif relkind == "m":
            storage = "materialized_view"
        else:
            storage = "view"
        native = storage == "native_table"
        cursor.execute(
            f"SELECT attname, attnotnull FROM pg_attribute WHERE attrelid = {oid} AND attnum > 0 AND NOT attisdropped"
        )
        nullable = {str(name).lower(): (not notnull) if native else None for name, notnull in cursor.fetchall()}
        counts = {"primary_key": 0, "unique": 0, "foreign_key": 0, "check": 0}
        kinds = {"p": "primary_key", "u": "unique", "f": "foreign_key", "c": "check"}
        cursor.execute(f"SELECT contype FROM pg_constraint WHERE conrelid = {oid}")
        for (kind,) in cursor.fetchall():
            if kind in kinds:
                counts[kinds[kind]] += 1
        cursor.execute(
            "SELECT i.indexrelid::bigint, a.attname FROM pg_index i "
            "LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey) "
            f"WHERE i.indrelid = {oid} AND i.indisvalid"
        )
        grouped: dict[int, list[Any]] = {}
        for index_id, column in cursor.fetchall():
            grouped.setdefault(int(index_id), []).append(column)
        return _assemble(
            "postgres",
            storage,
            nullable,
            counts,
            list(grouped.values()),
            access_method or None,
            wrapper,
        )
    finally:
        cursor.close()


_OBSERVERS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "duckdb": _observe_duckdb,
    "sqlite": _observe_sqlite,
    "postgres": _observe_postgres,
}


def observe_layout(engine: str, connection: Any) -> dict[str, Any]:
    observer = _OBSERVERS.get(engine)
    if observer is None:
        return _result(engine, "unsupported", credit="none", note=_NOTE)
    try:
        if engine == "postgres":
            with connection.transaction():
                return observer(connection)
        return observer(connection)
    except Exception as error:
        return _result(engine, "unavailable", error_type=type(error).__name__, credit="none", note=_NOTE)
