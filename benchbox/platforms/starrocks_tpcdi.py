from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks
from benchbox.platforms.starrocks.stream_load import StreamLoadTarget, stream_load


class StarRocksTPCDIHooks(MySqlWireTPCDIHooks):
    platform = "starrocks"
    skip_header_header = "skip_header"

    swaps_by_rename = False

    def swap_statements(self, table: str, clone: str) -> list[str]:
        return [f"ALTER TABLE {table} SWAP WITH {clone}"]

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        adapter: Any = self._adapter
        target = StreamLoadTarget(adapter.host, adapter.http_port, adapter.database, adapter.username, adapter.password)

        def chunks():
            with open(path, "rb") as handle:
                yield handle.read()

        stream_load(target, relation, dict(headers), chunks, adapter.logger)
