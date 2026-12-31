from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from benchbox.core.execution_engine import MIXED, NOT_CAPTURED
from benchbox.core.tpcdi.database_hooks import HookSession, unwrap
from benchbox.platforms import velox_native_share as share
from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks
from benchbox.utils.printing import emit


class _ConnectReader(HookSession):
    def close(self) -> None:
        self.connection.stop()


class VeloxTPCDIHooks(PySparkTPCDIHooks):
    platform = "velox"

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._reset()

    def _reset(self) -> None:
        self._log = share.ExecutionLog(share.http_fetch(self._adapter.spark_ui_url))
        self._unreadable: str | None = None
        self._measured: dict[str, Any] | None = None

    def prepare_session(self, connection: Any) -> None:
        super().prepare_session(connection)
        self.close()
        self._reset()
        self._mark("etl", connection)

    def close(self) -> None:
        self._log.close()

    def audit_starting(self, connection: Any) -> None:
        self._mark("audit", connection)

    def audit_finished(self, connection: Any) -> None:
        self._mark("end", connection)

    def visibility_session(self, connection: Any) -> HookSession:
        from pyspark.sql import SparkSession

        builder = SparkSession.builder.remote(self._adapter.endpoint)
        for key, value in self._adapter._get_spark_conf().items():
            builder = builder.config(key, value)
        session = builder.create()
        try:
            session.catalog.setCurrentDatabase(unwrap(connection).catalog.currentDatabase())
        except BaseException:
            session.stop()
            raise
        return _ConnectReader(session, hooks=self)

    def observed_engine(self, engine: Mapping[str, Any]) -> dict[str, Any]:
        measured = self._measured
        if measured is None:
            try:
                measured = self._measure()
            except share.UNREADABLE as error:
                measured = {
                    "observed": NOT_CAPTURED,
                    "observed_source": "none",
                    "observed_reason": f"Spark UI: {error}",
                }
            if "end" in self._log.marks:
                self._measured = measured
        return {**engine, **measured}

    def _measure(self) -> dict[str, Any]:
        if self._unreadable:
            raise ValueError(self._unreadable)
        if not {"etl", "audit", "end"} <= set(self._log.marks):
            raise ValueError("the run did not reach the audit")
        etl, audit = self._log.phases()
        shares: dict[str, Any] = {}
        for phase, operators in (("etl", etl), ("audit", audit)):
            if (fraction := operators.share()) is None:
                raise ValueError(f"Spark reported no operators for {phase}")
            shares[phase] = fraction
            shares[f"{phase}_native_delta_scans"] = operators.native_scans
            shares[f"{phase}_fallback_scans"] = operators.spark_scans
            if operators.other:
                listed = ", ".join(f"{name} {count}" for name, count in operators.other.most_common())
                emit(f"Operators that Velox did not run ({phase}): {listed}")
        observed = {(1.0, 1.0): "velox", (0.0, 0.0): "standard"}.get((shares["etl"], shares["audit"]), MIXED)
        native = etl.native_scans + audit.native_scans
        total = native + etl.spark_scans + audit.spark_scans
        if total:
            shares["table_scans"] = round(native / total, 4)
        return {
            "observed": observed,
            "observed_source": "runtime_state",
            "observed_reason": None,
            "observed_native_share": shares,
        }

    def _mark(self, phase: str, connection: Any) -> None:
        token = f"benchbox-{phase}-{uuid4().hex}"
        self._log.expect(token, phase)
        self.execute(connection, f"SELECT '{token}'")
        try:
            self._log.confirm(token)
        except share.UNREADABLE as error:
            self._unreadable = str(error)
            self.close()
