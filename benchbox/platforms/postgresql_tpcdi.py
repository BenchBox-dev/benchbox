from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, unwrap

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

COPY_CHUNK_BYTES = 1 << 20
UNQUOTED_CSV_QUOTE = "\x01"
_INPUT_CHECK = re.compile(r"pg_input_is_valid\(CAST\((.+?) AS TEXT\), '([A-Z]+)(?:\([\d, ]+\))?'\)", re.IGNORECASE)
_INPUT_PATTERNS = {
    "BIGINT": r"^\s*[+-]?[0-9]+\s*$",
    "INT": r"^\s*[+-]?[0-9]+\s*$",
    "DECIMAL": r"^\s*[+-]?0*([0-9]{1,10}(\.[0-9]*)?|\.[0-9]+)\s*$",
    "DATE": r"^\s*[0-9]{4}-[0-9]{2}-[0-9]{2}\s*$",
}


def _literal(connection: Any, value: str) -> str:
    from psycopg import sql

    return sql.Literal(value).as_string(connection)


def copy_options(connection: Any, spec: IngestSpec) -> str:
    quote = spec.quote or UNQUOTED_CSV_QUOTE
    options = [
        "FORMAT csv",
        f"DELIMITER {_literal(connection, spec.delimiter)}",
        f"QUOTE {_literal(connection, quote)}",
        f"NULL {_literal(connection, spec.null_string or '')}",
    ]
    if spec.escape and spec.escape != quote:
        options.append(f"ESCAPE {_literal(connection, spec.escape)}")
    if spec.header:
        options.append("HEADER true")
    return ", ".join(options)


class PostgreSQLTPCDIHooks(DatabaseAPIHooks):
    platform = "postgresql"
    native_parameters = True
    staging_create = "CREATE TEMPORARY TABLE"
    text_type = "text"

    @staticmethod
    def _autocommit(connection: Any) -> Any:
        if not connection.autocommit:
            connection.commit()
            connection.autocommit = True
        return connection

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if self.platform == "postgresql" and "TPC-DI  Automated Audit Script" in sql:
            raw.execute("ANALYZE")
        return super().run(raw, sql, parameters)

    def harness_settings(self) -> Mapping[str, str | int]:
        return {"autocommit": "on"}

    def prepare_session(self, connection: Any) -> None:
        self._autocommit(unwrap(connection))

    def open_visibility_connection(self, connection: Any) -> Any:
        return self._autocommit(super().open_visibility_connection(connection))

    def writer_session(self, connection: Any) -> Any:
        session = super().writer_session(connection)
        self._autocommit(session.connection)
        return session

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        raw = unwrap(connection)
        names = ", ".join(self.quoted(name.lower()) for name, _ in spec.columns)
        copy_sql = f"COPY {relation} ({names}) FROM STDIN WITH ({copy_options(raw, spec)})"
        if spec.filename:
            raw.execute(
                f"ALTER TABLE {relation} ALTER COLUMN {self.quoted(FILENAME_COLUMN)} SET DEFAULT {_literal(raw, path)}"
            )
        with raw.cursor() as cursor, cursor.copy(copy_sql) as copy, open(path, "rb") as handle:
            while chunk := handle.read(COPY_CHUNK_BYTES):
                copy.write(chunk)

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        raw = unwrap(connection)
        names = [name.lower() for name in table.column_names]
        self.create_staging_table(connection, relation, [(name, self.text_type) for name in names])
        quoted = ", ".join(self.quoted(name) for name in names)
        with raw.cursor() as cursor, cursor.copy(f"COPY {relation} ({quoted}) FROM STDIN") as copy:
            for batch in table.to_batches():
                for row in zip(*(column.to_pylist() for column in batch.columns), strict=True):
                    copy.write_row(row)


class CedarDBTPCDIHooks(PostgreSQLTPCDIHooks):
    platform = "cedardb"

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        rewritten = _INPUT_CHECK.sub(
            lambda match: f"(CAST({match[1]} AS TEXT) ~ '{_INPUT_PATTERNS[match[2].upper()]}')", sql
        )
        return super().run(raw, rewritten, parameters)
