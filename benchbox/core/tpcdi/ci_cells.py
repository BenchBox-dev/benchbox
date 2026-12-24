from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

CI_COMPOSE_ENGINES: tuple[str, ...] = ("postgresql",)
CI_JVM_ENGINES: tuple[str, ...] = ("pyspark",)
REFERENCE_PLATFORM = "duckdb"
CI_PLATFORM_OPTIONS: dict[str, tuple[str, ...]] = {
    REFERENCE_PLATFORM: ("allow_third_party_extensions=true",),
    "pyspark": ("table_format=delta",),
    "postgresql": ("username=benchbox", "password=benchbox"),
}
COMPOSE_TEMPLATE = "docker/{platform}/docker-compose.yml"


@dataclass(frozen=True)
class CiCell:
    platform: str
    run_platform: str
    run_mode: str | None
    execution_mode: str
    compose_file: str | None
    needs_jvm: bool
    platform_options: tuple[str, ...]

    @property
    def key(self) -> tuple[str, str]:
        return (self.platform, self.execution_mode)


def cli_platform(platform: str, execution_mode: str) -> tuple[str, str | None]:
    from benchbox.core.platform_registry import PlatformRegistry
    from benchbox.core.tpcdi.run_gate import mode_selector

    selector = mode_selector(platform, execution_mode)
    if selector is not None:
        return selector, None
    if not PlatformRegistry.supports_mode(platform, execution_mode):
        raise ValueError(f"no --platform selector runs {platform} in {execution_mode} mode")
    return platform, execution_mode


def ci_cells(admitted: Iterable[tuple[str, str]]) -> list[CiCell]:
    reference = (REFERENCE_PLATFORM, "sql")
    keys = sorted(admitted, key=lambda key: (key != reference, key))
    if keys and keys[0] != reference:
        raise ValueError(f"the admitted set must include the {REFERENCE_PLATFORM} SQL reference engine")
    return [_cell(platform, mode) for platform, mode in keys]


def _cell(platform: str, execution_mode: str) -> CiCell:
    return CiCell(
        platform,
        *cli_platform(platform, execution_mode),
        execution_mode,
        COMPOSE_TEMPLATE.format(platform=platform) if platform in CI_COMPOSE_ENGINES else None,
        platform in CI_JVM_ENGINES,
        CI_PLATFORM_OPTIONS.get(platform, ()),
    )


def admitted_ci_cells() -> list[CiCell]:
    from benchbox.core.tpcdi.platform_profile import admitted_keys

    return ci_cells(admitted_keys())
