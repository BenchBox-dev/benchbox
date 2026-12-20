from __future__ import annotations

from benchbox.platforms.trino_tpcdi import TrinoTPCDIHooks


class PrestoTPCDIHooks(TrinoTPCDIHooks):
    platform = "presto"
    insert_batch_rows = 100
