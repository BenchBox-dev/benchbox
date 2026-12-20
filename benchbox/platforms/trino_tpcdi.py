from __future__ import annotations

from typing import Any

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks


class TrinoTPCDIHooks(DatabaseAPIHooks):
    platform = "trino"
    materialize_results = True

    def open_visibility_connection(self, connection: Any) -> Any:
        return self.shared_visibility_connection(connection)
