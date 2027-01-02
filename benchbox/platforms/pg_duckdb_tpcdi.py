from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from benchbox.core.execution_engine import MIXED
from benchbox.core.tpcdi.database_hooks import HookSession, unwrap
from benchbox.platforms.pg_duckdb import classify_explain_plan
from benchbox.platforms.postgresql_tpcdi import PostgreSQLTPCDIHooks

_PLANNED_STATEMENT = re.compile(
    r"\A(?:\s|--[^\n]*\n|/\*.*?\*/)*(?:INSERT|UPDATE|DELETE|WITH|SELECT|CREATE\s+(?:TEMP\w*\s+)?TABLE\s+\S+\s+AS)\b",
    re.IGNORECASE | re.DOTALL,
)
_PHASES = ("etl", "audit")


class PgDuckDBTPCDIHooks(PostgreSQLTPCDIHooks):
    platform = "pg-duckdb"

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._reset()

    def _reset(self) -> None:
        self._reader_connection: Any = None
        self._phase: str | None = "etl"
        self._statements = dict.fromkeys(_PHASES, 0)
        self._duckdb_statements = dict.fromkeys(_PHASES, 0)
        self._audit_statements: list[tuple[str, Mapping[str, Any] | None]] = []

    def prepare_session(self, connection: Any) -> None:
        super().prepare_session(connection)
        self._reset()

    def visibility_session(self, connection: Any) -> HookSession:
        session = super().visibility_session(connection)
        self._reader_connection = session.connection
        return session

    def audit_starting(self, connection: Any) -> None:
        self._phase = "audit"

    def audit_finished(self, connection: Any) -> None:
        self._phase = None

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if self._phase and raw is not self._reader_connection and _PLANNED_STATEMENT.match(sql):
            if self._phase == "audit":
                self._audit_statements.append((sql, parameters))
            else:
                self._observe(raw, self._phase, sql, parameters)
        return super().run(raw, sql, parameters)

    def _observe(self, raw: Any, phase: str, sql: str, parameters: Mapping[str, Any] | None) -> None:
        rows = super().run(raw, f"EXPLAIN {sql}", parameters).fetchall()
        engine = classify_explain_plan("\n".join(str(row[0]) for row in rows))
        self._statements[phase] += 1
        self._duckdb_statements[phase] += engine in ("duckdb", MIXED)

    def observed_engine(self, engine: Mapping[str, Any], connection: Any) -> dict[str, Any]:
        print(f"DEBUG observe conn={connection!r} phase={self._phase} deferred={len(self._audit_statements)} statements={self._statements}", flush=True)
        if connection is not None and self._phase is None:
            deferred, self._audit_statements = self._audit_statements, []
            try:
                for sql, parameters in deferred:
                    self._observe(unwrap(connection), "audit", sql, parameters)
            except Exception as error:
                print(f"DEBUG explain failed after {self._statements}: {error!r} sql={sql[:600]}", flush=True)
                self._statements["audit"] = 0
                return {**engine, "observed_reason": f"EXPLAIN of the audit failed: {error}"}
        if not all(self._statements.values()):
            return dict(engine)
        shares: dict[str, Any] = {}
        for phase in _PHASES:
            shares[phase] = round(self._duckdb_statements[phase] / self._statements[phase], 4)
            shares[f"{phase}_duckdb_statements"] = self._duckdb_statements[phase]
            shares[f"{phase}_statements"] = self._statements[phase]
        observed = {(1.0, 1.0): "duckdb", (0.0, 0.0): "postgres"}.get((shares["etl"], shares["audit"]), MIXED)
        return {
            **engine,
            "observed": observed,
            "observed_source": "explain",
            "observed_reason": None,
            "observed_native_share": shares,
        }
