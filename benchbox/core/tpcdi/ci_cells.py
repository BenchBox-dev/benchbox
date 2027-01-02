from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

REFERENCE_PLATFORM = "duckdb"
COMPOSE_TEMPLATE = "docker/{platform}/docker-compose.yml"
IMAGE_MIRROR = "ghcr.io/benchbox-dev"
SEED_SCALES: Mapping[str, tuple[str, ...]] = {REFERENCE_PLATFORM: ("5", "3")}
SEED_DEFAULT_SCALES: tuple[str, ...] = ("3",)
SEED_HOLDS: Mapping[str, str] = {"starrocks": "https://github.com/StarRocks/starrocks/issues/88425"}
_PINNED_IMAGE = re.compile(r"^\s*image:\s*\$\{([A-Z_]+):-[^@}\s]+@(sha256:[0-9a-f]{64})\}\s*$", re.MULTILINE)


@dataclass(frozen=True)
class EngineSettings:
    extras: tuple[str, ...]
    platform_options: tuple[str, ...] = ()
    mirrored_image: str | None = None
    seed_timeout_minutes: int = 60
    seed_ignore_memory_warnings: bool = False
    compose_files: tuple[str, ...] = ()
    jvm: bool = False
    local_server: bool = False


def _server(extra: str, image: str, *platform_options: str) -> EngineSettings:
    return EngineSettings((extra, "duckdb"), platform_options, image, seed_timeout_minutes=120)


ENGINE_SETTINGS: Mapping[str, EngineSettings] = {
    "duckdb": EngineSettings(("duckdb",)),
    "datafusion": EngineSettings(("datafusion",)),
    "clickhouse-local": EngineSettings(("clickhouse-local",)),
    "pyspark": EngineSettings(("pyspark", "duckdb"), ("table_format=delta",), jvm=True),
    "ducklake": EngineSettings(("ducklake", "duckdb")),
    "velox": EngineSettings(
        ("velox", "duckdb"),
        ("endpoint=sc://localhost:50051", "table_format=delta"),
        compose_files=("docker/velox/docker-compose.yml", "docker/velox/docker-compose.tpcdi.yml"),
        seed_timeout_minutes=120,
    ),
    "datafusion-df": EngineSettings(("datafusion", "duckdb", "table-formats")),
    "polars-df": EngineSettings(("polars", "duckdb", "table-formats"), seed_ignore_memory_warnings=True),
    "clickhouse-server": replace(
        _server("clickhouse-server", "clickhouse-server:26.11", "password=benchbox"),
        compose_files=("docker/clickhouse/docker-compose.yml", "docker/clickhouse/docker-compose.tpcdi.yml"),
    ),
    "pandas-df": EngineSettings(("pandas", "duckdb", "table-formats")),
    "dask-df": EngineSettings(("dask", "duckdb", "table-formats")),
    "gizmosql": EngineSettings(
        ("gizmosql", "duckdb"),
        (
            "host=127.0.0.1",
            "port=31338",
            "username=benchbox",
            "password=benchbox-tpcdi",
            "tls=false",
            "allow_insecure_connection=true",
        ),
    ),
    "hardcharger": EngineSettings(
        ("hardcharger", "duckdb"),
        (
            "host=127.0.0.1",
            "port=31337",
            "username=hardcharger",
            "password=benchbox-tpcdi",
            "tls=false",
            "allow_insecure_connection=true",
        ),
    ),
    "pyspark-df": EngineSettings(("pyspark", "duckdb", "table-formats"), jvm=True),
    "lakesail-df": EngineSettings(("lakesail", "duckdb", "table-formats"), local_server=True),
    "postgresql": _server("postgresql", "postgres:18", "username=benchbox", "password=benchbox"),
    "pg-duckdb": replace(
        _server("postgresql", "pg-duckdb", "username=postgres", "password=benchbox"),
        compose_files=("docker/postgres-extensions/docker-compose.pg-duckdb.yaml",),
    ),
    "cedardb": _server(
        "postgresql",
        "cedardb",
        "port=5435",
        "username=benchbox",
        "password=Benchbox1!",
        "admin_database=benchbox_test",
    ),
    "starrocks": _server("starrocks", "starrocks:4.1.8", "port=19030", "http_port=18040"),
    "doris": _server("doris", "doris:4.0.3", "port=19031", "http_port=18030", "be_http_port=18040"),
    "trino": _server("trino", "trino:484", "port=18080", "catalog=iceberg", "source_catalog=hive"),
    "databend": _server(
        "databend",
        "databend:1.2.925-patch-16",
        "host=localhost",
        "port=8000",
        "username=benchbox",
        "password=benchbox",
        "ssl=false",
    ),
}
MIRRORED_IMAGES: Mapping[str, str] = {
    name: settings.mirrored_image for name, settings in ENGINE_SETTINGS.items() if settings.mirrored_image
}
CI_COMPOSE_ENGINES: tuple[str, ...] = tuple(
    name for name, settings in ENGINE_SETTINGS.items() if settings.mirrored_image or settings.compose_files
)
CI_PLATFORM_OPTIONS: Mapping[str, tuple[str, ...]] = {
    name: settings.platform_options for name, settings in ENGINE_SETTINGS.items() if settings.platform_options
}


@dataclass(frozen=True)
class CiCell:
    platform: str
    run_platform: str
    execution_mode: str
    compose_file: str | None
    platform_options: tuple[str, ...]
    mode: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.platform, self.execution_mode)

    @property
    def needs_jvm(self) -> bool:
        settings = ENGINE_SETTINGS.get(self.run_platform)
        return settings is not None and settings.jvm

    @property
    def needs_local_server(self) -> bool:
        settings = ENGINE_SETTINGS.get(self.run_platform)
        return settings is not None and settings.local_server

    @property
    def needs_own_job(self) -> bool:
        return self.compose_file is not None or self.needs_jvm or self.needs_local_server


def cli_platform(platform: str, execution_mode: str) -> str:
    from benchbox.core.platform_registry import PlatformRegistry
    from benchbox.core.tpcdi.run_gate import mode_selector

    selector = mode_selector(platform, execution_mode)
    if selector is not None:
        return selector
    if not PlatformRegistry.supports_mode(platform, execution_mode):
        raise ValueError(f"no --platform selector runs {platform} in {execution_mode} mode")
    return platform


def ci_cells(admitted: Iterable[tuple[str, str]]) -> list[CiCell]:
    reference = (REFERENCE_PLATFORM, "sql")
    keys = sorted(admitted, key=lambda key: (key != reference, key))
    if keys and keys[0] != reference:
        raise ValueError(f"the admitted set must include the {REFERENCE_PLATFORM} SQL reference engine")
    return [_cell(platform, mode) for platform, mode in keys]


def compose_files(platform: str) -> tuple[str, ...]:
    settings = ENGINE_SETTINGS.get(platform)
    return (settings.compose_files if settings else ()) or (COMPOSE_TEMPLATE.format(platform=platform),)


def _cell(platform: str, execution_mode: str) -> CiCell:
    from benchbox.core.tpcdi.run_gate import mode_selector

    run_platform = cli_platform(platform, execution_mode)
    return CiCell(
        platform,
        run_platform,
        execution_mode,
        ":".join(compose_files(platform)) if run_platform in CI_COMPOSE_ENGINES else None,
        CI_PLATFORM_OPTIONS.get(run_platform, ()),
        execution_mode if mode_selector(platform, execution_mode) is None else None,
    )


def admitted_ci_cells() -> list[CiCell]:
    from benchbox.core.tpcdi.platform_profile import admitted_keys

    return ci_cells(admitted_keys())


def engines_without_settings(cells: Iterable[CiCell]) -> list[str]:
    return sorted({cell.run_platform for cell in cells} - set(ENGINE_SETTINGS))


def sync_extras(cells: Iterable[CiCell]) -> list[str]:
    extras = dict.fromkeys(extra for cell in cells for extra in _settings(cell).extras)
    return [argument for extra in extras for argument in ("--extra", extra)]


def _settings(cell: CiCell) -> EngineSettings:
    settings = ENGINE_SETTINGS.get(cell.run_platform)
    if settings is None:
        raise ValueError(f"benchbox.core.tpcdi.ci_cells.ENGINE_SETTINGS has no entry for {cell.run_platform!r}")
    return settings


def seed_matrix(cells: Iterable[CiCell]) -> list[dict[str, object]]:
    from benchbox.core.tpcdi.platform_profile import profile_for

    rows = []
    for cell in cells:
        if cell.run_platform in SEED_HOLDS:
            continue
        settings = _settings(cell)
        limit = profile_for(*cell.key).largest_scale_passed or 0
        for scale in (s for s in SEED_SCALES.get(cell.run_platform, SEED_DEFAULT_SCALES) if float(s) <= limit):
            rows.append(
                {
                    "benchmark": "tpcdi",
                    "platform": cell.run_platform,
                    "mode": cell.mode or "",
                    "scale_factor": scale,
                    "extras": " --extra ".join(settings.extras),
                    "official": False,
                    "capture_plans": False,
                    "ignore_memory_warnings": settings.seed_ignore_memory_warnings,
                    "timeout_minutes": settings.seed_timeout_minutes,
                }
            )
    return rows


def mirrored_image_variables(root: Path) -> list[str]:
    lines = []
    for platform, repository in sorted(MIRRORED_IMAGES.items()):
        compose = (root / compose_files(platform)[-1]).read_text(encoding="utf-8")
        ((variable, digest),) = _PINNED_IMAGE.findall(compose)
        lines.append(f"{variable}={IMAGE_MIRROR}/{repository}@{digest}")
    return lines
