from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from benchbox.core.execution_engine import MIXED
from benchbox.core.tpcdi.database_hooks import HookSession, unwrap
from benchbox.core.tpcdi.etl.staging import SOURCE_RELATION_PREFIX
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
        self._full_statements = dict.fromkeys(_PHASES, 0)
        self._part_statements = dict.fromkeys(_PHASES, 0)
        self._audit_statements: list[tuple[str, Mapping[str, Any] | None]] = []
        self._observation_error: str | None = None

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
            if self._phase == "audit" and SOURCE_RELATION_PREFIX not in sql:
                self._audit_statements.append((sql, parameters))
            else:
                self._observe(raw, self._phase, sql, parameters)
        return super().run(raw, sql, parameters)

    def _observe(self, raw: Any, phase: str, sql: str, parameters: Mapping[str, Any] | None) -> None:
        rows = super().run(raw, f"EXPLAIN {sql}", parameters).fetchall()
        plan = [str(row[0]) for row in rows]
        engine = classify_explain_plan("\n".join(plan))
        if engine is None:
            self._observation_error = f"EXPLAIN of the {phase} returned an unrecognised plan: {plan[:1]}"
            return
        self._statements[phase] += 1
        self._full_statements[phase] += engine == "duckdb"
        self._part_statements[phase] += engine == MIXED

    def observed_engine(self, engine: Mapping[str, Any], connection: Any) -> dict[str, Any]:
        if connection is not None and self._phase is None:
            deferred, self._audit_statements = self._audit_statements, []
            try:
                for sql, parameters in deferred:
                    self._observe(unwrap(connection), "audit", sql, parameters)
            except Exception as error:
                self._observation_error = f"EXPLAIN of the audit failed: {error}"
        if self._observation_error:
            return {**engine, "observed_reason": self._observation_error}
        if not all(self._statements.values()):
            return dict(engine)
        shares: dict[str, Any] = {}
        for phase in _PHASES:
            shares[phase] = round(self._full_statements[phase] / self._statements[phase], 4)
            shares[f"{phase}_full_statements"] = self._full_statements[phase]
            shares[f"{phase}_part_statements"] = self._part_statements[phase]
            shares[f"{phase}_statements"] = self._statements[phase]
        observed = MIXED
        if self._full_statements == self._statements:
            observed = "duckdb"
        elif not any((*self._full_statements.values(), *self._part_statements.values())):
            observed = "postgres"
        return {
            **engine,
            "observed": observed,
            "observed_source": "explain",
            "observed_reason": None,
            "observed_native_share": shares,
        }
