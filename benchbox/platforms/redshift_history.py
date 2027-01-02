from __future__ import annotations

import re
from collections import Counter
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
    "start_time",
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
SCAN_VIEW_UNREADABLE = "external scan figures are unavailable: SYS_EXTERNAL_QUERY_DETAIL could not be read"
SCAN_ROWS_NOT_ARRIVED = (
    "external scan figures are unavailable: SYS_EXTERNAL_QUERY_DETAIL had no rows for the query in time"
)
SCAN_FIGURES_CHANGING = (
    "external scan figures are unavailable: SYS_EXTERNAL_QUERY_DETAIL figures were still changing "
    "when BenchBox stopped reading them"
)
SCAN_FIGURES_NOT_RECORDED = (
    "external scan figures are incomplete: SYS_EXTERNAL_QUERY_DETAIL recorded no value for some of them"
)
ROWS_READ_SQL = (
    "SELECT query_id, SUM(input_rows) FROM sys_query_detail "
    "WHERE query_id IN ({ids}) AND TRIM(step_name) = 'scan' AND table_id > 0 GROUP BY query_id"
)
HISTORY_LOOKBACK = timedelta(minutes=10)
CLOCK_TOLERANCE = timedelta(milliseconds=250)
TRUNCATED_TEXT_BYTES = 3900
EARLIER_RUN_REASON = (
    "ended before it was submitted: another run of the same statement, or client and server clocks "
    f"more than {CLOCK_TOLERANCE.total_seconds()} seconds apart"
)

_LAYOUT = r"(?:\\[nrt]|\s)+"
_PIECES = re.compile(
    r"""(?P<quoted>'(?:[^'\\]|\\.|'')*'?|"(?:[^"]|"")*"?)"""
    r"""|(?P<comment>--.*?(?=\n|\\n|\Z)|/\*.*?(?:\*/|\Z))"""
    rf"""|(?P<between_quotes>(?<=['"]){_LAYOUT}(?=['"]))|{_LAYOUT}""",
    re.DOTALL,
)
_HISTORY_ESCAPES = str.maketrans({"\n": "\\n", "\r": "\\r", "\t": "\\t"})


def _canonical_piece(piece: re.Match[str]) -> str:
    match piece.lastgroup:
        case "quoted":
            return piece[0]
        case "comment":
            return re.sub(_LAYOUT, "", piece[0])
        case "between_quotes":
            return " "
        case _:
            return ""


def _normalize(sql: str) -> str:
    return _PIECES.sub(_canonical_piece, sql).rstrip(";")


def _server_time(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _ended_before(row: Mapping[str, Any], submitted_at: datetime, tolerance: timedelta) -> bool:
    ended_at = row["start_time"] + timedelta(microseconds=row["elapsed_time"] or 0)
    return ended_at + tolerance < _server_time(submitted_at)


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
    return _server_time(first - HISTORY_LOOKBACK)


class SessionHistory:
    def __init__(self, session: SessionStatements, rows: Iterable[Sequence[Any]]) -> None:
        self._runs: dict[str, list[Mapping[str, Any]]] = {}
        self._earlier: Counter[str] = Counter()
        self._ambiguous: set[str] = set()
        submitted = {text: text.translate(_HISTORY_ESCAPES) for text in session.submissions}
        for values in rows:
            row = dict(zip(HISTORY_COLUMNS, values, strict=True))
            row["status"] = str(row["status"]).strip()
            recorded = str(row["query_text"]).rstrip()
            is_truncated = len(recorded.encode("utf-8")) >= TRUNCATED_TEXT_BYTES
            recorded = _normalize(recorded).translate(_HISTORY_ESCAPES)
            texts = [
                text
                for text, sent in submitted.items()
                if sent == recorded or (is_truncated and sent.startswith(recorded.rstrip("\\")))
            ]
            if len(texts) > 1:
                self._ambiguous.update(texts)
            elif texts and _ended_before(row, session.submissions[texts[0]][0], CLOCK_TOLERANCE):
                self._earlier[texts[0]] += 1
            elif texts:
                self._runs.setdefault(texts[0], []).append(row)

    def is_incomplete(self, statement: SubmittedStatement) -> bool:
        runs = self._runs.get(statement.text, ())
        submissions = statement.session.submissions[statement.text]
        if len(runs) < len(submissions):
            return True
        row = runs[statement.run]
        return row["status"] != "success" or _ended_before(row, submissions[statement.run], timedelta())

    def row_for(self, statement: SubmittedStatement) -> Mapping[str, Any] | str:
        runs = self._runs.get(statement.text, [])
        submissions = statement.session.submissions[statement.text]
        if statement.text in self._ambiguous:
            return "platform history text matches more than one submitted statement"
        if len(runs) != len(submissions):
            reason = f"platform history holds {len(runs)} runs of this statement but {len(submissions)} were submitted"
            earlier = self._earlier[statement.text]
            return f"{reason}; {earlier} {EARLIER_RUN_REASON}" if earlier else reason
        row = runs[statement.run]
        if _ended_before(row, submissions[statement.run], CLOCK_TOLERANCE):
            return f"platform history run {row['query_id']} {EARLIER_RUN_REASON}"
        if row["status"] != "success":
            return f"platform history reports status {row['status']} for this statement"
        return row
