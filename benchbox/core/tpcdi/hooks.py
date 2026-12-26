from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, TPCDIPlatformProfile, profile_for
from benchbox.core.tpcdi.schema import TABLES
from benchbox.utils.duckdb_extensions import finish_unfinished_result

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

DEFAULT_PLATFORM = "duckdb"
DELTA_ENGINE_SETTINGS: Mapping[str, str | int] = {"TOKIO_WORKER_THREADS": 2}

_REBUILD = re.compile(r"^\s*CREATE\s+OR\s+REPLACE\s+TABLE\s+(\w+)\s+AS\s+((?:SELECT|WITH)\b.*?)[\s;]*$", re.I | re.S)
_WAREHOUSE_TABLES = frozenset(table.lower() for table in TABLES)


def warehouse_rebuild(sql: str) -> tuple[str, str] | None:
    match = _REBUILD.match(sql)
    if match is None or match.group(1).lower().partition("__")[0] not in _WAREHOUSE_TABLES:
        return None
    return match.group(1), match.group(2)


class TPCDIHooks:
    platform: str = DEFAULT_PLATFORM
    execution_mode: str = EXECUTION_SQL

    def harness_settings(self) -> Mapping[str, str | int]:
        return {}

    def prepare_session(self, connection: Any) -> None:
        return None

    def writer_session(self, connection: Any) -> Any:
        return connection

    def visibility_session(self, connection: Any) -> Any:
        return connection

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        return connection.execute(sql, parameters) if parameters else connection.execute(sql)

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        raise NotImplementedError(f"{self.platform} reads no files natively into {relation}")

    def load_arrow(self, connection: Any, relation: str, table: Any) -> None:
        raise NotImplementedError(f"{self.platform} loads no Arrow table into {relation}")

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        raise NotImplementedError(f"{self.platform} cannot clone {table}")

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        raise NotImplementedError(f"{self.platform} cannot publish {', '.join(swaps)}")

    def drop_table(self, connection: Any, table: str) -> None:
        raise NotImplementedError(f"{self.platform} cannot drop {table}")

    def export_arrow(self, connection: Any, table: str) -> Any:
        raise NotImplementedError(f"{self.platform} cannot export {table}")


class DuckDBSessionHooks(TPCDIHooks):
    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        finish_unfinished_result(connection)
        connection.register(relation, connection.read_parquet(list(paths), filename=True))

    def load_arrow(self, connection: Any, relation: str, table: Any) -> None:
        finish_unfinished_result(connection)
        connection.register(relation, table)

    def drop_table(self, connection: Any, table: str) -> None:
        finish_unfinished_result(connection)
        connection.unregister(table)


@dataclass(frozen=True)
class TPCDIRuntime:
    profile: TPCDIPlatformProfile
    hooks: TPCDIHooks
    visibility_active: bool = False

    @property
    def dialect(self) -> str:
        return self.profile.dialect


def default_runtime() -> TPCDIRuntime:
    profile = profile_for(DEFAULT_PLATFORM)
    assert profile is not None
    return TPCDIRuntime(profile, DuckDBSessionHooks())
