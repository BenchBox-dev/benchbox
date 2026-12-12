from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.tuning.applied_ledger import EXECUTED, HARNESS_DEFAULT, PHASE_SESSION, SESSION_CONFIG_MECHANISM
from benchbox.core.tuning.interface import clickhouse_benchmark_key, clickhouse_query_key


@dataclass(frozen=True)
class StatementSettingRequirement:
    benchmark: frozenset[str]
    query_ids: frozenset[str]
    deployment_mode: str
    settings: Mapping[str, str | int]
    reason: str


HARNESS_STATEMENT_SETTINGS: tuple[StatementSettingRequirement, ...] = ()


def required_statement_settings(
    benchmark_type: str | None, query_id: object, deployment_mode: str
) -> dict[str, str | int]:
    benchmark = (benchmark_type or "").lower()
    normalized = clickhouse_query_key(query_id)
    for requirement in HARNESS_STATEMENT_SETTINGS:
        if (
            requirement.deployment_mode == deployment_mode
            and benchmark in requirement.benchmark
            and normalized in requirement.query_ids
        ):
            return dict(requirement.settings)
    return {}


def user_statement_settings(
    tuning_config: Any, benchmark_type: str | None, query_id: object
) -> dict[str, str | int | float]:
    if tuning_config is None:
        return {}
    by_benchmark = tuning_config.platform_optimizations.clickhouse_query_settings.get(
        clickhouse_benchmark_key(benchmark_type or ""), {}
    )
    return dict(by_benchmark.get(clickhouse_query_key(query_id), {}))


def _record_settings(
    ledger: Any, scope: str, settings: Mapping[str, str | int | float], status: str, mechanism: str
) -> None:
    if ledger is None or not settings:
        return
    rendered = ", ".join(
        f"{name} = {value!r}" if isinstance(value, str) else f"{name} = {value}" for name, value in settings.items()
    )
    statement = f"{scope} SETTINGS {rendered}"
    if any(entry.statement == statement for entry in ledger.statements):
        return
    ledger.record(statement, PHASE_SESSION, status=status, mechanism=mechanism)


def record_harness_settings(ledger: Any, scope: str, settings: Mapping[str, str | int]) -> None:
    _record_settings(ledger, scope, settings, HARNESS_DEFAULT, "harness_required")


def record_harness_statement_settings(
    ledger: Any, benchmark_type: str | None, query_id: object, settings: Mapping[str, str | int]
) -> None:
    record_harness_settings(ledger, f"{benchmark_type} {query_id}", settings)


def record_user_statement_settings(
    ledger: Any, benchmark_type: str | None, query_id: object, settings: Mapping[str, str | int | float]
) -> None:
    _record_settings(ledger, f"{benchmark_type} {query_id}", settings, EXECUTED, SESSION_CONFIG_MECHANISM)
