from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from itertools import islice
from threading import Lock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, HookSession, unwrap
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PREVIOUS_SUFFIX = "__previous"
SOURCE_COLUMN_PREFIX = "src_"
INSERT_BATCH_ROWS = 500
_SCHEMA_DDL = re.compile(r"^\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\b", re.IGNORECASE)
_NAMED_PARAMETER = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
_STRING_LITERAL = re.compile(r"'(?:[^'\\]|''|\\.)*'")


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def bind_named_parameters(sql: str, parameters: Mapping[str, Any]) -> str:
    def bind(segment: str) -> str:
        return _NAMED_PARAMETER.sub(lambda match: sql_literal(parameters[match[1]]), segment)

    pieces = []
    position = 0
    for literal in _STRING_LITERAL.finditer(sql):
        pieces.append(bind(sql[position : literal.start()]))
        pieces.append(literal.group())
        position = literal.end()
    pieces.append(bind(sql[position:]))
    return "".join(pieces)


def chunked(rows: Iterator[Any], size: int) -> Iterator[list[Any]]:
    while chunk := list(islice(rows, size)):
        yield chunk


class VisibilitySession(HookSession):
    pass


class MySqlWireTPCDIHooks(DatabaseAPIHooks):
    quote = "`"
    backslash_escapes = True
    text_type = "VARCHAR(65533)"
    skip_header_header = "skip_lines"
    overwrite_clause = "INSERT OVERWRITE"
    replication_num = 1
    column_types: Mapping[str, str] = {"VARCHAR": "VARCHAR(65533)", "TIME": "VARCHAR(16)", "TIMESTAMP": "DATETIME(6)"}

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._visibility_lock = Lock()

    def visibility_session(self, connection: Any) -> VisibilitySession:
        opened = self.open_visibility_connection(unwrap(connection))
        return VisibilitySession(opened, hooks=self, owned=True)

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if isinstance(connection, VisibilitySession):
            with self._visibility_lock:
                return self._run(connection.connection, sql, parameters)
        return self._run(unwrap(connection), sql, parameters)

    def _run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None) -> Any:
        if _SCHEMA_DDL.match(sql):
            return raw.execute(sql)
        cursor = raw.cursor()
        cursor.execute(bind_named_parameters(sql, parameters) if parameters else sql)
        return cursor

    def staging_columns(self, spec: IngestSpec) -> list[tuple[str, str]]:
        return [(name, self.column_types.get(kind.upper(), kind)) for name, kind in super().staging_columns(spec)]

    def staging_suffix(self, columns: Sequence[str]) -> str:
        key = self.quoted(columns[0])
        return (
            f" DUPLICATE KEY({key}) DISTRIBUTED BY HASH({key}) BUCKETS 1"
            f' PROPERTIES("replication_num" = "{self.replication_num}")'
        )

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        raise NotImplementedError(f"{self.platform} has no Stream Load endpoint")

    def load_expression(self, column: str, kind: str, value: str, path: str) -> str:
        return value

    def stream_headers(self, spec: IngestSpec, path: str) -> dict[str, str]:
        names = [name.lower() for name, _ in spec.columns]
        sources = [f"{SOURCE_COLUMN_PREFIX}{name}" for name in names]
        marker = sql_literal(spec.null_string or "")
        mappings = [
            f"{name}={self.load_expression(name, kind, f'nullif({source},{marker})', path)}"
            for name, source, (_, kind) in zip(names, sources, spec.columns, strict=True)
        ]
        if spec.filename:
            mappings.append(f"{FILENAME_COLUMN}={sql_literal(path)}")
        headers = {
            "Expect": "100-continue",
            "format": "csv",
            "column_separator": spec.delimiter
            if spec.delimiter.isprintable() or spec.delimiter == "\t"
            else f"\\x{ord(spec.delimiter):02x}",
            "columns": ",".join([*sources, *mappings]),
            "max_filter_ratio": "0",
            "strict_mode": "true",
        }
        if spec.quote:
            headers["enclose"] = spec.quote
        if spec.escape and spec.escape != spec.quote:
            headers["escape"] = spec.escape
        if spec.header:
            headers[self.skip_header_header] = "1"
        return headers

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        with open(path, "rb") as source:
            if spec.header:
                source.readline()
            if not source.read(1):
                return
        self.stream_load(relation, self.stream_headers(spec, path), path)

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        names = [name.lower() for name in table.column_names]
        self.create_staging_table(connection, relation, [(name, self.text_type) for name in names])
        columns = ", ".join(self.quoted(name) for name in names)
        rows = zip(*(column.to_pylist() for column in table.columns), strict=True)
        for chunk in chunked(rows, INSERT_BATCH_ROWS):
            values = ", ".join(
                "(" + ", ".join("NULL" if value is None else sql_literal(str(value)) for value in row) + ")"
                for row in chunk
            )
            self.execute(connection, f"INSERT INTO {relation} ({columns}) VALUES {values}")

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        empty = " WHERE 1 = 0" if table.lower() == SHARED_APPEND_TABLE else ""
        self.execute(connection, f"DROP TABLE IF EXISTS {clone}")
        self.execute(connection, f"CREATE TABLE {clone} AS SELECT * FROM {table}{empty}")

    def overwrite_statement(self, connection: Any, table: str, source: str) -> str:
        rows = self.execute(connection, f"SHOW COLUMNS FROM {table}").fetchall()
        columns = ", ".join(self.quoted(row[0]) for row in rows)
        return f"{self.overwrite_clause} {table} ({columns}) SELECT {columns} FROM {source}"

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        targets = {table: clone for table, clone in swaps.items() if table.lower() != SHARED_APPEND_TABLE}
        previous = {table: f"{table}{PREVIOUS_SUFFIX}" for table in targets}
        for table, saved in previous.items():
            self.clone_table(connection, table, saved)
        with self._visibility_lock:
            written: list[str] = []
            try:
                for table, clone in targets.items():
                    statement = self.overwrite_statement(connection, table, clone)
                    written.append(table)
                    self.execute(connection, statement)
                for table, clone in swaps.items():
                    if table.lower() == SHARED_APPEND_TABLE:
                        self.execute(connection, f"INSERT INTO {table} SELECT * FROM {clone}")
            except BaseException:
                for table in written:
                    self.execute(connection, self.overwrite_statement(connection, table, previous[table]))
                for saved in previous.values():
                    self.drop_table(connection, saved)
                raise
            for relation in (*swaps.values(), *previous.values()):
                self.drop_table(connection, relation)
