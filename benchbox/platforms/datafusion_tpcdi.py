from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from threading import Lock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE
from benchbox.platforms.datafusion import (
    PLAIN_STRING_TYPES_SETTING,
    DataFusionConnectionCompat,
    DataFusionCursorCompat,
)

if TYPE_CHECKING:
    import pyarrow as pa
    from datafusion import DataFrame

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec


_CTAS = re.compile(r"^CREATE (OR REPLACE )?TABLE (\w+) AS\s+", re.IGNORECASE)


class _VisibilitySession(DataFusionConnectionCompat):
    def __init__(self, writer: DataFusionConnectionCompat):
        from datafusion import SessionConfig, SessionContext

        context = SessionContext(SessionConfig().set(PLAIN_STRING_TYPES_SETTING, "false"))
        context.register_catalog_provider("datafusion", writer.catalog())
        super().__init__(context)

    def close(self) -> None:
        del self._context


def _csv_schema(spec: IngestSpec) -> pa.Schema:
    import pyarrow as pa

    types = {
        "VARCHAR": pa.string(),
        "BOOLEAN": pa.string(),
        "SMALLINT": pa.int16(),
        "INTEGER": pa.int32(),
        "BIGINT": pa.int64(),
        "DATE": pa.date32(),
        "TIME": pa.time64("ns"),
        "TIMESTAMP": pa.timestamp("us"),
    }
    fields = []
    for name, sql_type in spec.columns:
        if sql_type.startswith("DECIMAL("):
            precision, scale = sql_type.removeprefix("DECIMAL(").removesuffix(")").split(",")
            arrow_type = pa.decimal128(int(precision), int(scale))
        else:
            arrow_type = types[sql_type]
        fields.append((name.lower(), arrow_type))
    return pa.schema(fields)


def _snapshot(frame: DataFrame) -> list[list[pa.RecordBatch]]:
    import pyarrow as pa

    schema = frame.schema()
    partitions = [
        [pa.RecordBatch.from_arrays(batch.columns, schema=schema) for batch in partition]
        for partition in frame.collect_partitioned()
        if partition
    ]
    return partitions or [[pa.RecordBatch.from_pylist([], schema=schema)]]


def _bound_ctas(
    connection: DataFusionConnectionCompat, match: re.Match[str], statement: str, parameters: dict[str, Any]
) -> DataFusionCursorCompat:
    name = match[2].lower()
    existing = connection.table_exist(name)
    if existing and not match[1]:
        raise ValueError(f"Table {name!r} already exists")
    partitions = _snapshot(connection._lazy_sql(statement[match.end() :], parameters))
    original = connection.table_provider(name) if existing else None
    if original is not None:
        connection.deregister_table(name)
    try:
        connection.register_record_batches(name, partitions)
    except BaseException:
        if original is not None:
            connection.register_table(name, original)
        raise
    return DataFusionCursorCompat(connection.empty_table().limit(0))


class DataFusionTPCDIHooks(TPCDIHooks):
    platform = "datafusion"

    def __init__(self) -> None:
        self._visibility_lock = Lock()

    def visibility_session(self, connection: DataFusionConnectionCompat) -> _VisibilitySession:
        return _VisibilitySession(connection)

    def execute(
        self,
        connection: DataFusionConnectionCompat,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> DataFusionCursorCompat:
        bound = dict(parameters) if parameters else None
        if isinstance(connection, _VisibilitySession):
            with self._visibility_lock:
                return self._execute(connection, sql, bound, eager=True)
        statement = connection._strip_leading_comments(sql)
        if bound and (ctas := _CTAS.match(statement)):
            return _bound_ctas(connection, ctas, statement, bound)
        return self._execute(connection, sql, bound, eager=connection._requires_eager_execution(sql))

    @staticmethod
    def _execute(
        connection: DataFusionConnectionCompat, sql: str, bound: dict[str, Any] | None, *, eager: bool
    ) -> DataFusionCursorCompat:
        cursor = DataFusionCursorCompat(connection._lazy_sql(sql, bound))
        if eager:
            cursor._collect()
        return cursor

    def load_files(
        self, connection: DataFusionConnectionCompat, relation: str, spec: IngestSpec, paths: Sequence[str]
    ) -> None:
        import pyarrow as pa
        from datafusion import CsvReadOptions, col, lit

        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        options = (
            CsvReadOptions()
            .with_schema(_csv_schema(spec))
            .with_has_header(spec.header)
            .with_delimiter(spec.delimiter)
            .with_quote(spec.quote or "\0")
            .with_escape(spec.escape if spec.escape and spec.escape != spec.quote else None)
            .with_file_extension("")
        )
        if spec.null_string is not None:
            options.with_null_regex(f"^{re.escape(spec.null_string)}$")
        if spec.filename:
            frames = (connection.read_csv(path, options=options).with_column("filename", lit(path)) for path in paths)
            frame = next(frames)
            for other in frames:
                frame = frame.union(other)
        else:
            frame = connection.read_csv(list(paths), options=options)
        for name, sql_type in spec.columns:
            if sql_type == "BOOLEAN":
                column = name.lower()
                frame = frame.with_column(column, col(column).cast(pa.bool_()))
        connection.register_view(relation, frame)

    def load_arrow(self, connection: DataFusionConnectionCompat, relation: str, table: pa.Table) -> None:
        connection.from_arrow(table, name=relation)

    def clone_table(self, connection: DataFusionConnectionCompat, table: str, clone: str) -> None:
        source = connection.table(table.lower())
        if table.lower() == SHARED_APPEND_TABLE:
            source = source.limit(0)
        connection.register_record_batches(clone.lower(), _snapshot(source))

    def publish(self, connection: DataFusionConnectionCompat, swaps: Mapping[str, str]) -> None:
        from datafusion.catalog import Schema

        with self._visibility_lock:
            targets = {table.lower(): clone.lower() for table, clone in swaps.items()}
            messages = targets.pop(SHARED_APPEND_TABLE, None)
            catalog = connection.catalog()
            current = catalog.schema()
            published = Schema.memory_schema()
            clones = set(targets.values())
            for name in current.table_names():
                if name not in clones:
                    published.register_table(name, connection.table_provider(targets.get(name, name)))
            catalog.register_schema("public", published)
            if messages:
                try:
                    connection.execute(f"INSERT INTO {SHARED_APPEND_TABLE} SELECT * FROM {messages}")
                except BaseException:
                    catalog.register_schema("public", current)
                    raise
                connection.deregister_table(messages)

    def drop_table(self, connection: DataFusionConnectionCompat, table: str) -> None:
        connection.deregister_table(table.lower())

    def export_arrow(self, connection: DataFusionConnectionCompat, table: str) -> pa.Table:
        import pyarrow as pa

        frame = connection.table(table.lower())
        batches = [batch for partition in _snapshot(frame) for batch in partition]
        return pa.Table.from_batches(batches, schema=frame.schema())
