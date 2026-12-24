from __future__ import annotations

import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, unwrap
from benchbox.platforms.mysql_wire_tpcdi import sql_literal

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PLATFORM = "firebolt"
_UPLOAD_TIMEOUT_S = 1800
_PYFORMAT_PARAMETER = re.compile(r"%\((\w+)\)s")
_COLUMN_TYPES = {"SMALLINT": "INTEGER", "TIME": "TEXT", "VARCHAR": "TEXT"}


class FireboltTPCDIHooks(DatabaseAPIHooks):
    platform = PLATFORM
    text_type = "TEXT"

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter.open_session(adapter.database)

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        cursor = unwrap(connection).cursor()
        if parameters:
            sql = _PYFORMAT_PARAMETER.sub(lambda match: sql_literal(parameters[match[1]]), sql)
        cursor.execute(sql)
        return cursor

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        columns = [(name.lower(), _column_type(sql_type)) for name, sql_type in spec.columns]
        filename = [(FILENAME_COLUMN, self.text_type)] if spec.filename else []
        self.create_staging_table(connection, relation, [*columns, *filename])
        aliases = ", ".join(f"c{position}" for position in range(len(columns)))
        options = [
            "URL => 'upload://source'",
            f"HEADER => {'TRUE' if spec.header else 'FALSE'}",
            f"DELIMITER => {sql_literal(spec.delimiter)}",
        ]
        if spec.quote:
            options.append(f"QUOTE => {sql_literal(spec.quote)}")
        if spec.null_string is not None:
            options.append(f"NULL_STRING => {sql_literal(spec.null_string)}")
        casts = [f"CAST(c{position} AS {column_type})" for position, (_, column_type) in enumerate(columns)]
        for path in paths:
            tagged = [*casts, sql_literal(path)] if spec.filename else casts
            self._upload(
                f"INSERT INTO {relation} SELECT {', '.join(tagged)} "
                f"FROM READ_CSV({', '.join(options)}) AS source({aliases})",
                Path(path),
            )

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        import pyarrow.parquet as parquet

        self.create_staging_table(connection, relation, [(name, self.text_type) for name in table.column_names])
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "source.parquet"
            parquet.write_table(table, path)
            self._upload(f"INSERT INTO {relation} SELECT * FROM READ_PARQUET('upload://source')", path)

    def _upload(self, sql: str, path: Path) -> None:
        import requests

        adapter: Any = self._adapter
        with path.open("rb") as handle:
            response = requests.post(
                adapter.url,
                params={"database": adapter.database},
                files={"sql": (None, sql), "source": (path.name, handle)},
                timeout=_UPLOAD_TIMEOUT_S,
            )
        if response.status_code != 200:
            raise RuntimeError(f"Firebolt upload failed with {response.status_code}: {response.text[:1000]} in {sql}")


def _column_type(sql_type: str) -> str:
    return _COLUMN_TYPES.get(sql_type.upper(), sql_type.upper())
