from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks
from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks
from benchbox.platforms.starrocks.stream_load import file_chunks

_CREATE_AS = re.compile(r"\A(\s*CREATE (?:TEMPORARY )?TABLE [\w`.]+) AS\s", re.IGNORECASE)


class DorisTPCDIHooks(MySqlWireTPCDIHooks):
    platform = "doris"
    skip_header_header = "skip_lines"

    swaps_by_rename = False
    copy_file = DatabaseAPIHooks.copy_file

    def value_literal(self, value: str | None, sql_type: str) -> str:
        literal = super().value_literal(value, sql_type)
        return literal.replace(" AS TIMESTAMP)", " AS DATETIME(6))") if sql_type.upper() == "TIMESTAMP" else literal

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        replicated = _CREATE_AS.sub(rf'\1 PROPERTIES ("replication_num" = "{self.replication_num}") AS ', sql, count=1)
        return super().run(raw, replicated, parameters)

    def swap_statements(self, table: str, clone: str) -> list[str]:
        return [f"ALTER TABLE {table} REPLACE WITH TABLE {clone}"]

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        adapter = self._adapter
        scheme = "https" if adapter.use_tls else "http"
        url = f"{scheme}://{adapter.host}:{adapter.http_port}/api/{adapter.database}/{relation}/_stream_load"
        response = adapter._stream_load_put(url, b"".join(file_chunks(Path(path))), dict(headers))
        adapter._handle_stream_load_response(response, context=f"TPC-DI Stream Load into {relation}")
