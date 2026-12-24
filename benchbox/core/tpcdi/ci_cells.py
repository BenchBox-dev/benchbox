from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

CI_COMPOSE_ENGINES: tuple[str, ...] = ("postgresql",)
REFERENCE_PLATFORM = "duckdb"
CI_PLATFORM_OPTIONS: dict[str, tuple[str, ...]] = {
    REFERENCE_PLATFORM: ("allow_third_party_extensions=true",),
    "postgresql": ("username=benchbox", "password=benchbox"),
}
COMPOSE_TEMPLATE = "docker/{platform}/docker-compose.yml"
SEED_SCALES: Mapping[str, tuple[str, ...]] = {REFERENCE_PLATFORM: ("5", "3")}
SEED_DEFAULT_SCALES: tuple[str, ...] = ("3",)
IMAGE_MIRROR = "ghcr.io/benchbox-dev"
MIRRORED_IMAGES: Mapping[str, str] = {"postgresql": "postgres:18"}
_PINNED_IMAGE = re.compile(r"^\s*image:\s*\$\{([A-Z_]+):-[^@}\s]+@(sha256:[0-9a-f]{64})\}\s*$", re.MULTILINE)


@dataclass(frozen=True)
class SeedSettings:
    extras: str
    timeout_minutes: int = 60
    third_party_extensions: bool = False
    ignore_memory_warnings: bool = False


SEED_SETTINGS: Mapping[str, SeedSettings] = {
    "duckdb": SeedSettings("duckdb", third_party_extensions=True),
    "datafusion": SeedSettings("datafusion", third_party_extensions=True),
    "clickhouse-local": SeedSettings("clickhouse-local"),
    "datafusion-df": SeedSettings("datafusion --extra duckdb --extra table-formats"),
    "polars-df": SeedSettings("polars --extra duckdb --extra table-formats", ignore_memory_warnings=True),
    "postgresql": SeedSettings("postgresql --extra duckdb", timeout_minutes=120),
}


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


def cli_platform(platform: str, execution_mode: str) -> str:
    from benchbox.core.tpcdi.run_gate import mode_selector

    selector = mode_selector(platform, execution_mode)
    if selector is None:
        raise ValueError(f"no --platform selector runs {platform} in {execution_mode} mode")
    return selector


def ci_cells(admitted: Iterable[tuple[str, str]]) -> list[CiCell]:
    reference = (REFERENCE_PLATFORM, "sql")
    keys = sorted(admitted, key=lambda key: (key != reference, key))
    if keys and keys[0] != reference:
        raise ValueError(f"the admitted set must include the {REFERENCE_PLATFORM} SQL reference engine")
    return [_cell(platform, mode) for platform, mode in keys]


def _cell(platform: str, execution_mode: str) -> CiCell:
    return CiCell(
        platform,
        cli_platform(platform, execution_mode),
        execution_mode,
        COMPOSE_TEMPLATE.format(platform=platform) if platform in CI_COMPOSE_ENGINES else None,
        CI_PLATFORM_OPTIONS.get(platform, ()),
    )


def admitted_ci_cells() -> list[CiCell]:
    from benchbox.core.tpcdi.platform_profile import admitted_keys

    return ci_cells(admitted_keys())


def seed_matrix(cells: Iterable[CiCell]) -> list[dict[str, object]]:
    from benchbox.core.tpcdi.platform_profile import profile_for

    rows = []
    for cell in cells:
        settings = SEED_SETTINGS[cell.run_platform]
        options = dict.fromkeys(cell.platform_options)
        if settings.third_party_extensions:
            options["allow_third_party_extensions=true"] = None
        limit = profile_for(*cell.key).largest_scale_passed or 0
        for scale in (s for s in SEED_SCALES.get(cell.run_platform, SEED_DEFAULT_SCALES) if float(s) <= limit):
            rows.append(
                {
                    "benchmark": "tpcdi",
                    "platform": cell.run_platform,
                    "scale_factor": scale,
                    "extras": settings.extras,
                    "official": False,
                    "capture_plans": False,
                    "platform_options": " ".join(options),
                    "ignore_memory_warnings": settings.ignore_memory_warnings,
                    "timeout_minutes": settings.timeout_minutes,
                }
            )
    return rows


def mirrored_image_variables(root: Path) -> list[str]:
    lines = []
    for platform, repository in sorted(MIRRORED_IMAGES.items()):
        compose = (root / COMPOSE_TEMPLATE.format(platform=platform)).read_text(encoding="utf-8")
        ((variable, digest),) = _PINNED_IMAGE.findall(compose)
        lines.append(f"{variable}={IMAGE_MIRROR}/{repository}@{digest}")
    return lines
