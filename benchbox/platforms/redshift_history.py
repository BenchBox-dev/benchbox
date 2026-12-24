from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

HISTORY_COLUMNS = (
    "query_id",
    "elapsed_time",
    "queue_time",
    "compile_time",
    "planning_time",
    "execution_time",
    "lock_wait_time",
    "returned_rows",
    "returned_bytes",
    "result_cache_hit",
    "status",
    "query_text",
)
HISTORY_SQL = (
    f"SELECT {', '.join(HISTORY_COLUMNS)} FROM sys_query_history "
    "WHERE session_id = %s AND start_time >= %s "
    "ORDER BY start_time, query_id"
)
SCAN_MEASURES = {
    "external_scan_bytes": "returned_bytes",
    "external_scan_rows": "returned_rows",
    "external_scan_files": "scanned_files",
    "external_partitions": "total_partitions",
    "external_partitions_scanned": "qualified_partitions",
}
ROWS_READ_SQL = (
    "SELECT query_id, SUM(input_rows) FROM sys_query_detail "
    "WHERE query_id IN ({ids}) AND TRIM(step_name) = 'scan' AND table_id > 0 GROUP BY query_id"
)
CLOCK_TOLERANCE = timedelta(minutes=10)
TRUNCATED_TEXT_BYTES = 3900

_LAYOUT = re.compile(r"\\[nrt]|\s+")


def _normalize(sql: str) -> str:
    return _LAYOUT.sub("", sql).replace("%%", "%").rstrip(";")


def _matches(submitted: str, recorded: str) -> bool:
    recorded_text = _normalize(recorded)
    if submitted == recorded_text:
        return True
    truncated = len(recorded.rstrip().encode("utf-8")) >= TRUNCATED_TEXT_BYTES
    return truncated and submitted.startswith(recorded_text)


@dataclass
class SessionStatements:
    session_id: int | None = None
    submissions: dict[str, list[datetime]] = field(default_factory=dict)

    def record(self, sql: str, submitted_at: datetime) -> SubmittedStatement:
        text = _normalize(sql)
        runs = self.submissions.setdefault(text, [])
        runs.append(submitted_at)
        return SubmittedStatement(self, text, len(runs) - 1)


@dataclass(frozen=True)
class SubmittedStatement:
    session: SessionStatements
    text: str
    run: int


def scan_sql(query_ids: Iterable[int]) -> str:
    totals = ", ".join(
        f"CASE WHEN COUNT({column}) = COUNT(*) THEN SUM({column}) END" for column in SCAN_MEASURES.values()
    )
    ids = ", ".join(str(int(query_id)) for query_id in query_ids)
    return (
        f"SELECT query_id, {totals} FROM sys_external_query_detail "
        f"WHERE source_type = 'S3' AND query_id IN ({ids}) GROUP BY query_id"
    )


def scan_fields(row: Sequence[Any]) -> dict[str, int | None]:
    return {name: None if value is None else int(value) for name, value in zip(SCAN_MEASURES, row[1:], strict=True)}


def history_start(statements: Iterable[SubmittedStatement]) -> datetime:
    first = min(statement.session.submissions[statement.text][0] for statement in statements)
    return (first - CLOCK_TOLERANCE).astimezone(timezone.utc).replace(tzinfo=None)


class SessionHistory:
    def __init__(self, session: SessionStatements, rows: Iterable[Sequence[Any]]) -> None:
        self._runs: dict[str, list[Mapping[str, Any]]] = {}
        self._ambiguous: set[str] = set()
        for values in rows:
            row = dict(zip(HISTORY_COLUMNS, values, strict=True))
            row["status"] = str(row["status"]).strip()
            texts = [text for text in session.submissions if _matches(text, str(row["query_text"]))]
            if len(texts) > 1:
                self._ambiguous.update(texts)
            elif texts:
                self._runs.setdefault(texts[0], []).append(row)

    def is_incomplete(self, statement: SubmittedStatement) -> bool:
        runs = self._runs.get(statement.text, ())
        return len(runs) < len(statement.session.submissions[statement.text]) or (
            runs[statement.run]["status"] != "success"
        )

    def row_for(self, statement: SubmittedStatement) -> Mapping[str, Any] | str:
        runs = self._runs.get(statement.text, [])
        expected = len(statement.session.submissions[statement.text])
        if statement.text in self._ambiguous:
            return "platform history text matches more than one submitted statement"
        if len(runs) != expected:
            return f"platform history holds {len(runs)} runs of this statement but {expected} were submitted"
        row = runs[statement.run]
        if row["status"] != "success":
            return f"platform history reports status {row['status']} for this statement"
        return row
