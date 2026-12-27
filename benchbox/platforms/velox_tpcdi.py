from __future__ import annotations

from collections.abc import Mapping
from http.client import HTTPException
from typing import Any
from uuid import uuid4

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
        if "end" in self._marks:
            self._marks, self._unreadable = {}, None
        if "etl" not in self._marks:
            self._mark("etl", connection)

    def audit_starting(self, connection: Any) -> None:
        self._mark("audit", connection)

    def audit_finished(self, connection: Any) -> None:
        self._mark("end", connection)

    def visibility_session(self, connection: Any) -> HookSession:
        builder = SparkSession.builder.remote(self._adapter.endpoint)
        for key, value in self._adapter._get_spark_conf().items():
            builder = builder.config(key, value)
        session = builder.create()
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
                "etl": share.native_share([e for e in executions if e["id"] < audit]),
                "audit": share.native_share([e for e in executions if audit < e["id"] < end]),
            }
            if None in shares.values():
                raise ValueError("Spark reported no operators for a phase")
        except (HTTPException, OSError, ValueError) as error:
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

    def _mark(self, phase: str, connection: Any) -> None:
        token = f"benchbox-{phase}-{uuid4().hex}"
        self.execute(connection, f"SELECT '{token}'")
        try:
            self._marks[phase] = share.execution_holding(self._fetch, token)
        except (HTTPException, OSError, ValueError) as error:
            self._unreadable = str(error)
