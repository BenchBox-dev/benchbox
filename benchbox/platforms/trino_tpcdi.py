from __future__ import annotations

import csv
import shutil
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import bind_named_parameters, unwrap
from benchbox.core.tpcdi.xml_client import SOURCE_PATH_METADATA
from benchbox.platforms.presto_trino_bulk import STAGE_DIR_NAME, STAGE_SCHEMA, remove_stage_root
from benchbox.platforms.shadow_publication_tpcdi import Rows, ShadowPublicationHooks

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PARQUET_BATCH_ROWS = 100_000
CSV_FIELD_LIMIT = 1 << 27
NO_QUOTE_CHARACTER = "\x01"
FLAG_LITERALS = dict.fromkeys(("1", "true", "t", "yes"), "TRUE") | dict.fromkeys(("0", "false", "f", "no"), "FALSE")


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def value_text(value: str | None, sql_type: str) -> str | None:
    if value is None:
        return None
    upper = sql_type.upper()
    if upper == "BOOLEAN":
        return FLAG_LITERALS[value.strip().lower()]
    if upper in {"SMALLINT", "INTEGER", "BIGINT"}:
        return str(int(value))
    if upper.startswith("DECIMAL"):
        return str(Decimal(value))
    if upper == "DATE":
        return date.fromisoformat(value.strip()).isoformat()
    if upper == "TIME":
        return value.strip()
    if upper == "TIMESTAMP":
        return datetime.fromisoformat(value.strip()).isoformat(sep=" ")
    return value


def read_csv_rows(path: str, spec: IngestSpec) -> Iterator[list[str | None]]:
    csv.field_size_limit(CSV_FIELD_LIMIT)
    quote = spec.quote or NO_QUOTE_CHARACTER
    null = spec.null_string or ""
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(
            handle,
            delimiter=spec.delimiter,
            quotechar=quote,
            escapechar=spec.escape if spec.escape and spec.escape != quote else None,
            doublequote=spec.escape == quote or not spec.escape,
            quoting=csv.QUOTE_MINIMAL if spec.quote else csv.QUOTE_NONE,
        )
        if spec.header:
            next(reader, None)
        for fields in reader:
            if not fields:
                continue
            if len(fields) != len(spec.columns):
                raise ValueError(f"{path} has a row of {len(fields)} fields where {len(spec.columns)} are expected")
            yield [None if field == null else field for field in fields]


class TrinoTPCDIHooks(ShadowPublicationHooks):
    platform = "trino"

    def open_visibility_connection(self, connection: Any) -> Any:
        return self._adapter._connect_with_params(self._adapter._get_connection_params())

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        cursor = unwrap(connection).cursor()
        cursor.execute(
            bind_named_parameters(sql, parameters, sql_literal, backslash_escapes=False) if parameters else sql
        )
        return Rows(cursor.fetchall())

    def _require_load_settings(self, connection: Any) -> None:
        found = self.execute(
            connection, "SELECT connector_name FROM system.metadata.catalogs WHERE catalog_name = current_catalog"
        ).fetchone()
        connector = found[0] if found else None
        if connector != "iceberg":
            raise ValueError(
                f"TPC-DI on Trino needs an Iceberg catalog, and this session's catalog uses {connector or 'no'} "
                "connector. Set --platform-option catalog=<iceberg catalog>."
            )
        if not self._adapter.source_catalog:
            raise ValueError(
                "TPC-DI on Trino loads its staging data through external tables. Set --platform-option "
                "source_catalog=<hive catalog> and mount the BenchBox data directory into the server at the same path."
            )

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        self._require_load_settings(connection)
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        columns = self.staging_columns(spec)
        self.create_staging_table(connection, relation, columns)
        types = [sql_type for _, sql_type in spec.columns]
        rows = (
            [
                *(value_text(value, sql_type) for value, sql_type in zip(fields, types, strict=True)),
                *([path] if spec.filename else []),
            ]
            for path in paths
            for fields in read_csv_rows(path, spec)
        )
        self._load_external(connection, relation, columns, rows, Path(paths[0]).parent)

    def _load_external(
        self,
        connection: Any,
        relation: str,
        columns: Sequence[tuple[str, str]],
        rows: Iterable[Sequence[str | None]],
        source_dir: Path,
    ) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        name = f"tpcdi_{uuid.uuid4().hex}"
        external = f"{self._adapter.source_catalog}.{STAGE_SCHEMA}.{name}"
        stage_dir = source_dir / STAGE_DIR_NAME / name
        fields = [f"c{position}" for position in range(len(columns))]
        schema = pa.schema([(field, pa.string()) for field in fields])
        stage_dir.mkdir(parents=True)
        try:
            written = 0
            with pq.ParquetWriter(stage_dir / "rows.parquet", schema) as writer:
                remaining = iter(rows)
                while batch := list(islice(remaining, PARQUET_BATCH_ROWS)):
                    arrays = [pa.array(values, type=pa.string()) for values in zip(*batch, strict=True)]
                    writer.write_table(pa.Table.from_arrays(arrays, schema=schema))
                    written += len(batch)
            if not written:
                return
            self.execute(connection, f"CREATE SCHEMA IF NOT EXISTS {self._adapter.source_catalog}.{STAGE_SCHEMA}")
            definitions = ", ".join(f"{field} VARCHAR" for field in fields)
            location = f"file://{stage_dir}".replace("'", "''")
            try:
                self.execute(
                    connection,
                    f"CREATE TABLE {external} ({definitions}) WITH (external_location = '{location}', format = 'PARQUET')",
                )
            except Exception as error:
                raise RuntimeError(
                    f"{self._adapter.source_catalog} cannot open {stage_dir}. The server must read the BenchBox data "
                    "directory at the same absolute path."
                ) from error
            visible = self.execute(connection, f"SELECT count(*) FROM {external}").fetchone()[0]
            if visible != written:
                raise RuntimeError(
                    f"{self._adapter.source_catalog} reads {visible:,} row(s) from {stage_dir} but {written:,} were "
                    "written. The server must read the BenchBox data directory at the same absolute path."
                )
            targets = ", ".join(self.quoted(column) for column, _ in columns)
            projection = ", ".join(
                field if sql_type.upper().startswith("VARCHAR") else f"CAST({field} AS {sql_type})"
                for field, (_, sql_type) in zip(fields, columns, strict=True)
            )
            self.execute(connection, f"INSERT INTO {relation} ({targets}) SELECT {projection} FROM {external}")
        finally:
            try:
                self.drop_table(connection, external)
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)
                remove_stage_root(source_dir)

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        self._require_load_settings(connection)
        names = [name.lower() for name in table.column_names]
        columns = [(name, self.text_type) for name in names]
        self.create_staging_table(connection, relation, columns)
        rows = (
            [None if value is None else str(value) for value in row]
            for row in zip(*(column.to_pylist() for column in table.columns), strict=True)
        )
        source = Path(table.schema.metadata[SOURCE_PATH_METADATA].decode())
        self._load_external(connection, relation, columns, rows, source.parent)

    def swap(self, connection: Any, table: str, clone: str) -> None:
        columns = [self.quoted(row[0]) for row in self.execute(connection, f"DESCRIBE {table}").fetchall()]
        inserted = ", ".join(f"source.{column}" for column in columns)
        self.execute(
            connection,
            f"MERGE INTO {table} AS target USING ("
            f"SELECT part.replaced, clone.* FROM (VALUES 0, 1) AS part(replaced) "
            f"LEFT JOIN (SELECT TRUE AS tpcdi_new, * FROM {clone}) AS clone ON part.replaced = 0"
            f") AS source ON source.replaced = cardinality(ARRAY[target.{columns[0]}]) "
            f"WHEN MATCHED THEN DELETE "
            f"WHEN NOT MATCHED AND source.tpcdi_new THEN INSERT ({', '.join(columns)}) VALUES ({inserted})",
        )

    def restore_point(self, connection: Any, table: str) -> int:
        snapshots = f'"{table.lower()}$snapshots"'
        query = f"SELECT snapshot_id FROM {snapshots} ORDER BY committed_at DESC LIMIT 1"
        return self.execute(connection, query).fetchone()[0]

    def restore_statement(self, table: str, point: int) -> str:
        return f"ALTER TABLE {table} EXECUTE rollback_to_snapshot(snapshot_id => {point})"
