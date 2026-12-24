from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN
from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks, sql_literal

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

_TEXT_TYPE = "VARCHAR(8192)"


class SingleStoreTPCDIHooks(MySqlWireTPCDIHooks):
    platform = "singlestore"
    text_type = _TEXT_TYPE
    column_types = {"VARCHAR": _TEXT_TYPE, "TIME": "VARCHAR(16)", "TIMESTAMP": "DATETIME(6)"}

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter._wrap_database_connection(adapter._connect_database())

    def staging_suffix(self, columns: Sequence[str]) -> str:
        return ""

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        names = [name.lower() for name, _ in spec.columns]
        marker = sql_literal(spec.null_string or "")
        variables = ", ".join(f"@{name}" for name in names)
        assignments = [f"{self.quoted(name)} = NULLIF(@{name}, {marker})" for name in names]
        if spec.filename:
            assignments.append(f"{self.quoted(FILENAME_COLUMN)} = {sql_literal(path)}")
        enclosed = f" OPTIONALLY ENCLOSED BY {sql_literal(spec.quote)}" if spec.quote else ""
        header = " IGNORE 1 LINES" if spec.header else ""
        self.execute(
            connection,
            f"LOAD DATA LOCAL INFILE {sql_literal(path)} INTO TABLE {relation} "
            f"FIELDS TERMINATED BY {sql_literal(spec.delimiter)}{enclosed} ESCAPED BY '' "
            f"LINES TERMINATED BY '\\n'{header} ({variables}) SET {', '.join(assignments)}",
        )
