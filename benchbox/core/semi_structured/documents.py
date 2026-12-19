from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any, Protocol

from benchbox.core.semi_structured.engines import require_spark_variant
from benchbox.sql_compat.local_exemptions import compat_local
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import translate_ddl, translate_sql_query
from benchbox.utils.input_validation import escape_sql_string

_DEFAULT_TABLE = "semi_structured_events"
_DIALECTS = {
    "snowflake": ("snowflake", "VARIANT"),
    "databricks": ("databricks", "VARIANT"),
    "spark": ("spark", "VARIANT"),
    "doris": ("doris", "VARIANT"),
    "clickhouse": ("clickhouse", "JSON"),
    "clickhouse_cloud": ("clickhouse", "JSON"),
    "clickhouse_server": ("clickhouse", "JSON"),
    "clickhouse_local": ("clickhouse", "JSON"),
    "postgresql": ("postgres", "JSONB"),
    "redshift": ("redshift", "SUPER"),
    "bigquery": ("bigquery", "JSON"),
}
_ALIASES = {
    "apache_doris": "doris",
    "apache_spark": "spark",
    "postgres": "postgresql",
    "amazon_redshift": "redshift",
    "google_bigquery": "bigquery",
}
_QUERIES = {
    "SS01": "SELECT grp, COUNT(*) FROM (SELECT data ->> '$.kind' AS grp FROM {table}) AS projected "
    "GROUP BY grp ORDER BY grp",
    "SS02": "SELECT grp, COUNT(DISTINCT uid) FROM (SELECT data ->> '$.kind' AS grp, "
    "CAST(data ->> '$.user_id' AS BIGINT) AS uid FROM {table}) AS projected GROUP BY grp ORDER BY grp",
    "SS03": "SELECT grp, COUNT(*) FROM (SELECT CAST((t - t % 3600000000) / 3600000000 AS BIGINT) AS grp "
    "FROM (SELECT CAST(data ->> '$.time_us' AS BIGINT) AS t FROM {table}) AS times) AS projected "
    "GROUP BY grp ORDER BY grp",
}
_PROBE = (
    "SELECT COUNT(*), COUNT(data ->> '$.kind'), COUNT(CAST(data ->> '$.user_id' AS BIGINT)), "
    "COUNT(CAST(data ->> '$.time_us' AS BIGINT)) FROM {table}"
)
_NATIVE_DOCUMENTS = [("native_documents", {"columns": ["data"]})]
_LAYOUTS: dict[str, dict[str, Any]] = {
    "databricks": {"format": "DELTA"},
    "doris": {
        "key_model": "DUPLICATE",
        "key_columns": ("event_id",),
        "distribute_by": ("event_id",),
        "buckets": 1,
        "properties": {"replication_num": "1"},
    },
    "clickhouse": {"engine": "MergeTree", "sort_by": ("event_id",)},
}


class DocumentAdapter(Protocol):
    @property
    def platform_name(self) -> str: ...


class DocumentCapabilityError(ValueError):
    pass


@dataclass(frozen=True)
class DocumentCapability:
    platform: str
    storage_type: str | None
    classification: str | None
    reason: str | None = None
    table_format: str | None = None

    @property
    def supported(self) -> bool:
        return self.reason is None

    @property
    def skipped_queries(self) -> dict[str, str]:
        return {
            f"SS{number:02d}": self.reason or "Native document suite defines SS01–SS03 only"
            for number in range(1 if self.reason else 4, 21)
        }


@dataclass(frozen=True)
class DocumentSuiteResult:
    capability: DocumentCapability
    row_count: int
    rows: dict[str, tuple[tuple[str | int, int], ...]]
    query_seconds: dict[str, float]
    load_seconds: float


def document_capability(platform: str, *, table_format: str | None = None) -> DocumentCapability:
    key = platform.strip().lower().replace(" ", "_").replace("-", "_")
    key = _ALIASES.get(key, key)
    if key not in _DIALECTS:
        return DocumentCapability(key, None, None, f"{platform!r} has no native document integration")
    storage = _DIALECTS[key][1]
    classification = "variant" if storage == "VARIANT" else "document_comparator"
    reason = None
    if key == "databricks":
        table_format = table_format or "delta"
        if table_format != "delta":
            reason = "Databricks VARIANT integration requires Delta"
    elif key == "spark":
        if table_format not in {"delta", "iceberg"}:
            reason = "Spark VARIANT requires Delta or Iceberg v3 (table_format='delta' or 'iceberg')"
    elif table_format is not None:
        reason = f"{platform} does not expose a configurable document table format"
    return DocumentCapability(key, storage, classification, reason, table_format)


def _table_name(table: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", table):
        raise ValueError("Document table must be a simple lowercase SQL identifier (up to 63 characters)")
    return table


def _translate(sql: str, capability: DocumentCapability) -> str:
    return translate_sql_query(
        sql,
        _DIALECTS[capability.platform][0],
        source_dialect="duckdb",
        identify=False,
        strict=True,
        rewrites=_NATIVE_DOCUMENTS,
    )


@compat_local(
    kind="storage_layout",
    platform_specific=True,
    reason="Spark document tables choose Delta or Iceberg v3 from the requested table format.",
)
def _create(capability: DocumentCapability, table: str) -> str:
    dialect, storage = _DIALECTS[capability.platform]
    layout = _LAYOUTS.get(dialect)
    if dialect == "spark":
        layout = (
            {"format": "ICEBERG", "properties": {"format-version": "3"}}
            if capability.table_format == "iceberg"
            else {"format": "DELTA"}
        )
    (statement,) = translate_ddl(
        f"CREATE TABLE {table} (event_id BIGINT NOT NULL, data JSON NOT NULL)",
        dialect,
        source_dialect="duckdb",
        identify=False,
        type_map={"JSON": storage},
        **({"default_layout": layout} if layout else {}),
    )
    return statement


def compile_document_sql(
    platform: str, *, table: str = _DEFAULT_TABLE, table_format: str | None = None
) -> dict[str, str]:
    capability = document_capability(platform, table_format=table_format)
    if not capability.supported:
        raise DocumentCapabilityError(capability.reason)
    return _compile(capability, _table_name(table))


def _compile(capability: DocumentCapability, table: str) -> dict[str, str]:
    return {
        "create": _create(capability, table),
        **{key: _translate(sql.format(table=table), capability) for key, sql in {"probe": _PROBE, **_QUERIES}.items()},
    }


def _batches(lines: Iterator[str]) -> Iterator[tuple[int, list[str]]]:
    batch: list[str] = []
    size = 0
    for line_no, line in enumerate(lines, 1):
        event = json.loads(line)
        event_id = event.get("event_id") if isinstance(event, dict) else None
        if type(event_id) is not int or not 0 <= event_id < 2**63:
            raise ValueError(f"Invalid event_id at staged NDJSON line {line_no}")
        document = escape_sql_string(json.dumps(event, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
        row = f"SELECT {event_id} AS event_id, '{document}' AS doc"
        if batch and (len(batch) == 64 or size + len(row) > 400_000):
            yield len(batch), batch
            batch = []
            size = 0
        batch.append(row)
        size += len(row)
    if batch:
        yield len(batch), batch


@compat_local(
    kind="rendering",
    platform_specific=True,
    reason="Selects the client call that runs an already translated statement; the SQL text is unchanged.",
)
def _execute(connection: Any, dialect: str, statement: str, *, fetch: bool = False) -> Sequence[Sequence[Any]]:
    if dialect == "bigquery":
        result = connection.query(statement).result()
        return tuple(result) if fetch else ()
    if dialect == "spark":
        result = connection.sql(statement)
        return result.collect() if fetch else ()
    if dialect == "clickhouse":
        result = connection.execute(statement)
        return result if fetch else ()
    cursor = connection.cursor()
    try:
        cursor.execute(statement)
        return cursor.fetchall() if fetch else ()
    finally:
        cursor.close()


def _execution_target(adapter: DocumentAdapter, capability: DocumentCapability, connection: Any, table: str) -> str:
    if getattr(adapter, "dry_run_mode", False) or getattr(adapter, "dry_run", False):
        raise DocumentCapabilityError("Native document execution is not available in adapter dry-run mode")
    if capability.platform == "databricks" and getattr(adapter, "gateway", "native") != "native":
        raise DocumentCapabilityError("Databricks VARIANT requires the native Databricks gateway")
    if capability.platform == "spark":
        try:
            require_spark_variant(connection.version)
        except RuntimeError as error:
            raise DocumentCapabilityError(str(error)) from error
        if getattr(adapter, "table_format", None) != capability.table_format:
            raise DocumentCapabilityError("Spark adapter must be configured for the selected VARIANT table format")
    if capability.platform == "bigquery":
        project = getattr(adapter, "project_id", None) or connection.project
        dataset = getattr(adapter, "dataset_id", None)
        if not project or not re.fullmatch(r"[A-Za-z0-9_-]+", project) or not dataset:
            raise ValueError("BigQuery document execution requires a configured project and dataset")
        if not re.fullmatch(r"[A-Za-z0-9_]+", dataset):
            raise ValueError("Invalid BigQuery dataset identifier")
        return f'"{project}"."{dataset}".{table}'
    return table


def run_document_suite(
    adapter: DocumentAdapter,
    connection: Any,
    events_path: str | Path,
    *,
    enabled: bool = False,
    table: str = _DEFAULT_TABLE,
    table_format: str | None = None,
) -> DocumentSuiteResult:
    if not enabled:
        raise DocumentCapabilityError("Native document execution requires enabled=True")
    capability = document_capability(adapter.platform_name, table_format=table_format)
    if not capability.supported:
        raise DocumentCapabilityError(capability.reason)
    target = _execution_target(adapter, capability, connection, _table_name(table))
    dialect = _DIALECTS[capability.platform][0]
    sql = _compile(capability, target)
    transaction = connection.transaction() if dialect == "postgres" else nullcontext()
    with Path(events_path).open(encoding="utf-8") as staged, transaction:
        batches = _batches(iter(staged))
        first = next(batches, None)
        if first is None:
            raise ValueError("Staged logical events file is empty")
        _execute(connection, dialect, sql["create"])
        loaded = 0
        load_seconds = 0.0
        for size, batch in chain((first,), batches):
            select = " UNION ALL ".join(batch)
            statement = _translate(
                f"INSERT INTO {target} (event_id, data) SELECT event_id, CAST(doc AS JSON) FROM ({select}) AS staged",
                capability,
            )
            start = mono_time()
            _execute(connection, dialect, statement)
            load_seconds += elapsed_seconds(start)
            loaded += size
        probe = _execute(connection, dialect, sql["probe"], fetch=True)
        if len(probe) != 1 or tuple(probe[0]) != (loaded,) * 4:
            raise RuntimeError("Native document probe did not recover all staged event rows and scalar fields")
        rows = {}
        query_seconds = {}
        for query_id in _QUERIES:
            start = mono_time()
            result = _execute(connection, dialect, sql[query_id], fetch=True)
            query_seconds[query_id] = elapsed_seconds(start)
            rows[query_id] = tuple(
                (int(group) if query_id == "SS03" else str(group), int(count)) for group, count in result
            )
    return DocumentSuiteResult(capability, loaded, rows, query_seconds, load_seconds)
