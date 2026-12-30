from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchbox.core.platform_manifest import PLATFORM_MANIFEST, PlatformManifestEntry
from benchbox.core.tpcdi.platform_profile import (
    EXECUTION_DATAFRAME,
    EXECUTION_SQL,
    TPCDIPlatformProfile,
    tpcdi_profiles,
)

DISPOSITIONS_PATH = Path(__file__).with_name("scope_dispositions.json")
SCOPE_TABLE_PATH = Path(__file__).resolve().parents[3] / "quality" / "tpcdi-scope-table.md"

SUPPORTED = "supported"
PLANNED = "planned"
FAMILY = "family"
BLOCKED = "blocked"
OUT = "out"
NOT_EVALUATED = "not evaluated"
DATA_DISPOSITIONS = (PLANNED, FAMILY, BLOCKED, OUT)
DETAIL_FIELDS = {PLANNED: ("item", "note"), FAMILY: ("lead", "item"), BLOCKED: ("reason", "item"), OUT: ("reason",)}
REQUIRED_FIELDS = {PLANNED: ("item",), FAMILY: ("lead", "item"), BLOCKED: ("reason",), OUT: ("reason",)}
MODE_LABELS = {EXECUTION_SQL: "SQL", EXECUTION_DATAFRAME: "DataFrame"}

HEADER = (
    "# TPC-DI scope table\n\n"
    "One row per platform in the platform manifest and execution mode it offers. "
    "Regenerate it with `uv run -- python scripts/check_tpcdi_scope_table.py --write`; `make tpcdi-scope-table-check` fails when it drifts from the "
    "manifest, the admitted TPC-DI profiles or `benchbox/core/tpcdi/scope_dispositions.json`.\n\n"
    "A platform with no recorded disposition is `not evaluated`.\n\n"
)


@dataclass(frozen=True)
class ScopeRow:
    platform: str
    mode: str
    declared_modes: tuple[str, ...]
    disposition: str
    detail: str


def _modes(entry: PlatformManifestEntry) -> tuple[str, ...]:
    modes = []
    if entry.capabilities["supports_sql"]:
        modes.append(EXECUTION_SQL)
    if entry.capabilities["supports_dataframe"]:
        modes.append(EXECUTION_DATAFRAME)
    return tuple(modes)


def load_dispositions(path: Path = DISPOSITIONS_PATH) -> list[dict[str, Any]]:
    entries = json.loads(path.read_text(encoding="utf-8"))
    for entry in entries:
        disposition = entry.get("disposition")
        if disposition not in DATA_DISPOSITIONS:
            raise ValueError(f"scope entry {entry!r} has disposition outside {', '.join(DATA_DISPOSITIONS)}")
        missing = [field for field in REQUIRED_FIELDS[disposition] if not entry.get(field)]
        if missing:
            raise ValueError(f"scope entry {entry!r} needs {', '.join(missing)}")
    return entries


def repeated_engine(platform: str) -> str | None:
    return next((entry.get("repeats") for entry in load_dispositions() if entry["platform"] == platform), None)


def _detail(entry: Mapping[str, Any]) -> str:
    fields = DETAIL_FIELDS[entry["disposition"]]
    values = [str(entry[field]) for field in fields if entry.get(field)]
    if entry["disposition"] == FAMILY:
        return f"reuses the {values[0]} profile; {values[1]}"
    return "; ".join(values)


def _supported_detail(profile: TPCDIPlatformProfile) -> str:
    engine = "server" if profile.server_engine else profile.engine_package
    return (
        f"admitted profile, {MODE_LABELS[profile.execution_mode]} mode, {engine} {profile.qualified_version}, "
        f"largest scale factor passed {profile.largest_scale_passed:g}"
    )


def _recorded(
    entries: list[dict[str, Any]], manifest: Mapping[str, PlatformManifestEntry]
) -> dict[tuple[str, str], dict[str, Any]]:
    recorded: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries:
        key = entry["platform"]
        if key not in manifest:
            raise ValueError(f"scope entry names {key!r}, which is not a manifest platform")
        offered = _modes(manifest[key])
        mode = entry.get("mode")
        if mode is not None and mode not in offered:
            raise ValueError(f"scope entry for {key!r} names mode {mode!r}, which the platform does not offer")
        for candidate in (mode,) if mode else offered:
            if (key, candidate) in recorded:
                raise ValueError(f"scope entries record {key!r} in {candidate!r} mode twice")
            recorded[(key, candidate)] = entry
    return recorded


def _check_family(
    key: str,
    mode: str,
    lead: str,
    manifest: Mapping[str, PlatformManifestEntry],
    rows: Mapping[tuple[str, str], ScopeRow],
) -> None:
    lead_row = rows.get((lead, mode))
    if lead_row is None or lead_row.disposition not in (SUPPORTED, PLANNED):
        raise ValueError(f"{key!r} is a family of {lead!r}, which is not supported or planned in {mode!r} mode")
    dialect = manifest[key].capabilities.get("sql_dialect")
    if dialect is None or dialect != manifest[lead].capabilities.get("sql_dialect"):
        raise ValueError(f"{key!r} does not share a SQL dialect with its family lead {lead!r}")


def scope_rows(entries: list[dict[str, Any]] | None = None) -> tuple[ScopeRow, ...]:
    manifest = {entry.key: entry for entry in PLATFORM_MANIFEST}
    profiles = {key: profile for key, profile in tpcdi_profiles().items() if profile.admitted}
    unknown = sorted({platform for platform, _ in profiles} - set(manifest))
    if unknown:
        raise ValueError(f"admitted TPC-DI profiles name platforms outside the manifest: {', '.join(unknown)}")
    recorded = _recorded(load_dispositions() if entries is None else entries, manifest)
    rows: dict[tuple[str, str], ScopeRow] = {}
    for key, entry in manifest.items():
        for mode in _modes(entry):
            data = recorded.get((key, mode))
            profile = profiles.get((key, mode))
            if profile is not None:
                if data is not None and data.get("mode"):
                    raise ValueError(f"{key!r} is supported in {mode!r} mode; remove its scope entry")
                row = ScopeRow(key, mode, _modes(entry), SUPPORTED, _supported_detail(profile))
            elif data is not None:
                row = ScopeRow(key, mode, _modes(entry), data["disposition"], _detail(data))
            else:
                row = ScopeRow(key, mode, _modes(entry), NOT_EVALUATED, "")
            rows[(key, mode)] = row
    for (key, mode), data in recorded.items():
        if data["disposition"] == FAMILY and rows[(key, mode)].disposition == FAMILY:
            _check_family(key, mode, data["lead"], manifest, rows)
    return tuple(sorted(rows.values(), key=lambda row: (row.platform, row.mode)))


def render_scope_table(rows: tuple[ScopeRow, ...] | None = None) -> str:
    rows = scope_rows() if rows is None else rows
    lines = ["| Platform | Mode | Declared modes | Disposition | Detail |", "| --- | --- | --- | --- | --- |"]
    lines.extend(
        f"| `{row.platform}` | {MODE_LABELS[row.mode]} | {', '.join(MODE_LABELS[m] for m in row.declared_modes)} "
        f"| {row.disposition} | {row.detail} |"
        for row in rows
    )
    return HEADER + "\n".join(lines) + "\n"


def scope_table_drift(path: Path = SCOPE_TABLE_PATH) -> str | None:
    expected = render_scope_table()
    actual = path.read_text(encoding="utf-8") if path.is_file() else None
    return None if actual == expected else expected
