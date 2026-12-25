from __future__ import annotations

import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, unwrap
from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks, bind_named_parameters, sql_literal

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PLATFORM = "databend"
_UNUSED_QUOTE = "`"
_TESTED_VERSION = "1.2.925-patch-16"
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-patch-(\d+))?")


class _Rows(list):
    def fetchone(self) -> Any:
        return self[0] if self else None

    def fetchall(self) -> list[Any]:
        return list(self)


class DatabendTPCDIHooks(DatabaseAPIHooks):
    platform = PLATFORM
    clone_table = MySqlWireTPCDIHooks.clone_table
    publish = MySqlWireTPCDIHooks.publish
    visibility_session = MySqlWireTPCDIHooks.visibility_session
    execute = MySqlWireTPCDIHooks.execute

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._visibility_lock = Lock()

    def prepare_session(self, connection: Any) -> None:
        from benchbox.core.run_service import RunRefusedError

        found = str(self.execute(connection, "SELECT version()").fetchone()[0])
        if _release(found) < _release(_TESTED_VERSION):
            raise RunRefusedError(
                f"TPC-DI on Databend needs server version {_TESTED_VERSION} or newer; found {found}. "
                "Older servers silently drop matching rows from some joins (runtime join filter). "
                "Start the tested server with docker/databend/docker-compose.yml."
            )

    def swap_statement(self, table: str, clone: str) -> str:
        return f"ALTER TABLE {table} SWAP WITH {clone}"

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter.open_session()

    def _run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None) -> Any:
        bound = bind_named_parameters(sql, parameters) if parameters else sql
        return _Rows(row.values() for row in raw.query_iter(bound))

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        columns = [(name.lower(), _column_type(sql_type)) for name, sql_type in spec.columns]
        filename = [(FILENAME_COLUMN, self.text_type)] if spec.filename else []
        self.create_staging_table(connection, relation, [*columns, *filename])
        options = {
            "type": "CSV",
            "field_delimiter": spec.delimiter,
            "record_delimiter": "\n",
            "skip_header": str(int(spec.header)),
            "empty_field_as": "null",
            "error_on_column_count_mismatch": "false",
        }
        options["quote"] = spec.quote or _UNUSED_QUOTE
        if spec.null_string is not None:
            options["null_display"] = spec.null_string
        for path in paths:
            target = relation
            if spec.filename:
                target = f"{relation}_file"
                self.create_staging_table(connection, target, columns)
            unwrap(connection).load_file(f"INSERT INTO {target} VALUES", path, method="stage", format_options=options)
            if spec.filename:
                self.execute(connection, f"INSERT INTO {relation} SELECT *, {sql_literal(path)} FROM {target}")
                self.drop_table(connection, target)

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        import pyarrow.parquet as parquet

        self.create_staging_table(connection, relation, [(name, self.text_type) for name in table.column_names])
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "source.parquet"
            parquet.write_table(table, path)
            unwrap(connection).load_file(
                f"INSERT INTO {relation} VALUES", str(path), method="stage", format_options={"type": "PARQUET"}
            )


def _release(version: str) -> tuple[int, ...]:
    match = _VERSION.search(version)
    return tuple(int(part or 0) for part in match.groups()) if match else ()


def _column_type(sql_type: str) -> str:
    return "VARCHAR" if sql_type.upper() == "TIME" else sql_type.upper()
