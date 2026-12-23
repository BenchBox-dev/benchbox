from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN
from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks, sql_literal
from benchbox.platforms.starrocks.stream_load import file_chunks

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

_CREATE_AS = re.compile(r"\A(\s*CREATE (?:TEMPORARY )?TABLE [\w`.]+) AS\s", re.IGNORECASE)


class DorisTPCDIHooks(MySqlWireTPCDIHooks):
    platform = "doris"
    skip_header_header = "skip_lines"

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter._wrap_database_connection(adapter._connect_database())

    def _run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None) -> Any:
        sql = _CREATE_AS.sub(rf'\1 PROPERTIES ("replication_num" = "{self.replication_num}") AS ', sql, count=1)
        return super()._run(raw, sql, parameters)

    def swap_statement(self, table: str, clone: str) -> str:
        return f"ALTER TABLE {table} REPLACE WITH TABLE {clone}"

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        adapter: Any = self._adapter
        scheme = "https" if adapter.use_tls else "http"
        url = f"{scheme}://{adapter.host}:{adapter.http_port}/api/{adapter.database}/{relation}/_stream_load"
        response = adapter._stream_load_put(url, b"".join(file_chunks(Path(path))), dict(headers))
        adapter._handle_stream_load_response(response, context=f"TPC-DI Stream Load into {relation}")

    def stream_headers(self, spec: IngestSpec, path: str) -> dict[str, str]:
        names = [name.lower() for name, _ in spec.columns]
        if spec.filename:
            names.append(f"{FILENAME_COLUMN}={sql_literal(path)}")
        return {**super().stream_headers(spec, path), "columns": ",".join(names), "empty_field_as_null": "true"}
