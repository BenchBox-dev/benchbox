from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.execution_variant import (
    deployment_choices_of,
    execution_modes_of,
    selectable_platform_id,
    values_named_by,
)

DEPLOYMENT = "deployment"
EXECUTION_MODE = "SQL or DataFrame mode"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _recorded_execution_mode(metadata: Mapping[str, Any]) -> str | None:
    info = _mapping(metadata.get("platform_info"))
    mode = metadata.get("execution_mode") or info.get("execution_mode")
    if not mode and (info.get("family") or re.match(r"[^~+@!^=]*-df\b", str(info.get("variant") or ""))):
        mode = "dataframe"
    return str(mode) if mode in ("sql", "dataframe") else None


def _recorded_deployment(metadata: Mapping[str, Any]) -> str | None:
    for source in ("platform", "platform_info"):
        selected = _mapping(_mapping(metadata.get(source)).get("deployment")).get("selected")
        if selected:
            return str(selected)
    return None


@dataclass(frozen=True)
class StoredPlatform:
    name: str
    execution_mode: str | None = None
    deployment: str | None = None

    @classmethod
    def from_metadata(cls, name: str, metadata: Mapping[str, Any]) -> StoredPlatform:
        return cls(name, _recorded_execution_mode(metadata), _recorded_deployment(metadata))

    @property
    def platform_id(self) -> str:
        return selectable_platform_id(self.name, self.execution_mode, self.deployment)

    @property
    def unrecorded(self) -> tuple[str, ...]:
        missing = []
        if self.deployment is None and len(deployment_choices_of(self.name)) > 1:
            missing.append(DEPLOYMENT)
        if self.execution_mode is None and len(execution_modes_of(self.name)) > 1:
            missing.append(EXECUTION_MODE)
        return tuple(missing)

    @property
    def label(self) -> str:
        qualifiers = []
        if self.execution_mode and len(execution_modes_of(self.name)) > 1:
            qualifiers.append(self.execution_mode)
        if self.deployment and len(deployment_choices_of(self.name)) > 1:
            qualifiers.append(self.deployment)
        qualifiers.extend(f"{missing} not recorded" for missing in self.unrecorded)
        return f"{self.name} ({', '.join(qualifiers)})" if qualifiers else self.name

    def could_be(self, selector: str) -> bool:
        modes: Iterable[str | None] = (
            (self.execution_mode,) if self.execution_mode else execution_modes_of(self.name) or (None,)
        )
        deployments: Iterable[str | None] = (
            (self.deployment,) if self.deployment else deployment_choices_of(self.name) or (None,)
        )
        wanted = selectable_platform_id(selector)
        return any(
            selectable_platform_id(self.name, mode, deployment) == wanted
            for mode in modes
            for deployment in deployments
        )

    def unrecorded_but_named_by(self, selector: str) -> tuple[str, ...]:
        named_mode, named_deployment = values_named_by(selector)
        named = {EXECUTION_MODE: named_mode, DEPLOYMENT: named_deployment}
        return tuple(missing for missing in self.unrecorded if named[missing])


@dataclass(frozen=True)
class PlatformGroup:
    name: str
    label: str
    result_ids: tuple[int, ...]


@dataclass(frozen=True)
class PlatformSelection:
    groups: tuple[PlatformGroup, ...]
    left_out: tuple[str, ...]

    @property
    def result_ids(self) -> tuple[int, ...]:
        return tuple(result_id for group in self.groups for result_id in group.result_ids)


def select_platforms(
    rows: Iterable[tuple[int, str, Mapping[str, Any]]], selector: str | None = None
) -> PlatformSelection:
    grouped: dict[tuple[tuple[str, ...], str], list[tuple[int, StoredPlatform]]] = {}
    left_out: dict[str, None] = {}
    for result_id, name, metadata in rows:
        stored = StoredPlatform.from_metadata(name, metadata)
        if selector is not None:
            if not stored.could_be(selector):
                continue
            if blocked := stored.unrecorded_but_named_by(selector):
                left_out[
                    f"Some stored {name} results do not record the {' or '.join(blocked)}, "
                    f"so '{selector}' cannot select them and they are left out."
                ] = None
                continue
        grouped.setdefault((stored.unrecorded, stored.platform_id), []).append((result_id, stored))
    groups = tuple(
        PlatformGroup(members[0][1].name, members[0][1].label, tuple(result_id for result_id, _ in members))
        for _, members in sorted(grouped.items())
    )
    return PlatformSelection(groups, tuple(left_out))
