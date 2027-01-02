from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from functools import partial
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE
from benchbox.platforms.datafusion import DECIMAL_LITERALS_SETTING, DataFusionConnectionCompat, DataFusionCursorCompat

if TYPE_CHECKING:
    import pyarrow as pa
    from datafusion import DataFrame

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec


_AUDIT_SETTINGS = MappingProxyType({DECIMAL_LITERALS_SETTING: "false"})
_ACTIVE_NAMESPACE = "SELECT value FROM information_schema.df_settings WHERE name = 'datafusion.catalog.default_{}'"
_CTAS = re.compile(r"^CREATE (OR REPLACE )?TABLE (\w+) AS\s+", re.IGNORECASE)


class _SharedCatalogSession(DataFusionConnectionCompat):
    def __init__(self, writer: DataFusionConnectionCompat, settings: Mapping[str, str] = MappingProxyType({})):
        from datafusion import SessionContext

        config = writer.copied_config()
        for name, value in settings.items():
            config = config.set(name, value)
        context = SessionContext(config, writer.runtime)
        for name in writer.catalog_names():
            context.register_catalog_provider(name, writer.catalog(name))
        super().__init__(context, config, writer.runtime)

    def close(self) -> None:
        del self._context


def _active_namespace(connection: DataFusionConnectionCompat) -> tuple[str, str]:
    from datafusion import SessionContext

    config = connection.copied_config().with_create_default_catalog_and_schema(True).with_information_schema(True)
    settings = SessionContext(config)
    catalog, schema = (settings.sql(_ACTIVE_NAMESPACE.format(name)).to_pylist() for name in ("catalog", "schema"))
    return catalog[0]["value"], schema[0]["value"]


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


def _snapshot(frame: DataFrame, declared: pa.Schema | None = None) -> list[list[pa.RecordBatch]]:
    import pyarrow as pa

    schema = frame.schema()
    target = schema if declared is None else declared
    partitions = [
        [pa.RecordBatch.from_arrays(batch.columns, schema=schema).cast(target) for batch in partition]
        for partition in frame.collect_partitioned()
        if partition
    ]
    return partitions or [[pa.RecordBatch.from_pylist([], schema=target)]]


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

    def harness_settings(self) -> Mapping[str, str | int]:
        return {f"{name} (audit session only)": value for name, value in _AUDIT_SETTINGS.items()}

    def visibility_session(self, connection: DataFusionConnectionCompat) -> _SharedCatalogSession:
        return _SharedCatalogSession(connection)

    def audit_session(self, connection: DataFusionConnectionCompat) -> _SharedCatalogSession:
        return _SharedCatalogSession(connection, _AUDIT_SETTINGS)

    def execute(
        self,
        connection: DataFusionConnectionCompat,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> DataFusionCursorCompat:
        bound = dict(parameters) if parameters else None
        if isinstance(connection, _SharedCatalogSession):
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
        schema = _csv_schema(spec)
        parquet = paths[0].endswith(".parquet")
        if parquet:
            read = connection.read_parquet
        else:
            options = (
                CsvReadOptions()
                .with_schema(schema)
                .with_has_header(spec.header)
                .with_delimiter(spec.delimiter)
                .with_quote(spec.quote or "\0")
                .with_escape(spec.escape if spec.escape and spec.escape != spec.quote else None)
                .with_file_extension("")
            )
            if spec.null_string is not None:
                options.with_null_regex(f"^{re.escape(spec.null_string)}$")
            if paths[0].endswith(".zst"):
                options.with_file_compression_type("zstd")
            read = partial(connection.read_csv, options=options)
        if spec.filename:
            frames = (read(path).with_column("filename", lit(path)) for path in paths)
            frame = next(frames)
            for other in frames:
                frame = frame.union(other)
        else:
            frame = read(list(paths))
        for (name, sql_type), field in zip(spec.columns, schema):
            if sql_type == "BOOLEAN" or parquet:
                column = name.lower()
                target = pa.bool_() if sql_type == "BOOLEAN" else field.type
                frame = frame.with_column(column, col(column).cast(target))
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

        targets = {table.lower(): clone.lower() for table, clone in swaps.items()}
        messages = targets.pop(SHARED_APPEND_TABLE, None)
        for table, clone in targets.items():
            declared = connection.table(table).schema()
            rebuilt = connection.table(clone)
            if rebuilt.schema() != declared:
                batches = _snapshot(rebuilt, declared)
                connection.deregister_table(clone)
                connection.register_record_batches(clone, batches)
        catalog_name, schema_name = _active_namespace(connection)
        with self._visibility_lock:
            catalog = connection.catalog(catalog_name)
            current = catalog.schema(schema_name)
            published = Schema.memory_schema()
            clones = set(targets.values())
            for name in current.table_names():
                if name not in clones:
                    published.register_table(name, connection.table_provider(targets.get(name, name)))
            catalog.register_schema(schema_name, published)
            if messages:
                try:
                    connection.execute(f"INSERT INTO {SHARED_APPEND_TABLE} SELECT * FROM {messages}")
                except BaseException:
                    catalog.register_schema(schema_name, current)
                    raise
                connection.deregister_table(messages)

    def drop_table(self, connection: DataFusionConnectionCompat, table: str) -> None:
        connection.deregister_table(table.lower())

    def export_arrow(self, connection: DataFusionConnectionCompat, table: str) -> pa.Table:
        import pyarrow as pa

        frame = connection.table(table.lower())
        batches = [batch for partition in _snapshot(frame) for batch in partition]
        return pa.Table.from_batches(batches, schema=frame.schema())
