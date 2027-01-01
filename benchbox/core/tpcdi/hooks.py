from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.platform_profile import (
    EXECUTION_DATAFRAME,
    EXECUTION_SQL,
    TPCDIPlatformProfile,
    profile_for,
)
from benchbox.utils.duckdb_extensions import finish_unfinished_result
from benchbox.utils.duckdb_paths import duckdb_path

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

DEFAULT_PLATFORM = "duckdb"
DELTA_ENGINE_SETTINGS: Mapping[str, str | int] = {"TOKIO_WORKER_THREADS": 2}


class TPCDIHooks:
    platform: str = DEFAULT_PLATFORM
    execution_mode: str = EXECUTION_SQL

    def harness_settings(self) -> Mapping[str, str | int]:
        return {}

    def prepare_session(self, connection: Any) -> None:
        return None

    def writer_session(self, connection: Any) -> Any:
        return connection

    def audit_starting(self, connection: Any) -> None:
        return None

    def audit_finished(self, connection: Any) -> None:
        return None

    def visibility_session(self, connection: Any) -> Any:
        return connection

    def audit_session(self, connection: Any) -> Any:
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


class DataFrameTPCDIHooks(TPCDIHooks):
    execution_mode = EXECUTION_DATAFRAME

    def __init__(self, platform: str) -> None:
        self.platform = platform

    def harness_settings(self) -> Mapping[str, str | int]:
        return DELTA_ENGINE_SETTINGS


class DuckDBSessionHooks(TPCDIHooks):
    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        finish_unfinished_result(connection)
        connection.register(relation, connection.read_parquet([duckdb_path(path) for path in paths], filename=True))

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


def clean_up_after(error: BaseException, steps: Mapping[str, Callable[[], None]]) -> None:
    cancellation: BaseException | None = None
    for action, step in steps.items():
        try:
            step()
        except Exception as failure:
            error.add_note(f"could not {action}: {failure}")
        except BaseException as interrupt:
            cancellation = cancellation or interrupt
    if cancellation is not None:
        raise cancellation from error


def default_runtime() -> TPCDIRuntime:
    profile = profile_for(DEFAULT_PLATFORM)
    assert profile is not None
    return TPCDIRuntime(profile, DuckDBSessionHooks())
