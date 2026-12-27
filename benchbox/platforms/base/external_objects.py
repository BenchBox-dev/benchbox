from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from functools import cache
from typing import Any, NamedTuple

from benchbox.platforms.base.dataset_upload import UploadTarget, is_upload_location, read_manifest

logger = logging.getLogger(__name__)

TABLE = "table"
VIEW = "view"
EXTERNAL_TABLE = "external table"


def duckdb_relation_kinds(connection: Any, names: set[str]) -> dict[str, str]:
    rows = connection.execute(
        "SELECT lower(table_name), table_type FROM information_schema.tables "
        "WHERE table_catalog = current_database() AND table_schema = current_schema()"
    ).fetchall()
    return {name: VIEW if table_type == "VIEW" else TABLE for name, table_type in rows if name in names}


CREATE = "create"
KEEP = "keep"
REPLACE = "replace"
REFUSE = "refuse"

_TYPE_ALIASES = {
    "int": "integer",
    "int4": "integer",
    "int8": "bigint",
    "int2": "smallint",
    "string": "varchar",
    "text": "varchar",
    "character varying": "varchar",
    "character": "char",
    "bpchar": "char",
    "numeric": "decimal",
    "float": "double",
    "float8": "double",
    "double precision": "double",
    "float4": "real",
    "bool": "boolean",
    "bit": "boolean",
    "datetime": "timestamp",
    "datetime2": "timestamp",
    "timestamp without time zone": "timestamp",
    "timestamp_ntz": "timestamp",
}


def comparable_type(column_type: str) -> str:
    text = " ".join(str(column_type).lower().split())
    base, _, parameters = text.partition("(")
    base = _TYPE_ALIASES.get(base.strip(), base.strip())
    if base not in ("varchar", "char", "decimal") or not parameters:
        return base
    return f"{base}({re.sub(r'[^0-9,]', '', parameters)})"


class ExternalDefinition(NamedTuple):
    location: str
    file_format: str = ""
    columns: tuple[tuple[str, str], ...] = ()
    source: str = ""

    def matches(self, requested: ExternalDefinition) -> bool:
        return (
            self.location.rstrip("/") == requested.location.rstrip("/")
            and self.file_format.lower() == requested.file_format.lower()
            and self.source == requested.source
            and _columns_match(self.columns, requested.columns)
        )


def _columns_match(existing: tuple[tuple[str, str], ...], requested: tuple[tuple[str, str], ...]) -> bool:
    found = {name.lower(): comparable_type(column_type) for name, column_type in existing}
    if any(column_type for _, column_type in requested) and len(existing) != len(requested):
        return False
    return all(
        name.lower() in found and (not column_type or found[name.lower()] == comparable_type(column_type))
        for name, column_type in requested
    )


def external_action(
    requested: ExternalDefinition,
    existing: ExternalDefinition | None,
    owner: str | None,
    benchmark: str,
) -> str:
    if existing is None:
        return CREATE
    if existing.matches(requested):
        return KEEP
    if owner is not None and owner == benchmark:
        return REPLACE
    return REFUSE


class UploadManifests:
    def __init__(self, connect: Callable[[], UploadTarget], root: str) -> None:
        self._connect = cache(connect)
        self.root = f"{root.rstrip('/')}/"
        self._manifests: dict[str, dict[str, Any] | None] = {}

    def read(self, table: str, location: str) -> dict[str, Any] | None:
        manifests = [self._read_one(table, part) for part in location.split("\n")]
        if any(manifest is None for manifest in manifests):
            return None
        if len({manifest.get("benchmark") for manifest in manifests}) != 1:
            return None
        return manifests[0]

    def _read_one(self, table: str, location: str) -> dict[str, Any] | None:
        if not is_upload_location(location, self.root, table):
            return None
        fingerprint = location.removeprefix(self.root).partition("/")[0]
        if fingerprint not in self._manifests:
            try:
                target = self._connect()
                stored = target.list_stored_files(fingerprint)
                self._manifests[fingerprint] = read_manifest(target, stored, fingerprint)[0]
            except Exception as error:
                logger.warning(f"Cannot read the BenchBox manifest in {self.root}{fingerprint}: {error}")
                self._manifests[fingerprint] = None
        manifest = self._manifests[fingerprint]
        if manifest is None or table.lower() not in {name.lower() for name in manifest["tables"]}:
            return None
        return manifest


class ExternalObjectGuardMixin:
    external_format: str | None
    external_refusal_error: type[Exception] = RuntimeError
    requested_table_format: str | None

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return {}

    def refuse_to_replace_real_tables(self, connection: Any, table_names: Iterable[str]) -> None:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)

    def refuse_to_replace_tables_or_views(self, connection: Any, table_names: Iterable[str]) -> None:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)
        self.refuse_views(name for name, kind in kinds.items() if kind == VIEW)

    def refuse_real_tables(self, table_names: Iterable[str]) -> None:
        real = sorted(table_names)
        if real:
            raise RuntimeError(
                f"External mode will not replace the existing table(s) {', '.join(real)}: replacing a "
                "table can delete its data. Use another database or schema, or drop them yourself."
            )

    def refuse_views(self, names: Iterable[str]) -> None:
        views = sorted(names)
        if views:
            raise RuntimeError(
                f"External mode will not replace the existing view(s) {', '.join(views)}. "
                "Use another database or schema, or drop them yourself."
            )

    def plan_external_tables(
        self,
        requested: Mapping[str, ExternalDefinition],
        existing: Mapping[str, ExternalDefinition],
        *,
        benchmark: str,
        manifests: UploadManifests | None = None,
        marks: Mapping[str, str] | None = None,
        advice: str = "",
    ) -> dict[str, str]:
        actions = {}
        for table, definition in requested.items():
            current = existing.get(table)
            owner = None
            if current is not None and not current.matches(definition):
                if marks is not None and table in marks:
                    owner = marks[table]
                elif manifests is not None:
                    owner = (manifests.read(table, current.location) or {}).get("benchmark")
            actions[table] = external_action(definition, current, owner, benchmark)
        self.refuse_replacing((table for table, action in actions.items() if action == REFUSE), advice=advice)
        return actions

    def refuse_replacing(self, names: Iterable[str], kind: str = EXTERNAL_TABLE, advice: str = "") -> None:
        self.refuse_foreign_objects(
            names, f"what this run would create, and BenchBox cannot show it made them for this benchmark{advice}", kind
        )

    def refuse_foreign_objects(self, names: Iterable[str], expected: str, kind: str = EXTERNAL_TABLE) -> None:
        foreign = sorted(set(names))
        if foreign:
            raise self.external_refusal_error(
                f"External mode will not replace the {kind}(s) {', '.join(foreign)}: they differ from "
                f"{expected}. Nothing was changed for them. Use another database or schema, or drop them yourself."
            )

    def record_external_format(self, found: str) -> None:
        requested = getattr(self, "requested_table_format", None)
        if requested and requested != found:
            raise ValueError(
                f"--table-format {requested} was requested, but the external source files are {found}. "
                f"Use --table-format {found}, or omit it."
            )
        recorded = getattr(self, "external_format", None) or found
        self.external_format = found if recorded == found else "mixed"
