from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.exceptions import ConfigurationError
from benchbox.core.results.timer_scope import excluded_from_query_timer
from benchbox.core.tuning.applied_ledger import (
    EXECUTED,
    HARNESS_DEFAULT,
    PHASE_SESSION,
    SESSION_CONFIG_MECHANISM,
    STATEMENT_FAILED,
)
from benchbox.core.tuning.interface import clickhouse_benchmark_key, clickhouse_query_key
from benchbox.utils.dialect_utils import clickhouse_attached_settings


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
    benchmark = clickhouse_benchmark_key(benchmark_type or "")
    settings = tuning_config.platform_optimizations.clickhouse_query_settings.get(benchmark, {})
    key = clickhouse_query_key(query_id)
    if benchmark == "tpcds" and key.endswith(("a", "b")) and key[:-1].isdecimal():
        from benchbox.core.tpcds.query_templates import MULTI_PART_QUERY_IDS

        if int(key[:-1]) in MULTI_PART_QUERY_IDS:
            return {**settings.get(key[:-1], {}), **settings.get(key, {})}
    return dict(settings.get(key, {}))


@excluded_from_query_timer
def require_attached_settings(
    statements: list[str], settings: Mapping[str, str | int | float], session: Mapping[str, str | int]
) -> bool:
    session_applied = True
    for statement in statements:
        attached = clickhouse_attached_settings(statement) or {}
        missing = [name for name, value in settings.items() if attached.get(name) != value]
        if missing:
            raise ConfigurationError(f"ClickHouse could not apply query settings: {', '.join(missing)}")
        if any(attached.get(name) != value for name, value in session.items()):
            session_applied = False
    return session_applied


def record_failed_settings(
    ledger: Any, benchmark: str | None, query_id: object, settings: Mapping[str, Any], error_type: str
) -> str:
    names = ", ".join(settings)
    if ledger is not None:
        ledger.record(
            f"{benchmark} {query_id} SETTINGS {names}",
            PHASE_SESSION,
            status=STATEMENT_FAILED,
            mechanism=SESSION_CONFIG_MECHANISM,
            error=error_type,
        )
    return f"ClickHouse query failed with requested settings: {names} ({error_type})"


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
