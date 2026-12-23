from __future__ import annotations

import csv
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN
from benchbox.platforms.mysql_wire_tpcdi import INSERT_BATCH_ROWS, MySqlWireTPCDIHooks, chunked, sql_literal
from benchbox.platforms.starrocks.stream_load import file_chunks

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

_CREATE_AS = re.compile(r"\A(\s*CREATE (?:TEMPORARY )?TABLE [\w`.]+) AS\s", re.IGNORECASE)
_ALIASED_KEY = re.compile(r"\(SELECT (\w+) FROM (\w+)\) AS __s\(__k\)")
_TIME_CAST = re.compile(r"CAST\(((?:\w+\.)?\w+) AS TIME\)", re.IGNORECASE)


class DorisTPCDIHooks(MySqlWireTPCDIHooks):
    platform = "doris"
    skip_header_header = "skip_lines"

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter._wrap_database_connection(adapter._connect_database())

    def _run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None) -> Any:
        sql = _CREATE_AS.sub(rf'\1 PROPERTIES ("replication_num" = "{self.replication_num}") AS ', sql, count=1)
        sql = _ALIASED_KEY.sub(r"(SELECT \1 AS __k FROM \2) AS __s", sql)
        return super()._run(raw, _TIME_CAST.sub(r"DATE_FORMAT(\1, '%H:%i:%s')", sql), parameters)

    def swap_statement(self, table: str, clone: str) -> str:
        return f"ALTER TABLE {table} REPLACE WITH TABLE {clone}"

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        adapter: Any = self._adapter
        scheme = "https" if adapter.use_tls else "http"
        url = f"{scheme}://{adapter.host}:{adapter.http_port}/api/{adapter.database}/{relation}/_stream_load"
        response = adapter._stream_load_put(url, b"".join(file_chunks(Path(path))), dict(headers))
        adapter._handle_stream_load_response(response, context=f"TPC-DI Stream Load into {relation}")

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        names = [name.lower() for name, _ in spec.columns]
        if spec.filename:
            names.append(FILENAME_COLUMN)
        columns = ", ".join(self.quoted(name) for name in names)
        tag = [sql_literal(path)] if spec.filename else []
        null = spec.null_string or ""
        with open(path, newline="", encoding="utf-8") as stream:
            rows = csv.reader(
                stream,
                delimiter=spec.delimiter,
                quotechar=spec.quote or None,
                quoting=csv.QUOTE_MINIMAL if spec.quote else csv.QUOTE_NONE,
            )
            if spec.header:
                next(rows)
            for chunk in chunked(rows, INSERT_BATCH_ROWS):
                values = ", ".join(
                    "(" + ", ".join(["NULL" if field == null else sql_literal(field) for field in row] + tag) + ")"
                    for row in chunk
                )
                self.execute(connection, f"INSERT INTO {relation} ({columns}) VALUES {values}")
