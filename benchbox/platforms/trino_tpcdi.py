from __future__ import annotations

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks


class TrinoTPCDIHooks(DatabaseAPIHooks):
    platform = "trino"
    materialize_results = True
