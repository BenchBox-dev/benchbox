from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.tuning.applied_ledger import HARNESS_DEFAULT, PHASE_SESSION


@dataclass(frozen=True)
class StatementSettingRequirement:
    benchmark: frozenset[str]
    query_ids: frozenset[str]
    deployment_mode: str
    settings: Mapping[str, str | int]
    reason: str


HARNESS_STATEMENT_SETTINGS: tuple[StatementSettingRequirement, ...] = ()


def _normalize_query_id(query_id: object) -> str:
    return str(query_id).lower().removeprefix("q")


def required_statement_settings(
    benchmark_type: str | None, query_id: object, deployment_mode: str
) -> dict[str, str | int]:
    benchmark = (benchmark_type or "").lower()
    normalized = _normalize_query_id(query_id)
    for requirement in HARNESS_STATEMENT_SETTINGS:
        if (
            requirement.deployment_mode == deployment_mode
            and benchmark in requirement.benchmark
            and normalized in requirement.query_ids
        ):
            return dict(requirement.settings)
    return {}


def record_harness_settings(ledger: Any, scope: str, settings: Mapping[str, str | int]) -> None:
    if ledger is None or not settings:
        return
    rendered = ", ".join(
        f"{name} = {value!r}" if isinstance(value, str) else f"{name} = {value}" for name, value in settings.items()
    )
    statement = f"{scope} SETTINGS {rendered}"
    if any(entry.statement == statement for entry in ledger.statements):
        return
    ledger.record(statement, PHASE_SESSION, status=HARNESS_DEFAULT, mechanism="harness_required")


def record_harness_statement_settings(
    ledger: Any, benchmark_type: str | None, query_id: object, settings: Mapping[str, str | int]
) -> None:
    record_harness_settings(ledger, f"{benchmark_type} {query_id}", settings)
