from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

CI_COMPOSE_ENGINES: tuple[str, ...] = ("postgresql", "cedardb", "starrocks", "doris")
REFERENCE_PLATFORM = "duckdb"
CI_PLATFORM_OPTIONS: dict[str, tuple[str, ...]] = {
    REFERENCE_PLATFORM: ("allow_third_party_extensions=true",),
    "postgresql": ("username=benchbox", "password=benchbox"),
    "cedardb": ("port=5435", "username=benchbox", "password=Benchbox1!", "admin_database=benchbox_test"),
    "starrocks": ("port=19030", "http_port=18040"),
    "doris": ("port=19031", "http_port=18030", "be_http_port=18040"),
}
COMPOSE_TEMPLATE = "docker/{platform}/docker-compose.yml"
IMAGE_MIRROR = "ghcr.io/benchbox-dev"
MIRRORED_IMAGES: Mapping[str, str] = {
    "postgresql": "postgres:18",
    "cedardb": "cedardb",
    "starrocks": "starrocks:4.1.8",
    "doris": "doris:4.0.3",
}
_PINNED_IMAGE = re.compile(r"^\s*image:\s*\$\{([A-Z_]+):-[^@}\s]+@(sha256:[0-9a-f]{64})\}\s*$", re.MULTILINE)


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


def mirrored_image_variables(root: Path) -> list[str]:
    lines = []
    for platform, repository in sorted(MIRRORED_IMAGES.items()):
        compose = (root / COMPOSE_TEMPLATE.format(platform=platform)).read_text(encoding="utf-8")
        ((variable, digest),) = _PINNED_IMAGE.findall(compose)
        lines.append(f"{variable}={IMAGE_MIRROR}/{repository}@{digest}")
    return lines
