from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.platform_profile import TPCDIPlatformProfile, profile_for

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

DEFAULT_PLATFORM = "duckdb"


class TPCDIHooks:
    platform: str = DEFAULT_PLATFORM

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

    def executed_statements(self, sql: str) -> list[str]:
        return [sql]

    def file_ingest_statements(self, relation: str, spec: IngestSpec, paths: Sequence[str]) -> Iterable[str]:
        return ()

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
    return TPCDIRuntime(profile, TPCDIHooks())
