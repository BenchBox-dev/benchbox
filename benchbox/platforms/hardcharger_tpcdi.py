from __future__ import annotations

from typing import Any

from benchbox.platforms.duckdb_tpcdi import ADBCDuckDBTPCDIHooks


class HardchargerTPCDIHooks(ADBCDuckDBTPCDIHooks):
    platform = "hardcharger"

    def prepare_session(self, connection: Any) -> None:
        super().prepare_session(connection)
        self._apply_execution_engine(connection)

    def visibility_session(self, connection: Any) -> Any:
        session = super().visibility_session(connection)
        self._apply_execution_engine(session)
        return session

    def _apply_execution_engine(self, connection: Any) -> None:
        for statement in self._adapter.engine_statements:
            self.execute(connection, statement)
