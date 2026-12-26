# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from typing import Any

from benchbox.core.deployment import DEPLOYMENT_SELECTOR_OPTION
from benchbox.platforms.clickhouse import ClickHouseAdapter
from benchbox.platforms.clickhouse_local import ClickHouseTPCDILayoutGuard


class ClickHouseServerAdapter(ClickHouseTPCDILayoutGuard, ClickHouseAdapter):
    plan_capture_phase_eligible = True
    default_service_port = 9000

    def __init__(self, **config: Any) -> None:
        config[DEPLOYMENT_SELECTOR_OPTION] = "server"
        super().__init__(**config)
        self.deployment_selected = "self-hosted"
        self.deployment_selected_class = "self-hosted"

    def tpcdi_hooks(self) -> Any:
        from benchbox.platforms.clickhouse_server_tpcdi import ClickHouseServerTPCDIHooks

        self._validate_tpcdi_layout()
        return ClickHouseServerTPCDIHooks(self)

    def get_table_row_count(self, connection: Any, table: str) -> int:
        exists = connection.execute(f"EXISTS TABLE {table}").fetchone()
        return super().get_table_row_count(connection, table if exists and int(exists[0]) else table.lower())

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Any:
        if benchmark_type != "tpcdi":
            return super().new_stream_connection(connection, benchmark_type=benchmark_type)
        return self.open_server_session(connection.current_database())

    @property
    def platform_name(self) -> str:
        return "ClickHouse Server"

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> ClickHouseServerAdapter:
        config = dict(config)
        config[DEPLOYMENT_SELECTOR_OPTION] = "server"
        return super().from_config(config)


__all__ = ["ClickHouseServerAdapter"]
