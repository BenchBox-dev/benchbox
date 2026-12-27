from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pyspark.sql import SparkSession

from benchbox.core.execution_engine import MIXED, NOT_CAPTURED
from benchbox.core.tpcdi.database_hooks import HookSession, unwrap
from benchbox.platforms import velox_native_share as share
from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks


class VeloxTPCDIHooks(PySparkTPCDIHooks):
    platform = "velox"

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._fetch = share.http_fetch(adapter.spark_ui_url)
        self._marks: dict[str, int] = {}
        self._unreadable: str | None = None

    def prepare_session(self, connection: Any) -> None:
        super().prepare_session(connection)
        if "etl" not in self._marks:
            self._mark("etl")

    def audit_starting(self, connection: Any) -> None:
        self._mark("audit")

    def audit_finished(self, connection: Any) -> None:
        self._mark("end")

    def visibility_session(self, connection: Any) -> HookSession:
        session = SparkSession.builder.remote(self._adapter.endpoint).create()
        session.catalog.setCurrentDatabase(unwrap(connection).catalog.currentDatabase())
        return HookSession(session, hooks=self)

    def observed_engine(self, engine: Mapping[str, Any]) -> dict[str, Any]:
        try:
            if self._unreadable:
                raise ValueError(self._unreadable)
            if set(self._marks) != {"etl", "audit", "end"}:
                raise ValueError("the run did not reach the audit")
            executions = share.executions_after(self._fetch, self._marks["etl"])
            audit, end = self._marks["audit"], self._marks["end"]
            shares = {
                "etl": share.native_share([e for e in executions if e["id"] <= audit]),
                "audit": share.native_share([e for e in executions if audit < e["id"] <= end]),
            }
            if None in shares.values():
                raise ValueError("Spark reported no operators for a phase")
        except (OSError, ValueError) as error:
            return {
                **engine,
                "observed": NOT_CAPTURED,
                "observed_source": "none",
                "observed_reason": f"Spark UI: {error}",
            }
        observed = {(1.0, 1.0): "velox", (0.0, 0.0): "standard"}.get((shares["etl"], shares["audit"]), MIXED)
        return {
            **engine,
            "observed": observed,
            "observed_source": "runtime_state",
            "observed_reason": None,
            "observed_native_share": shares,
        }

    def _mark(self, phase: str) -> None:
        try:
            self._marks[phase] = share.last_execution_id(self._fetch)
        except (OSError, ValueError) as error:
            self._unreadable = str(error)
