from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, sql_literal

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

SOURCE_COLUMN_PREFIX = "src_"
_SCHEMA_DDL = re.compile(r"^\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\b", re.IGNORECASE)


class MySqlWireTPCDIHooks(DatabaseAPIHooks):
    quote = "`"
    backslash_escapes = True
    text_type = "VARCHAR(65533)"
    skip_header_header = "skip_lines"
    replication_num = 1
    column_types: Mapping[str, str] = {"VARCHAR": "VARCHAR(65533)", "TIME": "VARCHAR(16)", "TIMESTAMP": "DATETIME(6)"}

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if _SCHEMA_DDL.match(sql):
            return raw.execute(sql)
        return super().run(raw, sql, parameters)

    def staging_suffix(self, columns: Sequence[str]) -> str:
        key = self.quoted(columns[0])
        return (
            f" DUPLICATE KEY({key}) DISTRIBUTED BY HASH({key}) BUCKETS 1"
            f' PROPERTIES("replication_num" = "{self.replication_num}")'
        )

    def stream_load(self, relation: str, headers: Mapping[str, str], path: str) -> None:
        raise NotImplementedError(f"{self.platform} has no Stream Load endpoint")

    def stream_headers(self, spec: IngestSpec, path: str) -> dict[str, str]:
        names = [name.lower() for name, _ in spec.columns]
        sources = [f"{SOURCE_COLUMN_PREFIX}{name}" for name in names]
        marker = sql_literal(spec.null_string or "", True)
        mappings = [f"{name}=nullif({source},{marker})" for name, source in zip(names, sources, strict=True)]
        if spec.filename:
            mappings.append(f"{FILENAME_COLUMN}={sql_literal(path, True)}")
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
        self.stream_load(relation, self.stream_headers(spec, path), path)
