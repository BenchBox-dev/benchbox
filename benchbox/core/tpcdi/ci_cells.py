from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

CI_COMPOSE_ENGINES: tuple[str, ...] = ("postgresql",)
REFERENCE_PLATFORM = "duckdb"
CI_PLATFORM_OPTIONS: dict[str, tuple[str, ...]] = {
    REFERENCE_PLATFORM: ("allow_third_party_extensions=true",),
    "postgresql": ("username=benchbox", "password=benchbox"),
}
COMPOSE_TEMPLATE = "docker/{platform}/docker-compose.yml"


@dataclass(frozen=True)
class CiCell:
    platform: str
    run_platform: str
    execution_mode: str
    compose_file: str | None
    platform_options: tuple[str, ...]

    @property
    def key(self) -> tuple[str, str]:
        return (self.platform, self.execution_mode)


def cli_platform(platform: str) -> str:
    from benchbox.core.platform_manifest import get_all_platform_aliases, get_platform_alias_modes
    from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, profile_for

    profile = profile_for(platform)
    if profile is None or profile.execution_mode == EXECUTION_SQL:
        return platform
    aliases = get_all_platform_aliases()
    modes = get_platform_alias_modes("cli")
    (alias,) = [name for name, mode in modes.items() if mode == profile.execution_mode and aliases[name] == platform]
    return alias


def ci_cells(admitted: Iterable[str]) -> list[CiCell]:
    platforms = sorted(admitted, key=lambda platform: (platform != REFERENCE_PLATFORM, platform))
    if platforms and platforms[0] != REFERENCE_PLATFORM:
        raise ValueError(f"the admitted set must include the {REFERENCE_PLATFORM} reference engine")
    return [_cell(platform) for platform in platforms]


def _cell(platform: str) -> CiCell:
    from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, profile_for

    profile = profile_for(platform)
    return CiCell(
        platform,
        cli_platform(platform),
        profile.execution_mode if profile else EXECUTION_SQL,
        COMPOSE_TEMPLATE.format(platform=platform) if platform in CI_COMPOSE_ENGINES else None,
        CI_PLATFORM_OPTIONS.get(platform, ()),
    )


def admitted_ci_cells() -> list[CiCell]:
    from benchbox.core.tpcdi.platform_profile import admitted_platforms

    return ci_cells(admitted_platforms())
