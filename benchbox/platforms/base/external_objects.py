from __future__ import annotations

from collections.abc import Iterable
from typing import Any

TABLE = "table"
VIEW = "view"
EXTERNAL_TABLE = "external table"


def duckdb_relation_kinds(connection: Any, names: set[str]) -> dict[str, str]:
    rows = connection.execute(
        "SELECT lower(table_name), table_type FROM information_schema.tables "
        "WHERE table_catalog = current_database() AND table_schema = current_schema()"
    ).fetchall()
    return {name: VIEW if table_type == "VIEW" else TABLE for name, table_type in rows if name in names}


class ExternalObjectGuardMixin:
    external_format: str | None
    requested_table_format: str | None

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return {}

    def refuse_to_replace_real_tables(self, connection: Any, table_names: Iterable[str]) -> None:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)

    def refuse_real_tables(self, table_names: Iterable[str]) -> None:
        real = sorted(table_names)
        if real:
            raise RuntimeError(
                f"External mode will not replace the existing table(s) {', '.join(real)}: replacing a "
                "table can delete its data. Use another database or schema, or drop them yourself."
            )

    def refuse_foreign_external_tables(self, locations: Iterable[tuple[str, str]], root: str) -> None:
        prefix = f"{root.rstrip('/')}/"
        foreign = sorted({name for name, location in locations if not f"{location.rstrip('/')}/".startswith(prefix)})
        if foreign:
            raise RuntimeError(
                f"External mode will not replace the external table(s) {', '.join(foreign)}: they do not point "
                f"under {prefix}, so BenchBox did not create them. Use another database or schema, or drop them "
                "yourself."
            )

    def record_external_format(self, found: str) -> None:
        requested = getattr(self, "requested_table_format", None)
        if requested and requested != found:
            raise ValueError(
                f"--table-format {requested} was requested, but the external source files are {found}. "
                f"Use --table-format {found}, or omit it."
            )
        self.external_format = getattr(self, "external_format", None) or found
