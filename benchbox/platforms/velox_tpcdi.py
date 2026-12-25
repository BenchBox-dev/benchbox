from __future__ import annotations

from typing import Any

from pyspark.sql import SparkSession

from benchbox.core.tpcdi.database_hooks import HookSession, unwrap
from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks


class VeloxTPCDIHooks(PySparkTPCDIHooks):
    platform = "velox"

    def visibility_session(self, connection: Any) -> HookSession:
        session = SparkSession.builder.remote(self._adapter.endpoint).create()
        session.catalog.setCurrentDatabase(unwrap(connection).catalog.currentDatabase())
        return HookSession(session, hooks=self)
