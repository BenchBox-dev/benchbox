from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks
from benchbox.platforms.starrocks.stream_load import StreamLoadTarget, file_chunks, stream_load


class StarRocksTPCDIHooks(MySqlWireTPCDIHooks):
    platform = "starrocks"
    skip_header_header = "skip_header"
    column_types = {**MySqlWireTPCDIHooks.column_types, "TIMESTAMP": "DATETIME"}

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter.open_session()

    def swap_statement(self, table: str, clone: str) -> str:
        return f"ALTER TABLE {table} SWAP WITH {clone}"

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        adapter: Any = self._adapter
        target = StreamLoadTarget(adapter.host, adapter.http_port, adapter.database, adapter.username, adapter.password)

        stream_load(target, relation, dict(headers), lambda: file_chunks(Path(path)), adapter.logger)
