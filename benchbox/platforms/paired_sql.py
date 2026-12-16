from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from benchbox.core.constants import GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives.pairs import Scalar, run_pairs, select_pairs
from benchbox.core.read_primitives.simplification import Probe
from benchbox.platforms.paired_layout import observe_layout
from benchbox.utils.run_deadline import run_stop_requested

_ADAPTERS = {
    "DuckDB": "duckdb",
    "SQLite": "sqlite",
    "PostgreSQL": "postgres",
    "ClickHouse Local": "clickhouse",
    "DataFusion": "datafusion",
}
_PLAN_ENGINES = frozenset({"duckdb", "postgres"})
_STANDARD_TYPES = frozenset({"standard", "power"})
_MAX_ITERATIONS = 20
_CACHE_CAVEATS = {
    "duckdb": "in-process; file and buffer caches not cleared",
    "sqlite": "page cache of the open connection; not cleared",
    "postgres": "postgres shared_buffers and OS cache; not cleared",
    "clickhouse": "chdb mark and uncompressed caches; not cleared",
    "datafusion": "default session; no explicit cache control",
}
_POSTGRES_SETTINGS = ("shared_buffers", "work_mem", "jit", "max_parallel_workers_per_gather", "effective_cache_size")


def engine_for(adapter: Any) -> str | None:
    return _ADAPTERS.get(adapter.platform_name)


def paired_owner(benchmark: Any) -> Any | None:
    for candidate in (benchmark, getattr(benchmark, "_impl", None)):
        if candidate is not None and getattr(candidate, "paired", False) is True:
            return candidate
    return None


def _iterations(run_config: Mapping[str, Any]) -> int:
    value = run_config.get("iterations")
    return GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS if value is None else int(value)


def _subset(run_config: Mapping[str, Any]) -> list[str] | None:
    subset = run_config.get("query_subset")
    return [str(query_id) for query_id in subset] if subset is not None else None


def validate_paired_request(adapter: Any, benchmark: Any, run_config: Mapping[str, Any]) -> None:
    owner = paired_owner(benchmark)
    if owner is None:
        return
    if engine_for(adapter) is None:
        supported = ", ".join(sorted(set(_ADAPTERS.values())))
        raise ValueError(
            f"Paired diagnostics are not supported on {adapter.platform_name}; supported engines: {supported}"
        )
    test_type = run_config.get("test_execution_type", "standard")
    if test_type not in _STANDARD_TYPES:
        raise ValueError(f"Paired diagnostics require standard or power execution, not {test_type!r}")
    if run_config.get("categories"):
        raise ValueError("Paired diagnostics select challenges with --queries; categories are not supported")
    iterations = _iterations(run_config)
    if not 1 <= iterations <= _MAX_ITERATIONS:
        raise ValueError(f"Paired diagnostics support 1 to {_MAX_ITERATIONS} iterations, not {iterations}")
    select_pairs(owner, _subset(run_config))


class _AdapterSource:
    def __init__(
        self,
        adapter: Any,
        connection: Any,
        engine: str,
        owner: Any,
        dialect_queries: Mapping[str, str],
        run_config: Mapping[str, Any],
    ) -> None:
        self.adapter = adapter
        self.connection = connection
        self.engine = engine
        self.dialect = adapter.get_target_dialect()
        self.impl = getattr(owner, "_impl", owner)
        self.dialect_queries = dialect_queries
        self.benchmark_type = run_config.get("benchmark_name") or None
        self.translate_pair = getattr(self.impl, "translate_pair_query", None)
        self.catalog = () if self.translate_pair else self.impl.query_manager.get_all_queries().keys()
        skipped = (
            owner.get_platform_skip_queries(adapter.platform_name)
            if hasattr(owner, "get_platform_skip_queries")
            else ()
        )
        self.platform_skipped = frozenset(str(item).strip().lower() for item in skipped)
        self.capture_plans = bool(adapter.capture_plans)
        self.analyze_plans = bool(adapter.analyze_plans)
        self.cursors: list[Any] = []
        self.texts: dict[str, str] = {}
        self.settings: dict[str, Any] = {}

    def close(self) -> None:
        for cursor in self.cursors:
            cursor.close()
        self.cursors.clear()

    def _translated(self, probe: Probe) -> str:
        if self.translate_pair:
            return self.translate_pair(probe, self.dialect)
        if probe.query_id not in self.catalog:
            return self.impl.translate_query_text(probe.sql, self.dialect)
        if probe.query_id.strip().lower() in self.platform_skipped:
            raise QuerySkippedError(f"{probe.query_id} is skipped on {self.adapter.platform_name}")
        text = self.dialect_queries.get(probe.query_id)
        if text is None:
            self.impl.query_manager.get_query(probe.query_id, dialect=self.dialect)
            raise QuerySkippedError(f"{probe.query_id} has no {self.dialect} query")
        return text

    def _submitted(self, probe: Probe) -> str:
        text = self.texts.get(probe.query_id)
        if text is None:
            text = self._engine_text(self._translated(probe), probe)
            self.texts[probe.query_id] = text
        return text

    def _engine_text(self, sql: str, probe: Probe) -> str:
        if self.engine == "duckdb":
            from benchbox.utils.duckdb_lambda import duckdb_query_text

            return duckdb_query_text(sql, getattr(getattr(self.adapter, "_duckdb_module", None), "__version__", None))
        if self.engine == "clickhouse":
            from benchbox.platforms.clickhouse.query_rewrites import rewrite_query_for_clickhouse
            from benchbox.platforms.clickhouse.statement_settings import (
                required_statement_settings,
                user_statement_settings,
            )

            adapter = self.adapter
            user = user_statement_settings(adapter.user_tuning_configuration(), self.benchmark_type, probe.query_id)
            harness = {
                name: value
                for name, value in required_statement_settings(
                    self.benchmark_type, probe.query_id, adapter.deployment_mode
                ).items()
                if name not in user
            }
            return rewrite_query_for_clickhouse(sql, {**harness, **user})
        return sql

    def prepare(self, probe: Probe) -> tuple[Callable[[], Scalar], str]:
        text = self._submitted(probe)
        return getattr(self, f"_run_{self.engine}")(text, probe), text

    def _cursor(self) -> Any:
        cursor = self.connection.cursor()
        self.cursors.append(cursor)
        return cursor

    def _run_duckdb(self, text: str, probe: Probe) -> Callable[[], Scalar]:
        connection = self.connection
        return lambda: connection.execute(text).fetchone()[0]

    def _run_sqlite(self, text: str, probe: Probe) -> Callable[[], Scalar]:
        cursor = self._cursor()

        def execute() -> Scalar:
            cursor.execute(text)
            return cursor.fetchone()[0]

        return execute

    _run_postgres = _run_sqlite

    def _run_datafusion(self, text: str, probe: Probe) -> Callable[[], Scalar]:
        connection = self.connection

        def execute() -> Scalar:
            batches = connection.sql(text).collect()
            return batches[0].column(0)[0].as_py()

        return execute

    def _run_clickhouse(self, text: str, probe: Probe) -> Callable[[], Scalar]:
        from benchbox.platforms.clickhouse.statements import prepare_clickhouse_statements

        statements = prepare_clickhouse_statements(text) or [text]
        connection = self.connection

        def execute() -> Scalar:
            result = None
            for statement in statements:
                result = connection.execute(statement)
            return result[0][0]

        return execute

    def plans(self, probe: Probe) -> tuple[object, object]:
        if not self.capture_plans or self.engine not in _PLAN_ENGINES:
            return None, None
        text = self._submitted(probe)
        if self.engine == "duckdb":
            return self._duckdb_plans(text)
        return self._postgres_plans(text)

    def _duckdb_plans(self, text: str) -> tuple[object, object]:
        connection = self.connection
        static = json.loads(connection.execute(f"EXPLAIN (FORMAT JSON) {text}").fetchone()[1])
        if not self.analyze_plans:
            return static, None
        analyzed = json.loads(connection.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {text}").fetchone()[1])
        return static, analyzed

    def _postgres_plans(self, text: str) -> tuple[object, object]:
        def explain(cursor: Any, options: str) -> object:
            cursor.execute(f"EXPLAIN ({options}) {text}")
            value = cursor.fetchone()[0]
            return json.loads(value) if isinstance(value, str) else value

        cursor = self._cursor()
        static = explain(cursor, "FORMAT JSON")
        if not self.analyze_plans:
            return static, None
        return static, explain(cursor, "ANALYZE, BUFFERS, FORMAT JSON")

    def describe(self, rounds: int, query_ids: list[str], run_config: Mapping[str, Any]) -> None:
        self.settings = {
            "engine": self.engine,
            "platform": self.adapter.platform_name,
            "dialect": self.dialect,
            "session": "normal benchmark connection; run tuning and session settings apply",
            "layout": observe_layout(self.engine, self.connection),
            "cache": _CACHE_CAVEATS[self.engine],
            "capture_plans": self.capture_plans,
            "analyze_plans": self.analyze_plans,
            "iterations": rounds,
            "query_ids": query_ids,
            "scale_factor": run_config.get("scale_factor"),
            **getattr(self, f"_describe_{self.engine}")(),
        }

    def _describe_duckdb(self) -> dict[str, Any]:
        module = getattr(self.adapter, "_duckdb_module", None)
        threads = self.connection.execute("SELECT current_setting('threads')").fetchone()[0]
        return {"version": getattr(module, "__version__", None), "backend": "duckdb in-process", "threads": threads}

    def _describe_sqlite(self) -> dict[str, Any]:
        import sqlite3

        return {"version": sqlite3.sqlite_version, "backend": "sqlite3"}

    def _describe_postgres(self) -> dict[str, Any]:
        cursor = self._cursor()
        values: dict[str, Any] = {}
        for name in ("server_version", *_POSTGRES_SETTINGS):
            cursor.execute(f"SHOW {name}")
            values[name] = cursor.fetchone()[0]
        return {"version": values.pop("server_version"), "backend": "postgresql server", **values}

    def _describe_clickhouse(self) -> dict[str, Any]:
        return {"version": self.connection.execute("SELECT version()")[0][0], "backend": "chdb"}

    def _describe_datafusion(self) -> dict[str, Any]:
        import datafusion

        return {"version": datafusion.__version__, "backend": "SessionContext"}


def run_paired_diagnostics(
    adapter: Any,
    benchmark: Any,
    connection: Any,
    dialect_queries: Mapping[str, str],
    run_config: Mapping[str, Any],
) -> dict[str, Any] | None:
    owner = paired_owner(benchmark)
    if owner is None:
        return None
    validate_paired_request(adapter, benchmark, run_config)
    engine = engine_for(adapter)
    probes = select_pairs(owner, _subset(run_config))
    query_ids = [probe.query_id for probe in probes if probe.reference_id]
    rounds = _iterations(run_config)
    if adapter.is_dry_run:
        adapter.logger.info("Paired diagnostics skipped: dry run executes no queries")
        return None
    if getattr(adapter, "_post_measurement_contained", False):
        adapter.logger.warning("Paired diagnostics skipped: a timed-out throughput worker still owns the connection")
        return None
    if run_stop_requested():
        adapter.logger.warning("Paired diagnostics skipped: run stop requested")
        return None
    source = _AdapterSource(adapter, connection, str(engine), owner, dialect_queries, run_config)
    try:
        source.describe(rounds, query_ids, run_config)
        return run_pairs(source, str(engine), None, rounds, probes, control=owner.pair_control)
    finally:
        source.close()
