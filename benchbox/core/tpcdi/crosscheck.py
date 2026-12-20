from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

CONTAINER_ENGINES = ("postgresql", "cedardb", "doris", "starrocks", "trino", "presto")
CI_COMPOSE_ENGINES: tuple[str, ...] = ("postgresql",)
REFERENCE_PLATFORM = "duckdb"
CI_PLATFORM_OPTIONS: dict[str, tuple[str, ...]] = {
    REFERENCE_PLATFORM: ("allow_third_party_extensions=true",),
    "postgresql": ("username=benchbox", "password=benchbox"),
}
CORPUS_ROOT = "tests/unit/sql_compat/golden_corpus"
CORPUS_DIRECTORIES = ("frozen", "recorded")
CORPUS_FILE = re.compile(r"^area_tpcdi_[a-z_]+\.json$")
COMPOSE_TEMPLATE = "docker/{platform}/docker-compose.yml"
PROFILE_DIRECTORY = "benchbox/sql_compat/rules/query_adapter"
PROFILE_SUFFIX = "_tpcdi_rewrites.py"
RECEIPT_DIRECTORY = "quality/tpcdi-crosscheck"
RECEIPT_SCALE = 0.01
PROVENANCE_FIELDS = ("benchbox_commit", "reference_manifest_sha256", "run_date_utc", "command")
RESULT_PASSED = "passed"
RESULT_FAILED = "failed"
_IMAGE_KEY = re.compile(r"^\s*image:", re.MULTILINE)
_IMAGE_LINE = re.compile(r"^\s*image:[ \t]*(\S+)[ \t]*(?:#.*)?$", re.MULTILINE)
_IMAGE_DEFAULT = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*:-(.*)\}$")
_IMAGE_VARIABLE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)[:}-]")


class Source(Protocol):
    def files(self, prefix: str) -> list[str]: ...

    def read(self, path: str) -> str | None: ...


@dataclass(frozen=True)
class WorkTree:
    root: Path

    def files(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.is_dir():
            return []
        return sorted(path.relative_to(self.root).as_posix() for path in base.iterdir() if path.is_file())

    def read(self, path: str) -> str | None:
        target = self.root / path
        return target.read_text(encoding="utf-8") if target.is_file() else None


@dataclass(frozen=True)
class GitRevision:
    root: Path
    revision: str

    def files(self, prefix: str) -> list[str]:
        listed = subprocess.run(
            ["git", "-C", str(self.root), "ls-tree", "--name-only", f"{self.revision}:{prefix}"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if listed.returncode:
            return []
        return sorted(f"{prefix}/{name}" for name in listed.stdout.splitlines())

    def read(self, path: str) -> str | None:
        shown = subprocess.run(
            ["git", "-C", str(self.root), "show", f"{self.revision}:{path}"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return shown.stdout if shown.returncode == 0 else None


@dataclass(frozen=True)
class EngineState:
    render_digest: str
    image: str


def receipt_path(platform: str) -> str:
    return f"{RECEIPT_DIRECTORY}/{platform}.json"


def crosscheck_command(platform: str) -> str:
    return f"make heavy-run HEAVY_ADMIT_WAIT=60 CMD='make tpcdi-crosscheck PLATFORM={platform}'"


def corpus_entries(source: Source, platform: str) -> list[tuple[str, str, str, object]]:
    entries: list[tuple[str, str, str, object]] = []
    for directory in CORPUS_DIRECTORIES:
        for path in source.files(f"{CORPUS_ROOT}/{directory}"):
            name = path.rsplit("/", 1)[-1]
            if not CORPUS_FILE.match(name):
                continue
            for entry_id, value in json.loads(source.read(path) or "{}").items():
                parts = entry_id.split(":")
                if len(parts) > 2 and parts[1] == platform:
                    entries.append((directory, name, entry_id, value))
    return sorted(entries, key=lambda item: item[:3])


def render_digest(source: Source, platform: str) -> str:
    payload = json.dumps(corpus_entries(source, platform), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compose_images(source: Source, platform: str) -> list[str]:
    compose = source.read(COMPOSE_TEMPLATE.format(platform=platform)) or ""
    images = _IMAGE_LINE.findall(compose)
    if len(images) != len(_IMAGE_KEY.findall(compose)):
        raise ValueError(f"{COMPOSE_TEMPLATE.format(platform=platform)} has an image: line this check cannot parse")
    return images


def image_variables(source: Source, platform: str) -> list[str]:
    return [
        match.group(1) for raw in compose_images(source, platform) if (match := _IMAGE_VARIABLE.match(raw.strip("'\"")))
    ]


def admitted_in_source(source: Source, platform: str) -> bool:
    for path in source.files(PROFILE_DIRECTORY):
        if not path.endswith(PROFILE_SUFFIX):
            continue
        text = source.read(path) or ""
        if re.search(rf"platform\s*=\s*[\"']{re.escape(platform)}[\"']", text) and re.search(
            r"admitted\s*=\s*True", text
        ):
            return True
    return False


def image_reference(source: Source, platform: str) -> str:
    images = []
    for raw in compose_images(source, platform):
        value = raw.strip("'\"")
        defaulted = _IMAGE_DEFAULT.match(value)
        images.append(defaulted.group(1) if defaulted else value)
    return ",".join(images)


def engine_state(source: Source, platform: str) -> EngineState:
    return EngineState(render_digest(source, platform), image_reference(source, platform))


def build_receipt(
    platform: str, state: EngineState, *, passed: bool, details: Mapping[str, object] | None = None
) -> dict[str, object]:
    return {
        "platform": platform,
        "scale_factor": RECEIPT_SCALE,
        "render_digest": state.render_digest,
        "image": state.image,
        "result": RESULT_PASSED if passed else RESULT_FAILED,
        **(details or {}),
    }


def receipt_problem(source: Source, platform: str, state: EngineState) -> str | None:
    text = source.read(receipt_path(platform))
    if text is None:
        return "no receipt"
    try:
        receipt = json.loads(text)
    except json.JSONDecodeError:
        return "receipt is not valid JSON"
    if not isinstance(receipt, dict):
        return "receipt is not a JSON object"
    if receipt.get("platform") != platform or receipt.get("scale_factor") != RECEIPT_SCALE:
        return f"receipt is not an SF{RECEIPT_SCALE} receipt for {platform}"
    if receipt.get("render_digest") != state.render_digest:
        return "receipt is stale: golden-corpus render digest differs"
    if receipt.get("image") != state.image:
        return "receipt is stale: image reference differs"
    missing = [name for name in PROVENANCE_FIELDS if not receipt.get(name)]
    if missing:
        return f"receipt lacks run provenance: {', '.join(missing)}"
    if receipt.get("result") != RESULT_PASSED:
        return f"receipt records result {receipt.get('result')!r}"
    return None


def check_receipts(
    head: Source, base: Source | None, platforms: tuple[str, ...], receipts: Source | None = None
) -> list[str]:
    failures = []
    for platform in platforms:
        if not corpus_entries(head, platform):
            failures.append(f"{platform}: no golden-corpus TPC-DI entries to key a receipt on; add the engine's corpus")
            continue
        state = engine_state(head, platform)
        if base is not None and admitted_in_source(base, platform) and engine_state(base, platform) == state:
            continue
        problem = receipt_problem(receipts or head, platform, state)
        if problem:
            failures.append(f"{platform}: {problem}; run: {crosscheck_command(platform)}")
    return failures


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
    platforms = sorted(
        (platform for platform in admitted if platform not in CONTAINER_ENGINES or platform in CI_COMPOSE_ENGINES),
        key=lambda platform: (platform != REFERENCE_PLATFORM, platform),
    )
    if platforms and platforms[0] != REFERENCE_PLATFORM:
        raise ValueError(f"the admitted set must include the {REFERENCE_PLATFORM} reference engine")
    return [_cell(platform, platform in CI_COMPOSE_ENGINES) for platform in platforms]


def _cell(platform: str, compose: bool) -> CiCell:
    from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, profile_for

    profile = profile_for(platform)
    return CiCell(
        platform,
        cli_platform(platform),
        profile.execution_mode if profile else EXECUTION_SQL,
        COMPOSE_TEMPLATE.format(platform=platform) if compose else None,
        CI_PLATFORM_OPTIONS.get(platform, ()),
    )


def candidate_cells(candidates: Iterable[str], admitted: Iterable[str]) -> list[CiCell]:
    chosen = list(dict.fromkeys(candidates))
    admitted_set = set(admitted)
    for platform in chosen:
        if platform in admitted_set:
            raise ValueError(f"{platform!r} is admitted; candidate cells are for engines that are not")
    return [_cell(REFERENCE_PLATFORM, False), *(_cell(platform, platform in CONTAINER_ENGINES) for platform in chosen)]


def receipt_engines(admitted: Iterable[str]) -> tuple[str, ...]:
    admitted_set = set(admitted)
    return tuple(
        platform for platform in CONTAINER_ENGINES if platform in admitted_set and platform not in CI_COMPOSE_ENGINES
    )


def admitted_ci_cells() -> list[CiCell]:
    from benchbox.core.tpcdi.platform_profile import admitted_platforms

    return ci_cells(admitted_platforms())


def selected_candidate_cells(candidates: Iterable[str]) -> list[CiCell]:
    from benchbox.core.tpcdi.platform_profile import admitted_platforms

    return candidate_cells(candidates, admitted_platforms())


def admitted_receipt_engines() -> tuple[str, ...]:
    from benchbox.core.tpcdi.platform_profile import admitted_platforms

    return receipt_engines(admitted_platforms())
